"""Small HTTPS/reverse-proxy friendly server for the Telegram Mini App.

The trading engine remains in the bot process. This module only serves the UI and
read-only user-scoped data. Telegram initData is validated before any user data is
returned.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlparse
from zoneinfo import ZoneInfo

from credentials.auth import (
    is_user_whitelisted,
    is_admin,
    add_whitelist_user,
    remove_whitelist_user,
    list_whitelist_users,
    get_whitelist_username,
    get_plan_notifications_enabled,
    set_plan_notifications_enabled,
)
from core.telegram_icons import COIN
from core.tp_labels import tp_legs_not_applicable

def _bounded_env_int(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(lower, min(value, upper))


ROOT = Path(__file__).resolve().parent.parent / "miniapp"
HOST = os.getenv("MINIAPP_HOST", "127.0.0.1")
PORT = _bounded_env_int("MINIAPP_PORT", 8787, 1, 65535)
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
BOT_STATIC_IP = (os.getenv("BOT_STATIC_IP", "174.138.24.111").strip()
                 or "174.138.24.111")
_server: ThreadingHTTPServer | None = None

# Analysis job for the Predictions tab: one job per user, state idle/running/done/error.
_PREDICT_JOBS: dict[int, dict] = {}
_PREDICT_JOBS_LOCK = threading.Lock()


def build_predict_telegram_text(symbol: str, chat_text: str) -> str:
    """Telegram message for the Predictions tab: timestamp (VN time) + Spot Analysis Mode +
    exactly the content printed in the chatbox. Adds the trading pair if missing."""
    now = datetime.now(timezone(timedelta(hours=7)))
    body = str(chat_text or "").strip()
    lines = [f"Ngày {now.day}/{now.month}/{now.year} - {now:%H:%M}",
             "Chế độ: Phân tích Spot"]
    sym = str(symbol or "").strip().upper()
    if sym and sym not in body.upper():
        lines.append(f"{COIN} Mã: {sym}")
    if body:
        lines.append(body)
    return "\n".join(lines)


def _predict_chat_id(user_id: int) -> int:
    try:
        from credentials.auth import DB_PATH
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT chat_id FROM auto_scan_market_settings WHERE user_id=? LIMIT 1",
                (user_id,)).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT chat_id FROM auto_scan_settings WHERE user_id=? LIMIT 1",
                    (user_id,)).fetchone()
        if row and row[0]:
            return int(row[0])
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return int(user_id)


def send_predict_telegram(user_id: int, symbol: str, chat_text: str) -> bool:
    """Send Predictions results via Telegram — only when the user enabled notifications in Settings."""
    try:
        if not get_plan_notifications_enabled(int(user_id)):
            return False
        token = BOT_TOKEN.strip()
        if not token:
            return False
        text = build_predict_telegram_text(symbol, chat_text)
        chat_id = _predict_chat_id(int(user_id))
        from telegram import Bot

        async def _send():
            async with Bot(token) as bot:
                await bot.send_message(chat_id=chat_id, text=text)

        asyncio.run(_send())
        return True
    except Exception as exc:
        print(f"[PREDICT][TG] user={user_id}: {type(exc).__name__}: {str(exc)[:160]}",
              flush=True)
        return False

# Telegram initData is a bearer credential. Keep its replay window short and
# rate-limit the HTTP surface because every authenticated request can trigger
# SQLite and/or Binance work. These limits are deliberately conservative enough
# for the Mini App's 5-second refresh loop.
MAX_BODY_BYTES = 16_384
MAX_INIT_DATA_AGE_SECONDS = _bounded_env_int(
    "MINIAPP_INIT_DATA_MAX_AGE_SECONDS", 86400, 300, 86400
)
MAX_HTTP_WORKERS = _bounded_env_int("MINIAPP_MAX_HTTP_WORKERS", 32, 8, 128)
_RATE_LOCK = threading.Lock()
_RATE_EVENTS: dict[str, deque[float]] = defaultdict(deque)


def _client_ip(handler: BaseHTTPRequestHandler) -> str:
    """Use the proxy-provided address, falling back to the socket peer.

    nginx is the only public entry point on the VPS. The fallback keeps local
    development useful; it is not used to make authorization decisions.
    """
    return (
        handler.headers.get("X-Real-IP", "").strip()
        or handler.client_address[0]
        or "unknown"
    )


def _rate_limit(key: str, limit: int, window_seconds: float) -> tuple[bool, int]:
    now = time.monotonic()
    cutoff = now - window_seconds
    with _RATE_LOCK:
        events = _RATE_EVENTS[key]
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= limit:
            retry_after = max(1, int(events[0] + window_seconds - now + 0.999))
            return False, retry_after
        events.append(now)
        # A bounded in-process server must not retain attacker-controlled keys
        # forever. This cleanup runs only when the map becomes large.
        if len(_RATE_EVENTS) > 4096:
            stale = [name for name, values in _RATE_EVENTS.items() if not values]
            for name in stale[:1024]:
                _RATE_EVENTS.pop(name, None)
        return True, 0


def _request_rate_key(handler: BaseHTTPRequestHandler, user_id: int | None) -> str:
    # A valid Telegram identity is more stable than the proxy address and avoids
    # one user's refresh loop consuming the shared localhost bucket.
    return f"user:{user_id}" if user_id else f"ip:{_client_ip(handler)}"


def _allowed_origins() -> set[str]:
    raw = os.getenv("MINIAPP_ALLOWED_ORIGINS", "").strip()
    if raw:
        return {item.strip().rstrip("/") for item in raw.split(",") if item.strip()}
    configured = os.getenv("MINI_APP_URL", "").strip()
    parsed = urlparse(configured)
    origins = {
        f"http://127.0.0.1:{PORT}",
        f"http://localhost:{PORT}",
    }
    if parsed.netloc:
        origins.add(f"{parsed.scheme}://{parsed.netloc}".rstrip("/"))
    return origins


def _origin_allowed(handler: BaseHTTPRequestHandler) -> bool:
    origin = handler.headers.get("Origin", "").strip().rstrip("/")
    # Telegram WebView and same-origin fetches may omit Origin. If present, it
    # must be the configured Mini App origin; this blocks cross-site POSTs.
    return not origin or origin in _allowed_origins()

# Five agents per market (10 independent entities across Futures + Spot); each card
# owns one coin and no two cards in the SAME tab may share a coin. leverage/qty/TP1
# share are per-agent because every card saves its own order config.
# Coin order is identical in both tabs: BTC, ETH, BNB, XRP, SOL.
AGENT_DEFAULTS: dict[str, tuple[tuple[str, str], ...]] = {
    "futures": (("ToTo", "BTCUSDT"), ("BoBo", "ETHUSDT"), ("NiNi", "BNBUSDT"),
                ("BeBe", "XRPUSDT"), ("ZoZo", "SOLUSDT")),
    "spot": (("MiMi", "BTCUSDT"), ("KiKi", "ETHUSDT"), ("LuLu", "BNBUSDT"),
             ("NaNa", "XRPUSDT"), ("CoCo", "SOLUSDT")),
}
AGENT_STATES = {"closed", "canceled", "expired", "failed", "manual_canceled",
                "user_controlled"}
AGENT_ORDER_TERMINAL_STATES = {"closed", "canceled", "expired", "failed",
                               "manual_canceled", "user_controlled", "no_auto"}


def _reset_locked_agent_configs(count: int) -> None:
    """Agents past the admin activation limit fall back to the tab defaults.

    Dropping the row restores exactly what the card shows for an unconfigured
    agent: the tab's own coin (BTC, ETH, BNB, XRP, SOL), qty 0, leverage x1 and
    TP1 0%.
    """
    from core import analyze

    locked = {
        market: [name for name, _ in roster[count:]]
        for market, roster in AGENT_DEFAULTS.items()
    }
    unlocked = {
        market: [(name, default) for name, default in roster[:count]]
        for market, roster in AGENT_DEFAULTS.items()
    }
    if not any(locked.values()):
        return
    try:
        analyze.init_auto_scan_db()
        to_release: list[tuple[int, str, list[str]]] = []
        with sqlite3.connect(analyze.DB_PATH, timeout=30.0) as conn:
            session_rows = conn.execute(
                "SELECT user_id, market, symbol "
                "FROM auto_scan_market_settings"
            ).fetchall()
            cfg_rows = conn.execute(
                "SELECT user_id, market, agent, symbol FROM miniapp_agent_settings"
            ).fetchall()
            for market, names in locked.items():
                if not names:
                    continue
                placeholders = ",".join("?" for _ in names)
                conn.execute(
                    "DELETE FROM miniapp_agent_settings "
                    f"WHERE market=? AND agent IN ({placeholders})",
                    (market, *names),
                )
            by_user_market: dict[tuple[int, str], dict[str, str]] = {}
            for uid, mkt, ag, sym in cfg_rows:
                by_user_market.setdefault((int(uid), str(mkt).lower()), {})[str(ag)] = str(sym or "").upper()
            now_iso = datetime.now(timezone.utc).isoformat()
            for uid, mkt, raw_symbols in session_rows:
                mkt_key = str(mkt or "").lower()
                if mkt_key not in unlocked:
                    continue
                current_syms = [s.strip().upper() for s in str(raw_symbols or "").split(",") if s.strip()]
                if not current_syms:
                    continue
                user_map = by_user_market.get((int(uid), mkt_key), {})
                allowed_syms = {
                    str(user_map.get(name) or default).upper()
                    for name, default in unlocked[mkt_key]
                }
                kept_syms = [s for s in current_syms if s in allowed_syms]
                removed_syms = [s for s in current_syms if s not in allowed_syms]
                if not removed_syms:
                    continue
                if kept_syms:
                    conn.execute(
                        "UPDATE auto_scan_market_settings SET symbol=?, selection_epoch=selection_epoch+1, updated_at=? "
                        "WHERE user_id=? AND market=?",
                        (",".join(kept_syms), now_iso, int(uid), mkt_key),
                    )
                else:
                    conn.execute(
                        "UPDATE auto_scan_market_settings "
                        "SET symbol='', enabled=0, user_enabled=0, night_resume=0, "
                        "selection_epoch=selection_epoch+1, last_disable_source='admin', "
                        "last_disable_reason='agent_count_reduced', last_disable_at=?, updated_at=? "
                        "WHERE user_id=? AND market=?",
                        (now_iso, now_iso, int(uid), mkt_key),
                    )
                to_release.append((int(uid), mkt_key, removed_syms))
            conn.commit()
        for uid, mkt_key, removed_syms in to_release:
            analyze.release_user_controlled_plans(uid, mkt_key, removed_syms)
    except sqlite3.Error as exc:
        print(f"[MINIAPP] locked agent reset failed: {exc}", flush=True)


def _unlocked_agent_names(market: str) -> set[str]:
    try:
        from core.analyze import get_agent_count
        count = int(get_agent_count())
    except Exception:
        count = 5
    roster = AGENT_DEFAULTS.get(market, ())
    return {name for name, _ in roster[:max(1, min(count, len(roster)))]}


def _roster_symbols(user_id: int, market: str) -> dict[str, str]:
    """Agent → coin for the CURRENT roster of that tab only.

    Rows left behind by an older roster can no longer be saved (the API
    validates the name), but they must never block a coin either: a stale
    futures/LuLu row would otherwise stop BoBo from taking ETHUSDT.
    """
    from core.analyze import get_miniapp_agent_symbols

    unlocked = _unlocked_agent_names(market)
    return {
        name: symbol
        for name, symbol in get_miniapp_agent_symbols(user_id, market).items()
        if name in unlocked
    }


def _duplicate_coin_error(user_id: int, market: str, agent: str, symbol: str) -> str | None:
    """The ONE "this coin belongs to another agent" rejection — save AND preview (A14b).

    Both paths call it, so a coin the save would refuse can never be previewed as a clean,
    affordable configuration. ``None`` = the coin is free.
    """
    for other_agent, other_symbol in _roster_symbols(user_id, market).items():
        if other_agent != agent and str(other_symbol).upper() == symbol:
            return (f"{symbol} đã được agent {other_agent} trong tab này sử dụng — "
                    "mỗi coin chỉ được gán cho 1 agent.")
    return None


# The preview's fail-closed reasons (A13). The drawer prints them verbatim where the wallet
# error lives, so an unreadable wallet can never be painted as "affordable".
CAPITAL_BALANCE_UNREADABLE_REASON = (
    "Không đọc được số dư — chưa thể kiểm tra vốn, thử lại sau.")
CAPITAL_PREVIEW_FAILED_REASON = "Không tính được vốn lúc này, thử lại sau."


# ── A17: the preview's short TTL cache + per-second budget ────────────────────────────────
# The Config Drawer asks `GET /api/capital-preview` for every SETTLED keystroke and for every
# wallet change, and one answer costs `capital_save_plan` → `capital_needs` → TWO
# `/fapi/v2/positionRisk` reads (plus the fee/step reads on a miss). Typing "100" fires "1",
# "10", "100" — three identical candidate families whose answer cannot change inside a second.
# Same candidate ⇒ same answer, so one second of memoisation coalesces a burst into ONE compute
# while never letting the drawer read a plan older than the poll it lives in. Only the PLAN is
# cached: the wallet is re-read live every time (`_read_balance`), because an unreadable wallet
# must block the save immediately (A13).
CAPITAL_PREVIEW_CACHE_TTL = 1.0      # seconds
CAPITAL_PREVIEW_RATE_LIMIT = 10      # requests per second, per user
_CAPITAL_PREVIEW_LOCK = threading.Lock()
# (user, market, symbol, qty, leverage, mode) → (monotonic stamp, capital_save_plan payload)
_CAPITAL_PREVIEW_CACHE: dict[tuple, tuple[float, dict]] = {}


def _capital_preview_cache_key(user_id: int, market: str, agent: str, symbol: str, qty,
                               leverage, mode=None) -> tuple:
    """Identity of one preview candidate — the drawer's (market, agent, symbol, qty, lev, mode)."""
    return (int(user_id), str(market).lower(), str(agent or "").strip(),
            str(symbol).upper(), str(qty).strip(),
            str(leverage).strip(), str(mode or ""))


def _capital_preview_cache_get(key: tuple) -> dict | None:
    """The plan computed for ``key`` less than ``CAPITAL_PREVIEW_CACHE_TTL`` ago."""
    now = time.monotonic()
    with _CAPITAL_PREVIEW_LOCK:
        hit = _CAPITAL_PREVIEW_CACHE.get(key)
        if hit is None:
            return None
        stored_at, plan = hit
        if now - stored_at > CAPITAL_PREVIEW_CACHE_TTL:
            _CAPITAL_PREVIEW_CACHE.pop(key, None)
            return None
        return plan


def _capital_preview_cache_put(key: tuple, plan: dict) -> None:
    """Remember one answer for a second; the map never grows past a few hundred entries."""
    with _CAPITAL_PREVIEW_LOCK:
        if len(_CAPITAL_PREVIEW_CACHE) > 512:
            _CAPITAL_PREVIEW_CACHE.clear()
        _CAPITAL_PREVIEW_CACHE[key] = (time.monotonic(), plan)


def _reset_capital_preview_cache() -> None:
    """Drop the memoised plans and this endpoint's rate buckets (tests, config changes)."""
    with _CAPITAL_PREVIEW_LOCK:
        _CAPITAL_PREVIEW_CACHE.clear()
    with _RATE_LOCK:
        for name in [name for name in _RATE_EVENTS if name.startswith("capital-preview:")]:
            _RATE_EVENTS.pop(name, None)


def _capital_preview_verdict(plan: dict, balance: float | None,
                             duplicate: str | None = None) -> tuple[bool, str]:
    """``(blocked, reason)`` for `GET /api/capital-preview` — the save's guards, in order.
    The preview must never be more permissive than `_save_agent_settings`, so it applies the
    SAME guards in the SAME order:

    1. a coin another agent of the tab already uses (``_duplicate_coin_error``);
    2. a candidate the capital layer cannot score (the plan is ``blocked`` with its own
       sentence and a NULL triple);
    3. an UNREADABLE wallet → blocked, fail closed (A13: never "affordable");
    4. ``need > balance`` → blocked with the sentence the save would reject with.

    ``need`` is the ONE number the save compares, so the drawer needs no arithmetic of its own.
    """
    if duplicate:
        return True, duplicate
    if plan.get("blocked"):
        return True, str(plan.get("reason") or "") or CAPITAL_PREVIEW_FAILED_REASON
    if balance is None:
        return True, CAPITAL_BALANCE_UNREADABLE_REASON
    need = plan.get("need")
    if need is None:
        return True, str(plan.get("reason") or "") or CAPITAL_PREVIEW_FAILED_REASON
    if float(need) > float(balance) + 1e-9:
        return True, str(plan.get("message") or "")
    return False, ""


def _validate_init_data(raw: str) -> int | None:
    if not raw or not BOT_TOKEN:
        return None
    try:
        pair_list = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    # Duplicate signed fields are ambiguous and have caused auth-parser bugs in
    # the past. Reject them instead of silently taking the first value.
    if not pair_list or len({key for key, _ in pair_list}) != len(pair_list):
        return None
    pairs = dict(pair_list)
    received_hash = pairs.get("hash", "")
    auth_date = pairs.get("auth_date", "")
    user_json = pairs.get("user", "")
    if not received_hash or not auth_date or not user_json:
        return None
    try:
        issued_at = int(auth_date)
        now = int(time.time())
        if issued_at <= 0 or issued_at > now + 60 or now - issued_at > MAX_INIT_DATA_AGE_SECONDS:
            return None
        user_payload = json.loads(user_json)
        raw_user_id = user_payload["id"]
        if isinstance(raw_user_id, bool) or not isinstance(raw_user_id, int):
            return None
        user_id = int(raw_user_id)
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
    if len(received_hash) != 64 or any(char not in "0123456789abcdefABCDEF" for char in received_hash):
        return None
    data_check = "\n".join(
        f"{key}={value}" for key, value in sorted(pair_list) if key != "hash"
    )
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret_key, data_check.encode(), hashlib.sha256).hexdigest()
    return user_id if secrets.compare_digest(expected, received_hash) else None


from api.readers import (_BALANCE_CACHE, _BALANCE_CACHE_LOCK, _BALANCE_CACHE_TTL, _agent_capital_map, _agent_required_usdt, _api_status_live, _apply_agent_balance_lock, _finite_float, _is_authorized, _last_known_price, _local_key_state, _parse_float_text, _read_agent_plans, _read_api_check, _read_api_permissions, _read_balance, _read_balance_cached, _read_futures_unrealized, _read_last_price, _read_lifetime_pnl, _read_pnl_detail, _read_pnl_series, _remember_last_price, _required_order_usdt, _resolve_username)  # noqa: F401  (re-exported for call sites)


def _attach_agent_capital(agents: list[dict], market: str,
                          user_id: int | None) -> list[dict]:
    """Add the SERVER's `required` / `reserved` / `need` (+ `capital_parts`) to every agent row.

    Single source of truth for the Mini App: the numbers come from
    ``core.analyze.capital_needs`` — the same path the save gate
    (``capital_save_plan`` → `/api/agent-settings`) and the scan preflight use — for the
    agent's CURRENT stored config. The card and the Config Drawer therefore never have to
    re-derive them from the raw volume; that client estimate is exactly what under-stated the
    money needed for a position at a LOSS (the drawer subtracted the configured volume, while
    the exchange only holds ``equity = isolatedWallet + unRealizedProfit``).

    ``None`` (not 0) when the coin cannot be scored (no config yet / unreadable) — a missing
    number must never look like "nothing is needed".
    """
    if not agents:
        return agents
    from core.analyze import _capital_detail_rows

    try:
        detail = _agent_capital_map(
            user_id, market, [row.get("symbol") for row in agents])
    except Exception as exc:  # noqa: BLE001 - the payload must still render
        print(f"[MINIAPP] agent capital attach failed market={market} "
              f"error={type(exc).__name__}", flush=True)
        detail = {}
    rows: list[dict] = []
    for row in agents:
        symbol = str(row.get("symbol") or "").strip().upper()
        info = detail.get(symbol)
        if not info:
            rows.append({**row, "required": None, "reserved": None, "need": None,
                         "capital_parts": []})
            continue
        rows.append({
            **row,
            "required": round(float(info.get("required") or 0.0), 2),
            "reserved": round(float(info.get("reserved") or 0.0), 2),
            "need": round(float(info.get("need") or 0.0), 2),
            # The per-symbol part(s) of this row: the coin it trades, what that coin
            # requires, what the exchange already holds and what is still missing.
            "capital_parts": _capital_detail_rows({symbol: info}),
        })
    return rows


def _safe_market_data(user_id: int, market: str) -> dict:
    # Keep the initial UI useful even before the optional account snapshot adapter
    # is configured. Values are deliberately explicit, never fabricated as live data.
    from core.analyze import (
        get_agent_guard_alerts,
        get_auto_scan_market_settings,
    )

    cfg = get_auto_scan_market_settings(user_id, market) or {}
    intent_enabled = bool(cfg.get("user_enabled", cfg.get("enabled")))
    # User-wide quota is legacy. New quota is per-agent and is applied to each
    # card below; it must never rest the whole market.
    quota_paused = False
    symbols = ([s for s in (cfg.get("symbol") or "").split(",") if s]
               if intent_enabled else [])
    check = _read_api_check(user_id)
    perms = check["permissions"]
    can_trade = bool(perms.get(market))
    balance, balance_note = _read_balance_cached(user_id, market)
    pnl = _read_lifetime_pnl(user_id, market)
    pnl_series = _read_pnl_series(user_id, market)
    pnl_detail = _read_pnl_detail(user_id, market, balance)
    # A low-balance scanning agent falls back to On hold (on strike — turns itself
    # back on once the wallet is funded).
    active = _read_agent_plans(user_id, market, cfg, sleep_state=False,
                               quota_paused=quota_paused)
    if not can_trade:
        # Missing key or missing trading permission pauses the whole market.
        active = [{**agent, "state": "Nghỉ ngơi"} for agent in active]
    active = _apply_agent_balance_lock(active, balance, market, user_id=user_id)
    if quota_paused:
        active = [{**agent, "state": "Nghỉ ngơi"} if agent.get("state") == "Đang quét"
                  else agent for agent in active]
    # The authoritative `required` / `reserved` / `need` per row (same engine as the save
    # gate) so the Mini App never re-derives capital from the raw volume.
    active = _attach_agent_capital(active, market, user_id)
    return {
        "market": market,
        "api_status": _api_status_live(user_id, perms, check["key_valid"]),
        "key_valid": check["key_valid"],
        "permissions": perms,
        "enabled": bool(cfg.get("enabled")),
        "user_enabled": intent_enabled,
        "quota_paused": quota_paused,
        "symbols": symbols,
        "guard_alert": (get_agent_guard_alerts(user_id, market, 1) or [None])[0],
        "qty": cfg.get("qty", ""),
        "leverage": cfg.get("leverage", 0),
        "tp1_share": cfg.get("tp1_share"),
        "balance": balance,
        # Vietnam wall-clock so the timestamp matches what the user sees.
        "balance_updated_at": datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M:%S"),
        "balance_note": balance_note,
        "pnl": pnl,
        "pnl_today": pnl_detail["today"]["pnl"],
        "pnl_series": pnl_series,
        "pnl_detail": pnl_detail,
        "agents": active,
        "can_trade": can_trade,
        "overall_status": _read_overall_status(user_id),
    }


def _safe_market_portfolio(user_id: int, market: str) -> dict:
    """Narrow /api/market variant: only the two numbers the wallet card polls.

    The Mini App refreshes "Số dư khả dụng" and "PNL hôm nay" every 3s, so this
    payload must stay cheap: balance comes from ``_read_balance_cached`` (3s TTL,
    shared with /api/agent-status) and today's PNL is one local DB pass. The full
    payload below also builds every agent row (with its balance lock), the guard
    alert, the lifetime PNL, the 14-day series and the trade detail — far too
    heavy for a 3s poll, and it stays on the 60s cadence.
    """
    balance, balance_note = _read_balance_cached(user_id, market)
    pnl_detail = _read_pnl_detail(user_id, market, balance)
    return {
        "market": market,
        "balance": balance,
        # Vietnam wall-clock, same format as the full payload.
        "balance_updated_at": datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M:%S"),
        "balance_note": balance_note,
        "pnl_today": pnl_detail["today"]["pnl"],
    }


def _safe_agent_status(user_id: int, market: str, focus: str = "") -> dict:
    """Cheap agent/order snapshot the Mini App polls every 3 seconds.

    Legs, state and scan times come from the database for every agent, so all
    cards stay fresh. The live PNL read and the coin's last price cost a Binance
    call each — those run only for the one agent the user is looking at (every 3 s).
    Every other card gets the LAST KNOWN price of its coin from the cache the focused
    read fills (no extra exchange call, stale is fine — the same rule PnL follows), and
    only a coin that was never priced stays None.
    Balance locks are applied HERE too (with a 3s cached read): without it this
    payload woke an On hold agent back to Scanning on the very next tick and
    the card flickered between the two states.
    """
    from core.analyze import get_auto_scan_market_settings

    cfg = get_auto_scan_market_settings(user_id, market) or {}
    agents = _read_agent_plans(
        user_id, market, cfg, sleep_state=False, include_pnl=True,
        pnl_only=str(focus or "") or None,
    )
    # Same order as _safe_market_data: balance lock first, sleep second, so the
    # two payloads never disagree about a low-balance agent.
    agents = _apply_agent_balance_lock(
        agents, _read_balance_cached(user_id, market)[0], market, user_id=user_id)
    # Same numbers `/api/market` emits (3s-cached inside `_agent_capital_map`), so the card
    # and the Config Drawer read ONE server value instead of re-deriving the formula.
    agents = _attach_agent_capital(agents, market, user_id)
    for row in agents:
        focused = not focus or row.get("name") == focus
        if not row.get("has_plan"):
            row["mark_price"] = None
            continue
        symbol = row.get("plan_symbol") or row.get("symbol")
        if focused:
            # 3 s refresh, one live read: the price AND the PnL of the agent the user is
            # looking at. A failed read falls back to the last known price instead of "-".
            row["mark_price"] = _remember_last_price(
                user_id, market, symbol, _read_last_price(market, symbol))
        else:
            # No exchange call for a card nobody is looking at: keep the LAST KNOWN price
            # (stale is fine, exactly like PnL does) — None only if it was never priced.
            row["mark_price"] = _last_known_price(user_id, market, symbol)
    return {"market": market, "focus": focus, "agents": agents}


# ── Write-body validation ────────────────────────────────────────────────
# Every POST body is validated against an explicit field list instead of being
# splatted into a callee: an unknown/typo'd field must be REJECTED (400), never
# silently ignored, and a credential must be a real string of the expected shape
# (not a dict/list coerced by str()).
_API_KEY_MIN_LEN = 20
_API_KEY_MAX_LEN = 200
API_KEY_BODY_FIELDS = frozenset({"api_key", "secret"})
AGENT_SETTINGS_BODY_FIELDS = frozenset(
    {"market", "agent", "symbol", "leverage", "qty", "tp1_percent", "mode"})
MARKET_AGENTS_BODY_FIELDS = frozenset({"market", "symbols", "dry_run"})
# Binance keys/secrets are base64-ish alphanumerics. Anything else is garbage and
# must not be forwarded to the exchange or stored.
_API_KEY_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_+=/")


def _unknown_fields(body: dict, allowed: frozenset[str]) -> list[str]:
    """Field names the endpoint does not accept (sorted, for a stable message)."""
    return sorted(str(key) for key in body if key not in allowed)


# Types a scalar form field may arrive as (JSON string / number). A dict, list or
# bool in one of these slots is a malformed request, never something to coerce.
_SCALAR_FIELD_TYPES = (str, int, float)


def _non_scalar_fields(body: dict, fields: tuple[str, ...]) -> list[str]:
    return [
        name for name in fields
        if body.get(name) is not None
        and (isinstance(body.get(name), bool)
             or not isinstance(body.get(name), _SCALAR_FIELD_TYPES))
    ]


def _valid_credential_text(value: object) -> bool:
    """True for a plausible Binance key/secret: a bounded, base64-ish ASCII string."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not (_API_KEY_MIN_LEN <= len(text) <= _API_KEY_MAX_LEN):
        return False
    return all(char in _API_KEY_CHARS for char in text)


def _read_overall_status(user_id: int) -> str:
    """Return the single header status shared by Futures and Spot."""
    from core.analyze import get_auto_scan_market_settings

    enabled = any(
        bool((get_auto_scan_market_settings(user_id, market) or {}).get("user_enabled"))
        for market in ("futures", "spot")
    )
    return "live" if enabled else "off"


def _settings_payload(user_id: int) -> dict:
    from core.analyze import get_agent_count

    check = _read_api_check(user_id)
    authorized = _is_authorized(user_id)
    return {
        "api_status": _api_status_live(
            user_id, check["permissions"], check["key_valid"]),
        "key_valid": check["key_valid"],
        "authorized": authorized,
        "user_id": user_id,
        "username": _resolve_username(user_id, get_whitelist_username(user_id)),
        "is_admin": bool(is_admin(user_id)),
        "permissions": check["permissions"],
        "permission_errors": check["errors"],
        # Static IP is only exposed to activated users (admins always count).
        "bot_ip": BOT_STATIC_IP if authorized else None,
        "agent_count": get_agent_count(),
        "plan_notifications_enabled": get_plan_notifications_enabled(user_id),
    }


def _read_agent_pnl(user_id: int, market: str, symbol: str,
                    exchange_symbol: str, direction: str,
                    plan_id: str | None = None) -> dict:
    """Lightweight live PNL/price for the open detail modal."""
    from credentials.auth import DB_PATH

    price = _read_last_price(market, exchange_symbol or symbol)
    # Every price read feeds the last-known cache the 3 s poll paints the other cards from.
    _remember_last_price(user_id, market, exchange_symbol or symbol, price)
    result = {"pnl": "-", "pnl_class": "", "price": price,
              "price_text": _price_text(price)}
    row = None
    try:
        with sqlite3.connect(DB_PATH) as conn:
            params: list = [user_id, market, str(symbol or "").upper()]
            sql = (
                "SELECT realized_pnl, entry_commission, entry_filled, order_status, "
                "executed_qty, direction, plan_id, sl, entry_low, entry_high, "
                "entry_price, tp1, tp2, tp1_filled, tp2_filled, sl_filled, close_reason, "
                "tp1_share "
                "FROM auto_scan_signals WHERE user_id=? AND mode=? AND UPPER(symbol)=?"
            )
            if plan_id:
                sql += " AND plan_id=?"
                params.append(plan_id)
            sql += " ORDER BY id DESC LIMIT 1"
            row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        row = None
    if not row:
        return result

    (realized_raw, entry_comm, entry_filled, order_status, executed_qty,
     row_dir, _, sl_value, entry_low, entry_high, entry_price, tp1_value,
     tp2_value, tp1_filled, tp2_filled, sl_filled, close_reason,
     tp1_share_value) = row
    direction_label = str(row_dir or direction or "").upper()
    filled = (bool(entry_filled)
              or str(order_status or "").upper() == "FILLED"
              or (_finite_float(executed_qty, 0.0) or 0.0) > 0)
    tp1_done = bool(tp1_filled)
    tp2_done = bool(tp2_filled)
    sl_done = bool(sl_filled)
    close = str(close_reason or "").upper()
    try:
        share = float(tp1_share_value) if tp1_share_value is not None else None
    except (TypeError, ValueError):
        share = None
    has_tp2 = tp2_value is not None
    # The "Not applicable" label depends on the agent's TP ratio × whether the plan has TP2:
    # share=0 (close 100% at TP2) → TP1 unused; share=1 (close 100% at TP1) or
    # plan has no TP2 → TP2 unused. The TP1/TP2 values still display normally.
    # The rule itself lives in `core/tp_labels.py` so the Telegram builders reuse it verbatim.
    tp1_na, tp2_na = tp_legs_not_applicable(has_tp2, share)
    if entry_price is not None:
        entry_text = _price_text(entry_price)
    elif direction_label == "LONG" and entry_high is not None:
        entry_text = _price_text(entry_high)
    elif direction_label == "SHORT" and entry_low is not None:
        entry_text = _price_text(entry_low)
    elif entry_low is not None and entry_high is not None:
        low_value = _finite_float(entry_low)
        high_value = _finite_float(entry_high)
        entry_text = _price_text(
            (low_value + high_value) / 2
            if low_value is not None and high_value is not None else entry_low)
    else:
        entry_text = _price_text(entry_low if entry_low is not None else entry_high)
    result.update({
        "entry": entry_text,
        "sl": _price_text(sl_value),
        "tp1": _price_text(tp1_value),
        "tp2": _price_text(tp2_value),
        "has_tp2": tp2_value is not None,
        "entry_status": "Đã khớp" if filled else "Chưa khớp",
        "sl_status": ("Đã khớp" if sl_done
                      else ("Đã hủy" if (tp2_done or close in {"TP1", "TP2"})
                            else "Chưa khớp")),
        "tp1_status": ("Không áp dụng" if tp1_na else
                       ("Đã khớp" if tp1_done
                        else ("Đã hủy" if (sl_done or tp2_done or close in {"SL", "TP2"})
                              else "Chưa khớp"))),
        "tp2_status": ("Không áp dụng" if tp2_na else
                       ("Đã khớp" if tp2_done
                        else ("Đã hủy" if (sl_done or close in {"SL", "TP1"})
                              else "Chưa khớp"))),
        "tp1_na": tp1_na,
        "tp2_na": tp2_na,
        "order_status": str(order_status or ""),
    })
    if not filled:
        return result
    realized = _finite_float(realized_raw, 0.0) or 0.0
    if market == "futures":
        realized -= (_finite_float(entry_comm, 0.0) or 0.0)
        try:
            # Live PNL is an enrichment of this payload: the entry/TP/SL statuses
            # above are already final, so an unreadable position degrades to the
            # realized-only figure instead of killing the whole detail response.
            unreal = _read_futures_unrealized(
                user_id, exchange_symbol or symbol, row_dir or direction)
        except Exception as exc:  # noqa: BLE001 - PNL must never drop the payload
            print(f"[PNL] enrichment failed plan={plan_id or symbol} "
                  f"err={type(exc).__name__}: {str(exc)[:120]}", flush=True)
            unreal = None
        if unreal is not None:
            total = realized + unreal
        elif realized:
            total = realized
        else:
            return result
    else:
        total = realized
        if not total:
            return result
    result["pnl"] = f"{total:+.2f} USDT"
    result["pnl_class"] = ("pnl-positive" if total > 0
                           else "pnl-negative" if total < 0 else "")
    result["pnl_value"] = total
    return result


def _price_text(value) -> str:
    number = _finite_float(value)
    return "-" if number is None else f"{number:g}"


def _json_safe(value):
    """Replace NaN/inf so the browser always receives valid JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _is_recent(iso_text, seconds: int) -> bool:
    """True when an ISO timestamp is within the last `seconds`; never raises.

    Guards the invisible "Completing" step: a stale closed order must never keep
    an agent parked on its last state.
    """
    if not iso_text:
        return False
    try:
        stamp = datetime.fromisoformat(str(iso_text).replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds() <= seconds


def _agent_config_complete(cfg: dict | None, market: str) -> bool:
    """Every field the engine needs before an agent may be enabled."""
    if not cfg or not str(cfg.get("symbol") or "").strip():
        return False
    from core.analyze import _capital_parse_qty
    qty = _capital_parse_qty(cfg.get("qty"))
    if qty <= 0 or qty > 10000:
        return False
    if market == "futures" and not (1 <= int(cfg.get("leverage") or 0) <= 50):
        return False
    return True


def _update_market_agent_selection(user_id: int, market: str,
                                   selected: list[str]) -> dict:
    from core.analyze import agent_selection_lock

    with agent_selection_lock():
        return _update_market_agent_selection_locked(user_id, market, selected)


def _update_market_agent_selection_locked(user_id: int, market: str,
                                          selected: list[str]) -> dict:
    """Update selected agents without waking a session paused for the night."""
    from core.analyze import (
        get_auto_scan_market_settings,
        get_auto_scan_quota_paused,
        release_user_controlled_plans,
        set_auto_scan_market_enabled,
        set_auto_scan_session_symbols,
    )

    selected = [str(symbol).upper() for symbol in selected]
    cfg = get_auto_scan_market_settings(user_id, market) or {}
    chat_id = int(cfg.get("chat_id") or user_id)
    previous = {str(s).upper() for s in str(cfg.get("symbol") or "").split(",") if s.strip()}
    was_user_enabled = bool(cfg.get("user_enabled"))
    effective_prev = previous if was_user_enabled else set()
    added = sorted(set(selected) - effective_prev)
    removed = sorted(previous - set(selected))
    symbols = ",".join(selected)
    quota_paused = get_auto_scan_quota_paused(user_id)
    if not selected:
        result = set_auto_scan_market_enabled(
            user_id, chat_id, market, False, str(cfg.get("symbol") or ""))
    elif quota_paused:
        # Keep the quota pause flag intact; this is not a manual agent-off.
        # Selecting an agent still records the user's intent so the next quota
        # reset can resume it instead of leaving it silently off.
        set_auto_scan_session_symbols(
            user_id, chat_id, market, selected, enable_intent=True)
        result = {"enabled": False, "quota_paused": True}
    elif was_user_enabled:
        # Only run enable/capital gates when at least one NEW agent is being turned ON (`added`).
        # Turning agents OFF (`not added`) must ALWAYS succeed so the user can detach and take
        # manual control of an order even when wallet balance or margin mode changed.
        if added:
            from core.analyze import _agent_enable_block_reason, _agent_enable_capital_block
            block = _agent_enable_block_reason(user_id, market, symbols)
            if block:
                return {
                    "error": block, "enable_blocked": True,
                    "symbols": sorted(previous), "user_enabled": True,
                    "quota_paused": False,
                    "user_controlled_symbols": [],
                }
            cap_block = _agent_enable_capital_block(user_id, market, symbols)
            if cap_block:
                return {
                    "error": cap_block, "enable_blocked": True,
                    "symbols": sorted(previous), "user_enabled": True,
                    "quota_paused": False,
                    "user_controlled_symbols": [],
                }
        set_auto_scan_session_symbols(user_id, chat_id, market, selected)
        result = {"enabled": True}
    else:
        stored_lev = int(cfg.get("leverage") or 0)
        result = set_auto_scan_market_enabled(
            user_id, chat_id, market, True, symbols,
            qty=str(cfg.get("qty") or ""),
            leverage=stored_lev if stored_lev > 0 else None,
            tp1_share=cfg.get("tp1_share"),
            source="user",
        )
    if not result.get("error"):
        release_user_controlled_plans(user_id, market, removed)
    return {
        **result,
        "symbols": selected,
        "user_enabled": bool(selected) and not bool(result.get("error")),
        "quota_paused": bool(result.get("quota_paused", False)),
        "user_controlled_symbols": removed if not result.get("error") else [],
    }


def _save_agent_settings(user_id: int, body: dict) -> tuple[str | None, dict | None]:
    """Validate one agent card edit, then persist it to the market session config."""
    unknown = _unknown_fields(body, AGENT_SETTINGS_BODY_FIELDS)
    if unknown:
        # Reject the whole request instead of ignoring the extra key: an
        # unknown field means the client and the server disagree about the
        # contract, and silently dropping it hides that.
        return "Dữ liệu gửi lên không hợp lệ.", None
    if _non_scalar_fields(body, ("market", "agent", "symbol", "qty", "leverage",
                                 "tp1_percent", "mode")):
        # "BTC" as a list/dict must be a 400, not str(['BTC']) reaching the
        # symbol checker.
        return "Dữ liệu gửi lên không hợp lệ.", None
    market = str(body.get("market") or "").lower()
    if market not in AGENT_DEFAULTS:
        return "Market không hợp lệ.", None
    agent = str(body.get("agent") or "")
    if agent not in dict(AGENT_DEFAULTS[market]):
        return "Agent không hợp lệ.", None
    if agent not in _unlocked_agent_names(market):
        return "Agent chưa được kích hoạt.", None
    # Missing key and missing permission are different problems — say which.
    if not _read_api_permissions(user_id).get(market):
        label = "Futures" if market == "futures" else "Spot"
        if _local_key_state(user_id) != "ok":
            return ("Chưa có API key — vào Cài đặt để thêm key trước khi "
                    "cấu hình agent.", None)
        return (f"API key chưa bật quyền giao dịch {label} — "
                "hãy bật quyền trên Binance trước.", None)

    from core.analyze import (
        auto_scan_min_order_infos,
        check_binance_symbol,
        get_auto_scan_market_settings,
        get_binance_symbols,
        get_active_agent_plan_snapshot,
        get_miniapp_agent_configs,
        save_auto_scan_market_config,
        set_miniapp_agent_settings,
    )

    raw_symbol = str(body.get("symbol") or "").strip()
    if not raw_symbol:
        return "Tiền điện tử không được để trống.", None
    ok, symbol = check_binance_symbol(raw_symbol, market)
    if not ok:
        if get_binance_symbols(market) is None:
            return "Không kiểm tra được coin lúc này, vui lòng thử lại.", None
        return f"{raw_symbol.upper()} không phải cặp USDT hợp lệ trên {market.upper()}.", None

    leverage = 0
    if market == "futures":
        parsed = _parse_float_text(body.get("leverage"))
        if parsed is None or parsed != int(parsed) or not (1 <= int(parsed) <= 50):
            return "Đòn bẩy phải là số nguyên từ 1 đến 50.", None
        leverage = int(parsed)

    # H13: the same parser every other capital layer uses ("1,000" → 1000,
    # "1.000" → 1.0, "1 000" → 1000) — never a second, different rule.
    from core.analyze import _capital_parse_qty

    qty = _capital_parse_qty(body.get("qty"))
    if qty <= 0 or qty > 10000:
        return "Khối lượng phải là số dương, tối đa 10000 USDT.", None
    try:
        infos = auto_scan_min_order_infos(symbol, market, leverage=leverage)
    except Exception as exc:  # noqa: BLE001 - never expose exchange/DB details
        print(f"[MINIAPP] min order lookup failed market={market} error={type(exc).__name__}", flush=True)
        return "Không đọc được mức tối thiểu lúc này.", None
    info = next((item for item in infos if item.get("usdt_min")), None)
    if info is None:
        return f"Không đọc được mức tối thiểu cho {symbol} lúc này.", None
    usdt_min = float(info["usdt_min"])
    if qty + 1e-9 < usdt_min:
        return f"Khối lượng tối thiểu cho {symbol} là {usdt_min:.2f} USDT.", None

    # The per-user "Tỷ trọng TP1" slider is gone: every plan now closes 100 % of the position at
    # ONE level, and the model chooses which (`muc_tieu_chot`). The stored value stays only as a
    # harmless default for legacy callers; a client that still sends `tp1_percent` is accepted.
    raw_percent = body.get("tp1_percent")
    if raw_percent is None:
        percent = 100.0
    else:
        percent = _parse_float_text(raw_percent)
        if percent is None or not (0 <= percent <= 100):
            return "Tỷ lệ chốt lời phải từ 0% đến 100%.", None

    # Spot-only "Chế độ" ("Ngắn hạn" = short / "Dài hạn" = long). An older client that does
    # not send it keeps the mode already stored for this agent (default: long).
    mode: str | None = None
    if market == "spot":
        from core.agent_mode import SPOT_SCAN_MODES, normalize_spot_mode
        raw_mode = str(body.get("mode") or "").strip().lower()
        if raw_mode:
            if raw_mode not in SPOT_SCAN_MODES:
                return "Chế độ chỉ nhận Ngắn hạn hoặc Dài hạn.", None
            mode = raw_mode
        else:
            stored = (get_miniapp_agent_configs(user_id, market).get(agent) or {}).get("mode")
            mode = normalize_spot_mode(stored)

    existing = _roster_symbols(user_id, market)
    duplicate = _duplicate_coin_error(user_id, market, agent, symbol)
    if duplicate:
        return duplicate, None

    cfg = get_auto_scan_market_settings(user_id, market) or {}
    chat_id = int(cfg.get("chat_id") or user_id)

    # Block the save when the wallet cannot cover the capital this configuration needs
    # (requirement = qty × max(1, leverage × FUTURES_BALANCE_RISK_PCT) for Futures; Spot = qty).
    # Runs BEFORE any write so a rejected config never reaches the DB — the popup stays open
    # and shows this message inline.
    #
    # ONE NUMBER (A9/A10/A11/A14/A18). `core.analyze.capital_save_plan` scores the UNION of the
    # two scopes this gate used to check separately — the agent on its own (candidate coin + the
    # coin it holds now) AND the whole tab — and returns ONE triple
    # {required, reserved, need}. The wallet is compared against exactly `need`, the same number
    # `GET /api/capital-preview` paints in the Config Drawer, so the red "còn thiếu" line and
    # this rejection can never quote different amounts. Money the exchange ALREADY holds for a
    # live order/position is deducted per coin (`reserved`); a position at a LOSS holds less
    # than its requirement (equity), a position carrying extra margin holds more (A4).
    old_symbol = str(existing.get(agent) or "").upper()
    plan: dict = {}
    try:
        from execution import executor as _ex
        from credentials.key_store import get_api_keys as _get_keys
        from core.analyze import capital_save_plan, capital_short_message
        _keys = _get_keys(user_id)
        if _keys:
            plan = capital_save_plan(
                user_id, market, agent, symbol, qty, leverage,
                old_symbol=old_symbol, keys=_keys)
    except Exception as exc:
        # Fail CLOSED: a balance check that never ran must block the save, or a
        # config the wallet cannot cover would reach the DB unnoticed.
        print(f"[MINIAPP] balance pre-check crashed market={market} "
              f"symbol={symbol} error={type(exc).__name__}: {str(exc)[:200]}", flush=True)
        return "Không kiểm tra được số dư lúc này, thử lại sau.", None

    if plan:
        invalid = list(plan.get("invalid") or [])
        for one in invalid:
            # D8/M18: a coin of an agent that is off / over the admin limit does not spend
            # money and is dropped from the total — logged, never silently ignored.
            print(f"[CAPITAL] skip {one}: qty config unreadable -> not counted", flush=True)
        # K16: a symbol BEING SAVED whose Qty cannot be read must BLOCK — dropping it from the
        # total and then saving means saving an agent without a valid quantity (the plan marks
        # itself blocked and reports NULL amounts for it). A symbol that merely already sits in
        # the session is only logged.
        if plan.get("blocked") or symbol in invalid or plan.get("required") is None:
            return (str(plan.get("reason") or "")
                    or f"Cấu hình {agent}/{symbol} không hợp lệ — kiểm tra lại Khối lượng.",
                    None)
        total = float(plan.get("need") or 0.0)
        if total > 0 and _keys:
            try:
                _ex.verify_order_balance(
                    _ex.FUTURES_API_BASE if market == "futures" else _ex.SPOT_API_BASE,
                    _keys, symbol, market, total,
                    leverage=leverage or 1,
                )
            except _ex.ExecutorError as exc:
                # Only -2019 really means "wallet too small"; network and rate-limit errors
                # must not be reported as insufficient funds.
                if str(getattr(exc, "code", "")) == "-2019":
                    # The SAME sentence `GET /api/capital-preview` gives the drawer
                    # (`capital_short_message` on the same parts), plus the "what to do" advice.
                    return capital_short_message(total, plan.get("texts"), advice=True), None
                print(f"[MINIAPP] total balance check failed market={market} "
                      f"symbol={symbol} error={type(exc).__name__}:{getattr(exc, 'code', None)}",
                      flush=True)
                return "Không kiểm tra được số dư lúc này, thử lại sau.", None

    previous = str(existing.get(agent) or "").upper()
    current = [s.strip().upper() for s in str(cfg.get("symbol") or "").split(",") if s.strip()]
    qty_text = str(int(qty)) if float(qty).is_integer() else f"{qty:g}"
    # "Chế độ" exists on Spot only: a Futures card is saved exactly as before, without the
    # keyword at all (nothing about Futures sizing/scanning may depend on this feature).
    mode_kwargs = {"mode": mode} if market == "spot" else {}
    try:
        set_miniapp_agent_settings(
            user_id, market, agent, symbol, qty_text, leverage, percent / 100.0,
            **mode_kwargs,
        )
    except sqlite3.IntegrityError:
        # DB trigger backstop for two concurrent saves racing the pre-check.
        return (
            f"{symbol} vừa được agent khác trong tab này sử dụng — thử lại sau.",
            None,
        )
    # The session symbol list is also the enabled-agent selection. Editing an
    # agent that is currently OFF must only save its config — never add its coin
    # to a running session, otherwise "Change" silently turns the agent on.
    was_selected = bool(previous and previous in current)
    if was_selected:
        merged = [s for s in current if s != previous]
        if symbol not in merged:
            merged.append(symbol)
    else:
        merged = list(current)
    try:
        save_auto_scan_market_config(
            user_id, market, merged, qty_text, leverage, percent / 100.0, chat_id,
            update_sizing=False,
        )
    except ValueError as exc:
        return str(exc), None
    active_plan = get_active_agent_plan_snapshot(user_id, market, agent, symbol)
    payload = {
        "agent": agent, "symbol": symbol, "qty": qty_text,
        "leverage": leverage, "tp1_share": percent / 100.0,
        "applies_to": "next_plan" if active_plan else "immediate",
        "active_plan": active_plan,
    }
    if mode is not None:
        # Spot only — echo back what was stored so the client stays in sync.
        payload["mode"] = mode
    if active_plan:
        payload["notice"] = (
            f"Agent {agent} đang có lệnh trên {active_plan.get('symbol')}. "
            "Cấu hình mới (coin/đòn bẩy/khối lượng) chỉ áp dụng từ lệnh tiếp theo; "
            "lệnh đang chạy giữ nguyên thông số cũ."
        )
    return None, payload


def _tg_get_chat(user_id: int) -> dict | None:
    """Chat info for a user the bot already knows; None when the id is unknown."""
    if not BOT_TOKEN:
        return None
    try:
        import requests
        response = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getChat",
            params={"chat_id": user_id},
            timeout=10,
        )
        payload = response.json()
    except Exception:
        return None
    if not payload.get("ok"):
        return None
    return payload.get("result") or {}


def _admin_add_user(raw_user_id) -> tuple[str | None, dict | None]:
    """(error, stored_user) — verify the id on Telegram, then persist it."""
    try:
        user_id = int(str(raw_user_id).strip())
    except (TypeError, ValueError):
        return "User ID không tồn tại", None
    if not (0 < user_id <= 2**52):
        return "User ID không tồn tại", None
    chat = _tg_get_chat(user_id)
    if not chat:
        return "User ID không tồn tại", None
    username = str(chat.get("username") or chat.get("first_name") or user_id)
    add_whitelist_user(user_id, username)
    return None, {"user_id": user_id, "username": username}


def _admin_delete_user(raw_user_id) -> None:
    try:
        user_id = int(str(raw_user_id).strip())
    except (TypeError, ValueError):
        return
    remove_whitelist_user(user_id)


def _stop_user_streams(user_id: int) -> None:
    """Drop websocket workers pinned to the old key before replacing it."""
    existing_keys = None
    try:
        from credentials.key_store import get_api_keys
        existing_keys = get_api_keys(user_id)
    except Exception:
        existing_keys = None
    try:
        from streams.futures_user_stream import stop_futures_user_stream
        stop_futures_user_stream(user_id, existing_keys)
    except Exception:
        pass
    try:
        from streams.spot_user_stream import stop_spot_user_stream
        stop_spot_user_stream(user_id, existing_keys)
    except Exception:
        pass


def _save_api_key(user_id: int, api_key: str, secret: str) -> str | None:
    """Validate the pair against Binance for both markets, then persist it.

    Returns an error message on failure; the credentials are never echoed back and
    never logged, and no exception text ever reaches the caller (a Binance/HTTP
    error string can quote the request that carried them).
    """
    if not _valid_credential_text(api_key) or not _valid_credential_text(secret):
        return "API key không hợp lệ"
    from execution.executor import validate_api_credentials
    from credentials.key_store import save_api_keys
    try:
        checked = validate_api_credentials((api_key, secret), ("futures", "spot"))
    except Exception:
        return "API key không hợp lệ"
    # A valid, readable key may be stored before the trade permissions are
    # enabled; the UI then shows each market as "Not enabled" instead of forcing
    # the user to re-add the key after ticking the boxes on Binance.
    if not checked or not any(
        details.get("key_valid") or details.get("ok") for details in checked.values()
    ):
        return "API key không hợp lệ"
    _stop_user_streams(user_id)
    try:
        save_api_keys(user_id, api_key, secret)
    except Exception:
        # Fail-closed AND explicit: a missing/rotated DATA_ENCRYPTION_KEY used to
        # escape this function and answer 500 "internal error" with no hint that
        # nothing was stored. The cause stays in the log, the key never does.
        print(f"[MINIAPP] key persist failed user={user_id}", flush=True)
        return "Không lưu được API key lúc này, thử lại sau."
    return None


def _delete_api_key(user_id: int) -> None:
    """Remove the stored key so the user can add a fresh pair afterwards."""
    from credentials.key_store import delete_api_keys

    _stop_user_streams(user_id)
    delete_api_keys(user_id)


class LimitedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server with a hard cap against connection exhaustion."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, handler_class):
        super().__init__(server_address, handler_class)
        self._worker_slots = threading.BoundedSemaphore(MAX_HTTP_WORKERS)

    def process_request(self, request, client_address):
        if not self._worker_slots.acquire(blocking=False):
            try:
                request.shutdown(2)
            except OSError:
                pass
            request.close()
            return

        def run_request():
            try:
                self.process_request_thread(request, client_address)
            finally:
                self._worker_slots.release()

        thread = threading.Thread(
            target=run_request,
            name="miniapp-http-worker",
            daemon=True,
        )
        thread.start()


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload: object, content_type: str = "application/json") -> None:
        body = payload if isinstance(payload, bytes) else (
            json.dumps(_json_safe(payload), ensure_ascii=False, allow_nan=False).encode()
            if content_type == "application/json" else str(payload).encode()
        )
        try:
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            if content_type == "text/html":
                # script-src stays free of 'unsafe-inline' (that is the XSS gate).
                # The Google Fonts stylesheet/fonts the app links in __root.tsx must be
                # allowed or the Mini App renders in fallback fonts; the inline style
                # ALLOWANCE is required by React's style attributes and the chart's
                # CSS-var <style> block — CSS injection only, never script.
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self' https://telegram.org; "
                    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                    "font-src https://fonts.gstatic.com; "
                    "img-src 'self' data:; connect-src 'self'; "
                    "object-src 'none'; frame-src 'none'; worker-src 'none'; "
                    "base-uri 'none'; form-action 'self'; "
                    "frame-ancestors https://web.telegram.org https://webk.telegram.org "
                    "https://webz.telegram.org https://*.telegram.org https://telegram.org "
                    "https://*.t.me",
                )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # A browser/webview closing during a refresh is normal. Do not emit
            # a traceback that can drown out real failures in service logs.
            return

    def _api_guard(self, *, user_id: int | None, write: bool = False) -> bool:
        if not _origin_allowed(self):
            self._send(403, {"error": "Origin không được phép."})
            return False
        # Read refreshes and writes must not share a bucket. The Mini App polls
        # several GET endpoints every few seconds; sharing that bucket caused
        # normal polling to exhaust the POST budget and made settings saves
        # fail with a misleading 429.
        key = ("write:" if write else "read:") + _request_rate_key(self, user_id)
        limit, window = (30, 60.0) if write else (120, 60.0)
        allowed, retry_after = _rate_limit(key, limit, window)
        if not allowed:
            del retry_after
            self._send(429, {"error": "Quá nhiều yêu cầu, thử lại sau."})
            return False
        return True

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            if not _rate_limit(f"health:{_client_ip(self)}", 30, 60.0)[0]:
                self._send(429, {"error": "too many requests"})
                return
            self._send(200, {"ok": True})
            return
        if parsed.path in {"/", "/index.html", "/preview"}:
            self._serve_file("index.html", "text/html")
            return
        if parsed.path.startswith("/assets/"):
            name = parsed.path.removeprefix("/assets/")
            content_type = {"css": "text/css", "js": "application/javascript", "svg": "image/svg+xml", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "ico": "image/x-icon"}.get(
                name.rsplit(".", 1)[-1], "text/plain"
            )
            self._serve_file(name, content_type)
            return
        if parsed.path.startswith("/api/"):
            # An unexpected error inside a read endpoint used to escape do_GET,
            # which drops the connection without any response. The Mini App sees
            # a network error and keeps the last painted cards forever (a stuck
            # agent card, no way to tell what happened). Answer with a JSON 500
            # instead, exactly like do_POST already does.
            try:
                self._api_get(parsed)
            except Exception as exc:  # noqa: BLE001 - the request must still answer
                print(f"[MINIAPP] GET {parsed.path} failed: "
                      f"{type(exc).__name__}: {str(exc)[:200]}", flush=True)
                try:
                    self._send(500, {"error": "Máy chủ gặp sự cố, vui lòng thử lại sau."})
                except Exception:
                    pass
            return
        # SPA fallback: serve index.html for any non-API, non-asset route
        self._serve_file("index.html", "text/html")

    def _api_get(self, parsed) -> None:
        """Routes every authenticated GET /api/* read (see do_GET)."""
        raw = self.headers.get("X-Telegram-Init-Data", "")
        user_id = _validate_init_data(raw)
        if not user_id:
            self._send(401, {"error": "Mini App session không hợp lệ."})
            return
        if not self._api_guard(user_id=user_id):
            return
        # Settings stays open to every valid Telegram session so an unknown
        # user can read their own User id and ask an admin to add them.
        if parsed.path != "/api/settings" and not _is_authorized(user_id):
            self._send(401, {"error": "Mini App session không hợp lệ hoặc tài khoản chưa kích hoạt."})
            return
        if parsed.path == "/api/symbols":
            market = (parse_qs(parsed.query).get("market") or [""])[0].lower()
            if market not in {"futures", "spot"}:
                self._send(400, {"error": "market phải là futures hoặc spot"})
                return
            from core.analyze import get_binance_symbols
            known = get_binance_symbols(market)
            if not known:
                self._send(503, {"error": "Không tải được danh sách coin."})
                return
            # 5-minute cache already in get_binance_symbols → return it once and
            # the client keeps the same session to validate coins while typing.
            self._send(200, {"symbols": sorted(known)})
            return
        if parsed.path == "/api/market":
            query = parse_qs(parsed.query)
            market = (query.get("market") or [""])[0].lower()
            if market not in {"futures", "spot"}:
                self._send(400, {"error": "market phải là futures hoặc spot"})
                return
            # light=1 is the 3s wallet-card poll (balance + today's PNL only);
            # without it the Mini App gets the full 60s page payload.
            light = (query.get("light") or [""])[0].strip().lower() in {"1", "true", "yes", "on"}
            self._send(200, _safe_market_portfolio(user_id, market) if light
                       else _safe_market_data(user_id, market))
            return
        if parsed.path == "/api/capital-preview":
            # The Config Drawer's realtime "còn thiếu X USDT" number. It runs the SAME
            # function as the save gate (`core.analyze.capital_save_plan`), so a preview
            # can never look affordable while the authoritative save would reject: the
            # two are the same call with the same candidate config.
            #
            # A17 — one budget and one second of memoisation: the drawer fires one request per
            # settled keystroke (and per wallet change), each of which used to cost two
            # `positionRisk` reads. A burst of typing now costs ONE compute per candidate.
            if not _rate_limit(f"capital-preview:{user_id}",
                               CAPITAL_PREVIEW_RATE_LIMIT, 1.0)[0]:
                self._send(429, {"error": "Quá nhiều yêu cầu, thử lại sau."})
                return
            query = parse_qs(parsed.query)
            market = (query.get("market") or [""])[0].lower()
            if market not in {"futures", "spot"}:
                self._send(400, {"error": "market phải là futures hoặc spot"})
                return
            agent = (query.get("agent") or [""])[0].strip()
            if agent not in dict(AGENT_DEFAULTS[market]):
                self._send(400, {"error": "Agent không hợp lệ."})
                return
            if agent not in _unlocked_agent_names(market):
                self._send(400, {"error": "Agent chưa được kích hoạt."})
                return
            raw_symbol = (query.get("symbol") or [""])[0].strip()
            if not raw_symbol:
                self._send(400, {"error": "Tiền điện tử không được để trống."})
                return
            from core.analyze import (
                capital_save_plan,
                check_binance_symbol,
                get_binance_symbols,
            )
            ok, symbol = check_binance_symbol(raw_symbol, market)
            if not ok:
                if get_binance_symbols(market) is None:
                    self._send(503, {"error": "Không kiểm tra được coin lúc này, vui lòng thử lại."})
                    return
                self._send(400, {
                    "error": (f"{raw_symbol.upper()} không phải cặp USDT hợp lệ "
                              f"trên {market.upper()}."),
                })
                return
            # Spot is unleveraged: the server forces x1 (`_capital_leverage`), mirroring the
            # save that always posts 0 there.
            leverage = (query.get("leverage") or ["0"])[0]
            qty = (query.get("qty") or [""])[0]
            # Spot-only "Chế độ" — part of the candidate for the same reason the save takes
            # it (one payload describes the whole config), and validated with the same rule.
            # It cannot move a number: Spot is scored at x1 and the mode only picks the
            # frame set the scanner uses.
            mode: str | None = None
            if market == "spot":
                from core.agent_mode import SPOT_SCAN_MODES, normalize_spot_mode
                from core.analyze import get_miniapp_agent_configs

                raw_mode = (query.get("mode") or [""])[0].strip().lower()
                if raw_mode and raw_mode not in SPOT_SCAN_MODES:
                    self._send(400, {"error": "Chế độ chỉ nhận Ngắn hạn hoặc Dài hạn."})
                    return
                if raw_mode:
                    mode = raw_mode
                else:
                    try:
                        stored = (get_miniapp_agent_configs(user_id, market)
                                  .get(agent) or {}).get("mode")
                    except Exception:  # noqa: BLE001 - an unknown mode only echoes nothing
                        stored = None
                    mode = normalize_spot_mode(stored)
            try:
                # A17 — the same candidate inside one second is the SAME answer: serve the
                # memoised plan (0 positionRisk reads) instead of recomputing it per keystroke.
                cache_key = _capital_preview_cache_key(
                    user_id, market, agent, symbol, qty, leverage, mode)
                plan = _capital_preview_cache_get(cache_key)
                if plan is None:
                    plan = capital_save_plan(user_id, market, agent, symbol, qty, leverage)
                    _capital_preview_cache_put(cache_key, plan)
            except Exception as exc:  # noqa: BLE001 - never leak exchange/DB internals
                print(f"[MINIAPP] capital preview failed market={market} "
                      f"symbol={symbol} error={type(exc).__name__}: {str(exc)[:120]}",
                      flush=True)
                self._send(503, {"error": CAPITAL_PREVIEW_FAILED_REASON})
                return
            # A13 — the SAME live wallet read the save compares with. `_read_balance` reads
            # `/fapi/v2/account.availableBalance` (Futures) / the USDT `free` balance (Spot),
            # which is exactly the field pair `executor.verify_order_balance` checks. It is
            # deliberately NOT the 3 s cached card read used before: that one answers `None` on
            # failure, and a preview built on it could call an unverified config "affordable".
            balance, _balance_note = _read_balance(user_id, market)
            # A14b — the save's own guards, so preview and save cannot disagree: a coin another
            # agent of the tab already owns (the save rejects it before any capital maths) and a
            # candidate whose qty cannot be scored (the plan is `blocked`, triple = null).
            duplicate = _duplicate_coin_error(user_id, market, agent, symbol)
            blocked, reason = _capital_preview_verdict(plan, balance, duplicate)
            self._send(200, {
                "ok": True, **plan, "mode": mode, "balance": balance,
                "blocked": blocked, "reason": reason,
            })
            return
        if parsed.path == "/api/agent-status":
            query = parse_qs(parsed.query)
            market = (query.get("market") or [""])[0].lower()
            focus = (query.get("focus") or [""])[0].strip()
            if market not in {"futures", "spot"}:
                self._send(400, {"error": "market phải là futures hoặc spot"})
                return
            self._send(200, _safe_agent_status(user_id, market, focus))
            return
        if parsed.path == "/api/agent-pnl":
            query = parse_qs(parsed.query)
            market = (query.get("market") or [""])[0].lower()
            symbol = (query.get("symbol") or [""])[0].strip().upper()
            exchange_symbol = (query.get("exchange_symbol") or [symbol])[0].strip().upper()
            direction = (query.get("direction") or [""])[0].strip().upper()
            plan_id = (query.get("plan_id") or [""])[0].strip() or None
            if market not in {"futures", "spot"} or not symbol:
                self._send(400, {"error": "market/symbol không hợp lệ"})
                return
            self._send(200, _read_agent_pnl(
                user_id, market, symbol, exchange_symbol, direction, plan_id))
            return
        if parsed.path == "/api/price":
            query = parse_qs(parsed.query)
            market = (query.get("market") or [""])[0].lower()
            symbol = (query.get("symbol") or [""])[0].strip().upper()
            if market not in {"futures", "spot"} or not symbol:
                self._send(400, {"error": "market/symbol không hợp lệ"})
                return
            price = _read_last_price(market, symbol)
            # Feed the last-known cache (see _safe_agent_status) — a price read here keeps
            # the non-focused cards painted on the next 3 s tick.
            _remember_last_price(user_id, market, symbol, price)
            self._send(200, {
                "market": market, "symbol": symbol,
                "price": price, "text": _price_text(price),
            })
            return
        if parsed.path == "/api/users":
            if not is_admin(user_id):
                self._send(403, {"error": "Không có quyền admin."})
                return
            users = list_whitelist_users()
            # Resolve legacy empty usernames in bounded batches. The admin
            # list can contain many users; one getChat per row with no cap
            # would make the modal hang on Telegram rate limits.
            pending = [entry for entry in users if not entry.get("username")][:20]
            for entry in pending:
                entry["username"] = _resolve_username(entry["user_id"], "")
            self._send(200, {"users": users})
            return
        if parsed.path == "/api/settings":
            self._send(200, _settings_payload(user_id))
            return
        if parsed.path == "/api/predict/status":
            with _PREDICT_JOBS_LOCK:
                job = dict(_PREDICT_JOBS.get(user_id) or {"state": "idle"})
            self._send(200, job)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path not in {"/api/market-agents", "/api/agent-settings", "/api/key", "/api/key/delete", "/api/users", "/api/users/delete", "/api/agent-count", "/api/notification-settings", "/api/predict/coin", "/api/predict/start"}:
            self._send(404, {"error": "not found"})
            return
        user_id = _validate_init_data(self.headers.get("X-Telegram-Init-Data", ""))
        if not user_id:
            self._send(401, {"error": "Mini App session không hợp lệ."})
            return
        if not self._api_guard(user_id=user_id, write=True):
            return
        if parsed.path == "/api/key":
            allowed, _ = _rate_limit(f"key-write:{user_id}", 5, 600.0)
            if not allowed:
                self._send(429, {"error": "Quá nhiều lần kiểm tra API key, thử lại sau."})
                return
        if not _is_authorized(user_id):
            self._send(401, {"error": "Mini App session không hợp lệ hoặc tài khoản chưa kích hoạt."})
            return
        if parsed.path in {"/api/users", "/api/users/delete", "/api/agent-count"} and not is_admin(user_id):
            self._send(403, {"error": "Không có quyền admin."})
            return
        try:
            if self.headers.get("Transfer-Encoding", "").lower() not in {"", "identity"}:
                self._send(411, {"error": "Content-Length bắt buộc."})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send(400, {"error": "Content-Length không hợp lệ."})
                return
            if length < 0 or length > MAX_BODY_BYTES:
                self._send(413, {"error": "Request quá lớn."})
                return
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("body phải là JSON object")
            if parsed.path == "/api/predict/coin":
                from core.analyze import predict_chat_coin
                ok, symbol, message = predict_chat_coin(str(body.get("coin") or ""))
                self._send(200, {"valid": ok, "symbol": symbol, "message": message})
                return
            if parsed.path == "/api/predict/start":
                from core.analyze import parse_predict_horizon, predict_chat_coin
                horizon = parse_predict_horizon(str(body.get("horizon") or ""))
                if horizon is None:
                    self._send(400, {
                        "message": "Khung thời gian không hợp lệ. Ví dụ: ngắn, dài hạn.",
                    })
                    return
                ok, symbol, message = predict_chat_coin(str(body.get("coin") or ""))
                if not ok:
                    self._send(400, {"message": message})
                    return
                with _PREDICT_JOBS_LOCK:
                    existing = _PREDICT_JOBS.get(user_id)
                    running = bool(existing and existing.get("state") == "running")
                    # A hung worker must not 409 forever: a running job older than
                    # 15 minutes is treated as dead and replaced.
                    stale = (running and time.time()
                             - float(existing.get("started_at") or 0) > 15 * 60)
                    if running and not stale:
                        self._send(409, {"state": "running"})
                        return
                    if stale:
                        print(f"[PREDICT] {symbol}/{horizon}: expired stale running job "
                              f"started_at={existing.get('started_at')}", flush=True)
                    job = {"state": "running", "symbol": symbol, "horizon": horizon,
                           "text": "", "error": "", "started_at": time.time()}
                    _PREDICT_JOBS[user_id] = job

                def _run_predict(job=job, symbol=symbol, horizon=horizon, uid=user_id):
                    # Build the finished payload locally, then swap it in under the
                    # lock: mutating the live dict let a reader see state="done"
                    # while text was still empty.
                    def _finish(**updates):
                        finished = {**job, **updates}
                        with _PREDICT_JOBS_LOCK:
                            if _PREDICT_JOBS.get(uid) is job:
                                _PREDICT_JOBS[uid] = finished

                    try:
                        from core import analyze as _an
                        result = asyncio.run(_an.predict_chat_analysis(symbol, horizon))
                        text = str(result.get("text") or "")
                        _finish(state="done", text=text, error="")
                        # Same content printed in the chatbox → send to Telegram if
                        # the user enabled notifications in Settings.
                        send_predict_telegram(uid, symbol, text)
                    except Exception as exc:
                        print(f"[PREDICT] {symbol}/{horizon}: {type(exc).__name__}: {str(exc)[:200]}",
                              flush=True)
                        _finish(state="error",
                                error="Không phân tích được lúc này, thử lại sau.")

                threading.Thread(target=_run_predict, name="predict-chat",
                                 daemon=True).start()
                self._send(200, {"state": "running", "symbol": symbol, "horizon": horizon})
                return
            if parsed.path == "/api/agent-settings":
                error, payload = _save_agent_settings(user_id, body)
                if error:
                    self._send(400, {"error": error})
                else:
                    self._send(200, {"ok": True, **(payload or {})})
                return
            if parsed.path == "/api/notification-settings":
                enabled = body.get("plan_notifications_enabled")
                if not isinstance(enabled, bool):
                    self._send(400, {"error": "plan_notifications_enabled phải là boolean."})
                    return
                set_plan_notifications_enabled(user_id, enabled)
                self._send(200, {
                    "ok": True,
                    "plan_notifications_enabled": enabled,
                })
                return
            if parsed.path == "/api/users/delete":
                _admin_delete_user(body.get("user_id"))
                self._send(200, {"ok": True})
                return
            if parsed.path == "/api/users":
                error, user = _admin_add_user(body.get("user_id"))
                if error:
                    self._send(400, {"error": error})
                else:
                    self._send(200, {"ok": True, "user": user})
                return
            if parsed.path == "/api/agent-count":
                from core.analyze import set_agent_count
                try:
                    count = set_agent_count(body.get("count"))
                except (ValueError, TypeError) as exc:
                    self._send(400, {"error": str(exc)})
                    return
                _reset_locked_agent_configs(count)
                self._send(200, {"ok": True, "agent_count": count})
                return
            if parsed.path == "/api/key/delete":
                _delete_api_key(user_id)
                self._send(200, {"ok": True, "api_status": "missing"})
                return
            if parsed.path == "/api/key":
                # The most sensitive body in the app: exact field set, exact types.
                # An unknown field or a non-string credential is a 400 and nothing
                # is forwarded to Binance or written to the key store.
                unknown = _unknown_fields(body, API_KEY_BODY_FIELDS)
                if unknown:
                    self._send(400, {"error": "Yêu cầu không hợp lệ."})
                    return
                api_key, secret = body.get("api_key"), body.get("secret")
                if not _valid_credential_text(api_key) or not _valid_credential_text(secret):
                    self._send(400, {"error": "API key không hợp lệ"})
                    return
                error = _save_api_key(
                    user_id, str(api_key).strip(), str(secret).strip())
                if error:
                    self._send(400, {"error": error})
                else:
                    self._send(200, {"ok": True, "api_status": "ok"})
                return
            if parsed.path != "/api/market-agents":
                # Only /api/market-agents falls out of the chain above; any other
                # path must NOT be handled as "set the agent selection" (that used
                # to answer an unimplemented endpoint with a confusing 400).
                self._send(404, {"error": "not found"})
                return
            unknown = _unknown_fields(body, MARKET_AGENTS_BODY_FIELDS)
            if unknown:
                self._send(400, {"error": "Yêu cầu không hợp lệ."})
                return
            market = str(body.get("market") or "").lower()
            symbols_body = body.get("symbols")
            if not isinstance(symbols_body, list):
                # Require an explicit list: a bare string would iterate character by character
                # and a missing field must not silently turn every agent off.
                self._send(400, {"error": "Danh sách agent không hợp lệ."})
                return
            raw_dry_run = body.get("dry_run", False)
            if not isinstance(raw_dry_run, bool):
                self._send(400, {"error": "dry_run phải là boolean."})
                return
            selected = [str(x).upper() for x in symbols_body]
            if market not in AGENT_DEFAULTS:
                self._send(400, {"error": "Danh sách agent không hợp lệ."})
                return
            unlocked_names = _unlocked_agent_names(market)
            roster_syms = _roster_symbols(user_id, market)
            allowed = {
                str(roster_syms.get(name) or default).upper()
                for name, default in AGENT_DEFAULTS[market]
                if name in unlocked_names
            }
            if any(x not in allowed for x in selected):
                self._send(400, {"error": "Danh sách agent không hợp lệ."})
                return
            from core.analyze import get_auto_scan_market_settings as _get_mkt_cfg
            _cur_cfg = _get_mkt_cfg(user_id, market) or {}
            _cur_on = (
                {str(s).upper() for s in str(_cur_cfg.get("symbol") or "").split(",") if s.strip()}
                if _cur_cfg.get("user_enabled") else set()
            )
            _enabling_any = bool(set(selected) - _cur_on)
            # Turning agents OFF (`not _enabling_any`) must never be blocked by revoked API
            # permissions or incomplete configs on remaining agents.
            if _enabling_any and not _read_api_permissions(user_id).get(market):
                self._send(400, {"error": f"Chưa bật quyền giao dịch {market.upper()} cho API key."})
                return
            if _enabling_any and selected:
                from core.analyze import get_miniapp_agent_configs
                configs = get_miniapp_agent_configs(user_id, market)
                missing: list[str] = []
                for sym in sorted(set(selected) - _cur_on):
                    match = next(
                        (item for item in configs.values()
                         if item["symbol"] == sym and item.get("agent") in unlocked_names),
                        None,
                    )
                    if not _agent_config_complete(match, market):
                        label = (match or {}).get("agent") or next(
                            (name for name, default in AGENT_DEFAULTS[market] if default == sym),
                            sym,
                        )
                        if label not in missing:
                            missing.append(label)
                if missing:
                    fields = ("Tiền điện tử/Đòn bẩy/Khối lượng"
                              if market == "futures" else
                              "Tiền điện tử/Khối lượng")
                    self._send(400, {"error": (
                        "Agent chưa cấu hình đủ: " + ", ".join(missing)
                        + f". Vào Thay đổi để nhập đủ {fields} trước khi bật agent."
                    )})
                    return
            if raw_dry_run:
                # Toggle in "Select employees": run the EXACT same checks
                # as a real enable (key/permission/config/capital) but write
                # nothing — errors surface the moment the user flips the switch, without waiting for Save.
                # 2 branches run IN PARALLEL because each calls Binance live
                # (validate key + margin type | balance) → cuts toast latency by ~½.
                if selected:
                    from concurrent.futures import ThreadPoolExecutor
                    from core.analyze import (
                        _agent_enable_block_reason,
                        _agent_enable_capital_block,
                    )
                    symbols_csv = ",".join(selected)
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        block_future = pool.submit(
                            _agent_enable_block_reason, user_id, market, symbols_csv)
                        cap_future = pool.submit(
                            _agent_enable_capital_block, user_id, market, symbols_csv)
                        block = block_future.result()
                        cap_block = cap_future.result()
                    if block:
                        self._send(400, {"error": block, "enable_blocked": True})
                        return
                    if cap_block:
                        self._send(400, {"error": cap_block, "enable_blocked": True})
                        return
                self._send(200, {"ok": True, "dry_run": True})
                return
            result = _update_market_agent_selection(user_id, market, selected)
            if result.get("error"):
                self._send(400, result)
            else:
                self._send(200, result)
        except (ValueError, TypeError, json.JSONDecodeError):
            # Never echo the parser's own text: `invalid literal for int() with
            # base 10: '…'` quotes the submitted value back to the client.
            self._send(400, {"error": "Dữ liệu không hợp lệ."})
        except Exception as exc:
            # A crash inside /api/key must never print the posted credentials —
            # an exchange/HTTP error string can quote the request that carried
            # them. The path and the exception TYPE are enough to debug it.
            detail = (type(exc).__name__ if parsed.path == "/api/key"
                      else f"{exc}")
            print(f"[MINIAPP] POST {parsed.path} failed: {detail}", flush=True)
            try:
                self._send(500, {"error": "internal error"})
            except Exception:
                pass

    def _serve_file(self, name: str, content_type: str) -> None:
        target = (ROOT / name).resolve()
        if name.lower().endswith((".svg", ".png", ".jpg", ".jpeg", ".ico")):
            target = (ROOT / "assets" / name).resolve()
        if ROOT not in target.parents or not target.is_file():
            self._send(404, {"error": "not found"})
            return
        self._send(200, target.read_bytes(), content_type)

    def log_message(self, fmt: str, *args: object) -> None:
        return


def start_miniapp_server() -> None:
    global _server
    if _server is not None:
        return
    _server = LimitedThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=_server.serve_forever, name="miniapp-server", daemon=True).start()
    print(f"[MINIAPP] listening on {HOST}:{PORT}", flush=True)


def stop_miniapp_server() -> None:
    global _server
    if _server is not None:
        _server.shutdown()
        _server.server_close()
        _server = None
