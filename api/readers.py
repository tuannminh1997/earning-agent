"""Read/query helpers for the Telegram Mini App API.

Extracted verbatim from ``miniapp_server``. Names that other modules (or tests)
patch on ``miniapp_server`` are reached through lazy ``from miniapp_server import``
calls inside the function bodies, so attribute resolution stays identical to the
pre-split module; nothing here is imported from ``analyze`` at module level.
"""
from __future__ import annotations

import math
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def _is_authorized(user_id: int) -> bool:
    """Whitelisted users; admins stay authorized even when removed from the list."""
    from api.server import is_admin, is_user_whitelisted
    return bool(user_id) and (is_admin(user_id) or is_user_whitelisted(user_id))


def _read_api_check(user_id: int) -> dict:
    """Two independent checks for the stored key.

    - ``key_valid``: the key/secret is readable on Binance (signing works).
    - ``permissions``: per-market trade permission (Enable Spot & Margin /
      Enable Futures). A valid key can legitimately have both False.

    Without a readable key both permissions stay False.
    """
    from credentials.key_store import get_api_keys, KeyError_
    from api.server import _local_key_state

    result = {
        "local": _local_key_state(user_id),
        "key_valid": False,
        "permissions": {"futures": False, "spot": False},
        "errors": {"futures": "", "spot": ""},
    }
    if result["local"] != "ok":
        return result
    try:
        keys = get_api_keys(user_id)
    except KeyError_:
        result["local"] = "broken"
        return result
    except Exception:
        result["local"] = "broken"
        return result
    if not keys:
        result["local"] = "none"
        return result
    from execution.executor import validate_api_credentials
    try:
        checked = validate_api_credentials(keys, ("futures", "spot"))
    except Exception:
        return result
    for market in result["permissions"]:
        details = checked.get(market, {}) if isinstance(checked, dict) else {}
        result["permissions"][market] = bool(details.get("ok"))
        result["errors"][market] = str(details.get("error") or "")
        if details.get("key_valid"):
            result["key_valid"] = True
    return result


def _read_api_permissions(user_id: int) -> dict:
    """Per-market trade permission only: {futures: bool, spot: bool}."""
    from api.server import _read_api_check
    return _read_api_check(user_id)["permissions"]


def _local_key_state(user_id: int) -> str:
    """'none' (no stored key) | 'ok' | 'broken' (stored but unreadable)."""
    from credentials.key_store import get_api_keys, KeyError_

    try:
        keys = get_api_keys(user_id)
    except KeyError_:
        return "broken"
    except Exception:
        # A locked/corrupt key DB must degrade to "Needs checking", not break /api/market.
        return "broken"
    return "ok" if keys else "none"


def _api_status_live(
    user_id: int, perms: dict | None = None, key_valid: bool | None = None,
) -> str:
    """Connection status of the stored key: ok | missing | broken | invalid.

    This is ONLY about key validity. Trade permission is reported separately
    per market via ``permissions``, so a valid read-only key is still "ok"
    here while Futures/Spot show "Not enabled".
    """
    from api.server import _local_key_state, _read_api_check
    state = _local_key_state(user_id)
    if state == "none":
        return "missing"
    if state == "broken":
        return "broken"
    if key_valid is None:
        key_valid = _read_api_check(user_id)["key_valid"]
    return "ok" if key_valid else "invalid"


def _required_order_usdt(cfg: dict | None) -> float | None:
    """Configured order size in USDT, mirroring analyze._autoscan_balance_preflight.

    ``verify_order_balance`` compares this against the available balance for both
    markets (Spot quote notional / Futures initial margin), so the Mini App uses
    the exact same insufficiency criterion as the Auto Scan engine.
    """
    qty_raw = str((cfg or {}).get("qty") or "").strip()
    if not qty_raw:
        # Signal-only sessions still need a funding floor: an empty wallet
        # cannot open any order, so fall back to Binance's ~5 USDT minimum
        # notional instead of skipping the low-balance rest state entirely.
        return 5.0
    # H13: "1,000" → 1000, "1.000" → 1.0, "1 000" → 1000 — one shared parser so
    # the card, the drawer and the scan preflight can never disagree about what
    # the user typed.
    from core.analyze import _capital_parse_qty

    value = _capital_parse_qty(qty_raw)
    if value <= 0 or value > 10000:
        return None
    return value


def _agent_required_usdt(agent: dict, market: str = "futures",
                         user_id: int | None = None) -> float | None:
    """Per-agent required wallet capital; None for a signal-only agent (no qty).

    Uses ``required_with_fee`` (qty x max(1, leverage x FUTURES_BALANCE_RISK_PCT), plus the
    account's taker fee,
    rounded up to the symbol's quote step, ``execution/executor.py``) so the lock matches
    every other capital check. Spot has no leverage (0), and passing ``market`` keeps Spot
    at plain qty.

    G11/G12: a Futures card whose leverage is missing/unreadable used to fall
    back to x1, which UNDER-counts the requirement (qty instead of qty x 1.6) and
    keeps the card on "Scanning" while the wallet cannot fund it. Futures now
    assumes the app default x20 (logged once by ``_capital_leverage``); Spot
    stays x1.
    """
    from core.analyze import _capital_leverage

    raw = str((agent or {}).get("qty") or "").strip()
    if not raw:
        return None
    qty = _required_order_usdt({"qty": raw})
    if qty is None:
        return None
    from execution import executor as _ex
    leverage = _capital_leverage((agent or {}).get("leverage"), market,
                                 str((agent or {}).get("symbol") or ""))
    required = _ex.required_balance_usdt(qty, leverage, market)
    # R3: the card compares against the SAME demand the money gates compare (fee + step).
    return _ex.required_with_fee(user_id, market, str((agent or {}).get("symbol") or ""),
                                 required)


# Cross-agent need is stable between config/plan changes, and computing it can
# cost one signed positionRisk call. The 3s agent-status poll would otherwise
# hammer Binance (and re-decrypt the API key) on every tick. The TTL matches that
# 3s poll: a card can never show a lock computed from a value older than 3s.
_AGENT_NEED_CACHE: dict[tuple, tuple[float | None, float]] = {}
_AGENT_NEED_TTL = 3.0


def _agent_session_need(agents: list[dict], market: str,
                        user_id: int | None) -> float | None:
    """Total wallet amount still to be covered for EVERY enabled agent (None = unreadable).

    Same formula and the same single positionRisk read as ``analyze.capital_needs``
    (an agent already holding an order only contributes the part the exchange does NOT hold), so a card cannot say
    "Scanning" when that same agent's own preflight would block its scan.
    """
    if user_id is None:
        return None
    symbols: list[str] = []
    for agent in agents or []:
        if agent.get("state") == "Nghỉ ngơi":
            continue
        symbol = str(agent.get("symbol") or "").strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        return None
    # The DB path is part of the key so a per-test/alternate database can never
    # read a total computed against another wallet's config rows.
    from core.analyze import DB_PATH as _DB_PATH

    key = (str(_DB_PATH), int(user_id), str(market), tuple(symbols))
    with _BALANCE_CACHE_LOCK:
        hit = _AGENT_NEED_CACHE.get(key)
        if hit is not None and time.monotonic() - hit[1] < _AGENT_NEED_TTL:
            return hit[0]
    try:
        from core.analyze import capital_needs

        total, _parts, _invalid = capital_needs(user_id, market, symbols)
        value: float | None = max(0.0, float(total))
    except Exception as exc:  # noqa: BLE001 - fall back to the per-agent check
        print(f"[MINIAPP] cross-agent capital read failed market={market} "
              f"error={type(exc).__name__}", flush=True)
        value = None
    with _BALANCE_CACHE_LOCK:
        _AGENT_NEED_CACHE[key] = (value, time.monotonic())
        if len(_AGENT_NEED_CACHE) > 512:
            cutoff = time.monotonic() - _AGENT_NEED_TTL
            for stale in [k for k, (_v, ts) in _AGENT_NEED_CACHE.items()
                          if ts < cutoff]:
                _AGENT_NEED_CACHE.pop(stale, None)
    return value


# Per-agent capital numbers (`required` / `reserved` / `need`) the Mini App shows next to a
# card. They come from `core.analyze.capital_needs` — the SAME engine the save gate and the
# scan preflight use — never from a client-side re-derivation: the drawer used to subtract its
# own `agent.volume` estimate (or `locked / 2` on Spot) and under-stated the shortfall of a
# position at a LOSS (the exchange holds `equity = isolatedWallet + uPnL`, which is LESS).
# Computing it costs one positionRisk read, so it is cached for the 3 s poll window exactly
# like `_AGENT_NEED_CACHE`: a card can never show a number older than that.
_AGENT_CAPITAL_CACHE: dict[tuple, tuple[dict, float]] = {}
_AGENT_CAPITAL_TTL = 3.0


def _agent_capital_map(user_id: int | None, market: str, symbols) -> dict[str, dict]:
    """``{SYMBOL: {required, reserved, need}}`` for the CURRENT stored config (3s cache).

    One ``capital_needs(detail=…)`` call for every requested coin, so a row's numbers are the
    exact values the save gate would compare for that coin (equity for a funded position,
    entry margin for a pending order, partial rules, fee + quote step).
    """
    if user_id is None:
        return {}
    wanted: list[str] = []
    for raw in symbols or []:
        sym = str(raw or "").strip().upper()
        if sym and sym not in wanted:
            wanted.append(sym)
    if not wanted:
        return {}
    # The DB path is part of the key so an alternate/per-test database can never read
    # numbers computed against another wallet's config rows.
    from core.analyze import DB_PATH as _DB_PATH

    key = (str(_DB_PATH), int(user_id), str(market), tuple(wanted))
    with _BALANCE_CACHE_LOCK:
        hit = _AGENT_CAPITAL_CACHE.get(key)
        if hit is not None and time.monotonic() - hit[1] < _AGENT_CAPITAL_TTL:
            return {sym: dict(row) for sym, row in hit[0].items()}
    try:
        from core.analyze import capital_needs

        detail: dict = {}
        capital_needs(user_id, market, wanted, detail=detail)
        value = {str(sym): dict(row) for sym, row in detail.items()}
    except Exception as exc:  # noqa: BLE001 - a card without numbers is better than no payload
        print(f"[MINIAPP] per-agent capital read failed market={market} "
              f"error={type(exc).__name__}", flush=True)
        value = {}
    with _BALANCE_CACHE_LOCK:
        _AGENT_CAPITAL_CACHE[key] = (value, time.monotonic())
        if len(_AGENT_CAPITAL_CACHE) > 512:
            cutoff = time.monotonic() - _AGENT_CAPITAL_TTL
            for stale in [k for k, (_v, ts) in _AGENT_CAPITAL_CACHE.items()
                          if ts < cutoff]:
                _AGENT_CAPITAL_CACHE.pop(stale, None)
    return {sym: dict(row) for sym, row in value.items()}


def _apply_agent_balance_lock(agents: list[dict], balance: float | None,
                              market: str = "futures", *,
                              user_id: int | None = None) -> list[dict]:
    """Rest the scanning agent whose share of the wallet does not fit.

    Each agent has its own order size, so a5 USDT agent can rest while a1 USDT
    agent on the same wallet keeps scanning. Agents that already have a plan
    (Pending order / direction), are resting, or are unselected are left untouched.

    Cross-agent reservation (C5): when ``user_id`` is given, the OTHER enabled
    agents' needs are subtracted first — the same arithmetic as
    ``analyze._autoscan_balance_preflight`` — so the card shows "On hold"
    exactly when that agent's scan would be refused.

    Out of budget is NOT "Resting" (user turned off) — it is "On hold":
    the agent is on strike, re-enabled as soon as the wallet has funds (state
    recalculates on every request so it self-heals, no manual toggle needed).
    """
    if balance is None:
        # The wallet could not be read: this layer cannot prove an agent is funded, so it
        # says so out loud instead of silently painting every card "Scanning". The order
        # gate itself stays fail-closed in executor.verify_order_balance (it raises when the
        # account is unreadable), which is what actually protects the money.
        print(f"[MINIAPP] balance unreadable market={market} "
              f"agents={[a.get('name') for a in agents or []]} — giữ nguyên trạng thái thẻ, "
              f"preflight vẫn chặn lệnh", flush=True)
        return agents
    total_need = _agent_session_need(agents, market, user_id)
    rested: list[dict] = []
    for agent in agents:
        try:
            required = _agent_required_usdt(agent, market, user_id)
        except Exception as exc:  # noqa: BLE001 - one broken row must not blank every card
            # This function feeds BOTH card payloads. An unreadable qty/leverage
            # used to raise all the way out of the request, so the Mini App kept
            # the last painted state forever (a stuck "Scanning"/"On hold").
            print(f"[MINIAPP] agent capital read failed name={agent.get('name')!r} "
                  f"error={type(exc).__name__}: {str(exc)[:120]}", flush=True)
            required = None
        if agent.get("state") != "Đang quét" or required is None:
            rested.append(agent)
            continue
        # An agent that is only scanning has no position, so its own need is its
        # whole requirement; everything else in the session is the others' need.
        others_need = 0.0
        if total_need is not None:
            others_need = max(0.0, float(total_need) - max(0.0, float(required)))
        if balance - others_need < required:
            rested.append({**agent, "state": "Tạm khóa"})
        else:
            rested.append(agent)
    return rested


# Balance feeds the "Số dư khả dụng" card, which the Mini App polls every 3s
# (and /api/agent-status for the On hold lock on the very same tick). The TTL is
# therefore 3s: one Binance call per (user, market) per 3s keeps the wallet card
# fresh without hammering the API, and a value handed to the UI is never older
# than that 3s window.
def _vn_tz():
    try:
        return _vn_tz()
    except Exception:
        return timezone(timedelta(hours=7))


_BALANCE_CACHE: dict[tuple[int, str], tuple[float | None, str, float]] = {}
_BALANCE_CACHE_LOCK = threading.Lock()
_BALANCE_CACHE_TTL = 3.0


def _read_balance_cached(user_id: int, market: str) -> tuple[float | None, str]:
    """Shared by /api/market and /api/agent-status so both see the same wallet.

    The 3s wallet-card poll would otherwise flip On hold ↔ Scanning against a
    value read by the other payload (60s for the full /api/market agents read).

    A balance read must NEVER raise: both endpoints hang off this call, so one
    bad wallet read would kill the whole payload. The Mini App keeps the last
    painted card on a failed refresh, which leaves the agent frozen on whatever
    it showed last (e.g. "On hold" long after the user deposited again).
    A failure therefore degrades to "unknown" (None = no lock) and is cached for
    the same TTL as a real value, so a dead exchange cannot be hammered.
    """
    from api.server import _BALANCE_CACHE, _read_balance
    key = (int(user_id), str(market))
    with _BALANCE_CACHE_LOCK:
        hit = _BALANCE_CACHE.get(key)
        if hit is not None and time.monotonic() - hit[2] < _BALANCE_CACHE_TTL:
            return hit[0], hit[1]
    try:
        value, note = _read_balance(user_id, market)
    except Exception as exc:  # noqa: BLE001 - never take the card payloads down
        print(f"[MINIAPP] balance read crashed market={market} "
              f"error={type(exc).__name__}: {str(exc)[:120]}", flush=True)
        value, note = None, "Không tải được số dư lúc này"
    with _BALANCE_CACHE_LOCK:
        _BALANCE_CACHE[key] = (value, note, time.monotonic())
        if len(_BALANCE_CACHE) > 512:
            cutoff = time.monotonic() - _BALANCE_CACHE_TTL
            for stale in [k for k, (_v, _n, ts) in _BALANCE_CACHE.items()
                          if ts < cutoff]:
                _BALANCE_CACHE.pop(stale, None)
    return value, note


def _read_balance(user_id: int, market: str) -> tuple[float | None, str]:
    from credentials.key_store import get_api_keys
    try:
        keys = get_api_keys(user_id)
        if not keys:
            return None, "Chưa có API key"
        from execution import executor
        base = executor.FUTURES_API_BASE if market == "futures" else executor.SPOT_API_BASE
        path = "/fapi/v2/account" if market == "futures" else "/api/v3/account"
        payload = executor.signed_request(base, *keys, "GET", path, {})
        if market == "futures":
            value = _finite_float(payload.get("availableBalance"))
        else:
            row = next((x for x in payload.get("balances", []) if x.get("asset") == "USDT"), None)
            value = _finite_float((row or {}).get("free"))
        if value is None:
            return None, "Số dư trả về không hợp lệ"
        return value, ("Đã tải từ ví Futures" if market == "futures" else "Đã tải từ ví Spot")
    except Exception as exc:  # noqa: BLE001 - never expose exchange/DB details
        print(f"[MINIAPP] balance read failed market={market} error={type(exc).__name__}", flush=True)
        return None, "Không tải được số dư lúc này"


def _read_last_price(market: str, symbol: str) -> float | None:
    """Public last price on the plan's own market; never mix futures and spot."""
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        return None
    from execution import executor
    try:
        if market == "futures":
            base, path = executor.FUTURES_API_BASE, "/fapi/v1/ticker/price"
        elif market == "spot":
            base, path = executor.SPOT_API_BASE, "/api/v3/ticker/price"
        else:
            return None
        payload = executor.public_get(base, path, {"symbol": symbol})
        return _finite_float((payload or {}).get("price"))
    except Exception:
        return None


# The mark price of a card. Only the agent the user is LOOKING AT may spend a Binance call on
# a price read (the /api/agent-status poll is 3 s), so every price that IS read — the focused
# row, the detail modal (/api/agent-pnl) and /api/price — is remembered per
# (user, market, symbol) and re-emitted for every other card instead of ``None``. That is the
# rule the owner asked for: "keep the LAST KNOWN price, stale is fine" (the same one PnL
# follows) — no extra exchange call is ever made for a non-focused agent, and a coin that was
# never priced stays ``None`` because a price is never invented.
_LAST_PRICE_CACHE: dict[tuple[int, str, str], tuple[float, float]] = {}
_LAST_PRICE_CACHE_MAX = 2048


def _price_cache_key(user_id: int, market: str, symbol: str) -> tuple[int, str, str] | None:
    """Cache key of one coin (``None`` when the market/symbol cannot be trusted)."""
    symbol = str(symbol or "").strip().upper()
    market = str(market or "").strip().lower()
    if not symbol or not market:
        return None
    return (int(user_id), market, symbol)


def _remember_last_price(user_id: int, market: str, symbol: str,
                         price: float | None) -> float | None:
    """Store ``price`` as the last known mark price and return what a card may show.

    Returns ``price`` when it was readable, else the LAST KNOWN value for that coin (a failed
    re-read must not blank a card the user is watching), else ``None`` for a coin that was
    never priced.
    """
    value = _finite_float(price)
    key = _price_cache_key(user_id, market, symbol)
    if key is None:
        return value
    with _BALANCE_CACHE_LOCK:
        if value is not None:
            _LAST_PRICE_CACHE[key] = (value, time.monotonic())
            if len(_LAST_PRICE_CACHE) > _LAST_PRICE_CACHE_MAX:
                ordered = sorted(_LAST_PRICE_CACHE.items(), key=lambda item: item[1][1])
                for stale_key, _hit in ordered[:len(ordered) // 2]:
                    _LAST_PRICE_CACHE.pop(stale_key, None)
            return value
        hit = _LAST_PRICE_CACHE.get(key)
    return hit[0] if hit else None


def _last_known_price(user_id: int, market: str, symbol: str) -> float | None:
    """Last price already read for that coin (``None`` = never seen); never calls Binance."""
    key = _price_cache_key(user_id, market, symbol)
    if key is None:
        return None
    with _BALANCE_CACHE_LOCK:
        hit = _LAST_PRICE_CACHE.get(key)
    return hit[0] if hit else None


def _read_futures_unrealized(user_id: int, symbol: str, direction: str) -> float | None:
    """Live unrealized P/L of the plan's position (None when unreadable).

    Never raises, by contract: this runs INSIDE ``_read_agent_plans``'s row loop,
    and a raise there aborted the whole plan read — every card fell back to the
    default "Scanning" while its position was still open (a Searching jump with
    no terminal plan). A locked/unreadable key store was enough to trigger it.
    """
    try:
        from credentials.key_store import get_api_keys

        keys = get_api_keys(user_id)
        if not keys:
            return None
        from execution import executor

        payload = executor.signed_request(
            executor.FUTURES_API_BASE, *keys, "GET", "/fapi/v2/positionRisk",
            {"symbol": symbol},
        )
        positions = payload.get("data") if isinstance(payload, dict) else payload
        if isinstance(positions, dict):
            positions = [positions]
        total = 0.0
        found = False
        wanted = {str(direction or "").upper(), "BOTH"}
        for pos in positions or []:
            if str(pos.get("symbol")) != symbol:
                continue
            if str(pos.get("positionSide") or "BOTH").upper() not in wanted:
                continue
            total += _finite_float(pos.get("unRealizedProfit"), 0.0) or 0.0
            found = True
        return _finite_float(total) if found else 0.0
    except Exception:
        return None


def _read_pnl_detail(user_id: int, market: str, balance: float | None = None) -> dict:
    """Daily/intraday net P/L plus chart points and trade details.

    Every period additionally carries the four metrics the Performance page paints under
    "Lãi lớn nhất" / "Lỗ lớn nhất":

    * ``avg_leverage`` — mean leverage of the closed trades of that period, taken from the
      ledger's plan-time ``leverage`` column. ``None`` for Spot (unleveraged by definition)
      and ``None`` when no trade of the period has a known leverage.
    * ``long_pct`` / ``short_pct`` — percentage split of LONG vs SHORT closed trades in that
      period (Futures only; ``None`` on Spot or when the period has zero directional trades).
    * ``avg_rr`` — mean planned reward-to-risk ratio (`|chosen_tp - entry| / |entry - sl|`)
      across closed trades of that period with valid geometry (``None`` when none).
    * ``avg_volume`` — mean per-order capital in USDT (`qty / leverage` on Futures because
      `auto_scan_signals.qty` stores notional, plain `qty` on Spot; ``None`` when none).

    Averaging rule (never invented): each average is computed ONLY over the trades that
    actually HAVE the value — a trade with an unknown value is skipped instead of counting
    as ``0`` — and the field is ``None`` (never ``0``) when that leaves nothing to average,
    including a period with zero closed trades.
    """
    from credentials.auth import DB_PATH
    from core.analyze import _capital_parse_qty
    from core.tp_labels import chosen_tp_price

    base_columns = ("closed_at, realized_pnl, entry_commission, direction, "
                    "entry_price, entry_low, entry_high, sl, tp1, tp2, "
                    "plan_id, symbol, agent, close_reason")
    funding_rows: list[tuple] = []
    try:
        with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
            try:
                rows = conn.execute(
                    f"SELECT {base_columns}, leverage, tp1_share, qty "
                    "FROM auto_scan_signals "
                    "WHERE user_id=? AND mode=? AND closed_at IS NOT NULL "
                    # A plan the user took over (agent turned off) is theirs:
                    # never counted in the Mini App's reports.
                    "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
                    "ORDER BY closed_at ASC",
                    (user_id, market),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(
                    f"SELECT {base_columns}, NULL, NULL, NULL FROM auto_scan_signals "
                    "WHERE user_id=? AND mode=? AND closed_at IS NOT NULL "
                    "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
                    "ORDER BY closed_at ASC",
                    (user_id, market),
                ).fetchall()
            if market == "futures":
                try:
                    funding_rows = conn.execute(
                        "SELECT income_time, income FROM auto_scan_session_income "
                        "WHERE user_id=? AND income_type='FUNDING_FEE' AND income_time IS NOT NULL",
                        (user_id,),
                    ).fetchall()
                except sqlite3.Error:
                    funding_rows = []
    except sqlite3.Error:
        rows = []

    vn = _vn_tz()
    daily: dict = {}
    funding_by_day: dict = {}
    events: list[dict] = []
    trades_by_day: dict = {}
    for income_time, income_val in funding_rows:
        amt = _finite_float(income_val, None)
        ts_ms = _finite_float(income_time, None)
        if amt is None or ts_ms is None:
            continue
        f_day = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(vn).date()
        funding_by_day[f_day] = funding_by_day.get(f_day, 0.0) + amt
        daily[f_day] = daily.get(f_day, 0.0) + amt

    for (closed_at, realized, commission, direction, entry, entry_low, entry_high,
         sl, tp1, tp2, plan_id, symbol, agent, close_reason,
         leverage, tp1_share, qty_raw) in rows:
        try:
            moment = datetime.fromisoformat(str(closed_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        local_moment = moment.astimezone(vn)
        day = local_moment.date()
        net = ((_finite_float(realized, 0.0) or 0.0)
               - (_finite_float(commission, 0.0) or 0.0))
        raw_direction = str(direction or "").upper()
        direction_label = ("LONG" if raw_direction in ("LONG", "BUY")
                           else "SHORT" if raw_direction in ("SHORT", "SELL")
                           else raw_direction)
        leverage_value = _finite_float(leverage, None)
        tp1_share_value = _finite_float(tp1_share, None)
        entry_val = _finite_float(entry, None)
        if entry_val is None or entry_val <= 0:
            low_v = _finite_float(entry_low, None)
            high_v = _finite_float(entry_high, None)
            if low_v is not None and high_v is not None and low_v > 0 and high_v > 0:
                entry_val = (low_v + high_v) / 2.0
            else:
                entry_val = low_v if (low_v is not None and low_v > 0) else high_v
        sl_val = _finite_float(sl, None)
        tp1_val = _finite_float(tp1, None)
        tp2_val = _finite_float(tp2, None)
        chosen_tp = chosen_tp_price(tp1_val, tp2_val, tp1_share_value)
        rr_val = None
        if (entry_val is not None and entry_val > 0
                and sl_val is not None and sl_val > 0
                and chosen_tp is not None and chosen_tp > 0):
            risk = abs(entry_val - sl_val)
            reward = abs(chosen_tp - entry_val)
            if risk > 0 and reward > 0:
                rr_val = round(reward / risk, 6)

        parsed_qty = _capital_parse_qty(qty_raw) if qty_raw not in (None, "") else 0.0
        if market == "spot":
            volume_val = parsed_qty if parsed_qty > 0 else None
        else:
            volume_val = (
                round(parsed_qty / int(leverage_value), 6)
                if parsed_qty > 0 and leverage_value is not None and int(leverage_value) >= 1
                else None
            )

        event = {
            "day": day.isoformat(),
            "time": local_moment.strftime("%H:%M"),
            "pnl": round(net, 2),
            "direction": direction_label,
            "entry": entry_val,
            "sl": sl_val,
            "tp1": tp1_val,
            "tp2": tp2_val,
            "plan_id": str(plan_id or ""),
            "symbol": str(symbol or ""),
            "agent": str(agent or ""),
            "close_reason": str(close_reason or ""),
            "leverage": (int(leverage_value)
                         if leverage_value is not None and leverage_value > 0 else None),
            "tp1_share": tp1_share_value,
            "rr": rr_val,
            "volume": volume_val,
        }
        daily[day] = daily.get(day, 0.0) + net
        events.append(event)
        trades_by_day.setdefault(day, []).append(event)

    lifetime = sum(daily.values())
    base = None
    if balance is not None:
        candidate = float(balance) - lifetime
        if candidate > 0:
            base = candidate
    today = datetime.now(vn).date()

    def period_averages(selected: list[dict]) -> dict:
        """Period metrics (`avg_leverage`, `long_pct`, `short_pct`, `avg_rr`, `avg_volume`)."""
        leverages = ([] if market == "spot"
                     else [event["leverage"] for event in selected
                           if event["leverage"] is not None])
        rrs = [event["rr"] for event in selected if event.get("rr") is not None]
        volumes = [event["volume"] for event in selected if event.get("volume") is not None]
        long_pct = None
        short_pct = None
        if market != "spot":
            longs = sum(1 for event in selected if event.get("direction") == "LONG")
            shorts = sum(1 for event in selected if event.get("direction") == "SHORT")
            dir_total = longs + shorts
            if dir_total > 0:
                long_pct = round(longs / dir_total * 100, 2)
                short_pct = round(shorts / dir_total * 100, 2)
        return {
            "avg_leverage": (round(sum(leverages) / len(leverages), 2)
                             if leverages else None),
            "long_pct": long_pct,
            "short_pct": short_pct,
            "avg_rr": (round(sum(rrs) / len(rrs), 2) if rrs else None),
            "avg_volume": (round(sum(volumes) / len(volumes), 2) if volumes else None),
        }

    def metrics(selected: list[dict], cumulative_values: list[float],
                funding_total: float = 0.0) -> dict:
        pnl = sum(event["pnl"] for event in selected) + funding_total
        trades = len(selected)
        wins = sum(1 for event in selected if event["pnl"] > 0)
        peak = max_drawdown = 0.0
        for value in cumulative_values:
            peak = max(peak, value)
            max_drawdown = min(max_drawdown, value - peak)
        return {
            "pnl": round(pnl, 2),
            "trades": trades,
            "win_rate": round(wins / trades * 100, 1) if trades else None,
            "drawdown_pct": (round(max_drawdown / base * 100, 2)
                             if base is not None else None),
            "return_pct": (round(pnl / base * 100, 1)
                           if base is not None else None),
            **period_averages(selected),
        }

    def build_days(days: int) -> dict:
        start = today - timedelta(days=days - 1)
        selected = [event for event in events if date.fromisoformat(event["day"]) >= start]
        points = []
        cumulative = []
        running = 0.0
        period_funding = 0.0
        for offset in range(days):
            day = start + timedelta(days=offset)
            day_events = trades_by_day.get(day, [])
            day_pnl = daily.get(day, 0.0)
            period_funding += funding_by_day.get(day, 0.0)
            running += day_pnl
            cumulative.append(running)
            points.append({
                "kind": "day",
                "day": day.isoformat(),
                "label": f"{day.day:02d}/{day.month:02d}",
                "value": round(running, 2),
                "pnl": round(day_pnl, 2),
                "trades": day_events,
            })
        result = metrics(selected, cumulative, period_funding)
        result["series"] = [
            {"day": point["day"], "value": round(daily.get(date.fromisoformat(point["day"]), 0.0), 2)}
            for point in points
        ]
        result["points"] = points
        return result

    def build_today() -> dict:
        selected = [event for event in events if event["day"] == today.isoformat()]
        today_funding = funding_by_day.get(today, 0.0)
        if not selected:
            result = metrics([], [0.0, today_funding] if today_funding else [], today_funding)
            result.update({"series": [], "points": []})
            return result
        points = [{
            "kind": "start", "label": "00:00", "value": 0.0,
            "pnl": 0.0, "trades": [],
        }]
        running = today_funding
        for event in selected:
            running += event["pnl"]
            points.append({
                "kind": "trade",
                "label": event["time"],
                "value": round(running, 2),
                "pnl": event["pnl"],
                "trades": [event],
            })
        result = metrics(selected, [point["value"] for point in points], today_funding)
        result["series"] = [{"day": today.isoformat(), "value": result["pnl"]}]
        result["points"] = points
        return result

    def build_all() -> dict:
        start_year = 2026
        end_year = max(start_year, datetime.now(vn).year)
        points = []
        cumulative = []
        running = 0.0
        all_funding = 0.0
        for year in range(start_year, end_year + 1):
            year_events = [event for event in events
                           if date.fromisoformat(event["day"]).year == year]
            year_funding = sum(amt for f_day, amt in funding_by_day.items()
                               if f_day.year == year)
            all_funding += year_funding
            year_pnl = sum(event["pnl"] for event in year_events) + year_funding
            running += year_pnl
            cumulative.append(running)
            points.append({
                "kind": "year",
                "year": year,
                "label": str(year),
                "value": round(running, 2),
                "pnl": round(year_pnl, 2),
                # Trades ride along so biggest win/loss works for Lifetime too.
                "trades": year_events,
            })
        selected = [event for event in events
                    if start_year <= date.fromisoformat(event["day"]).year <= end_year]
        result = metrics(selected, cumulative, all_funding)
        result["series"] = [{"day": str(year), "value": point["pnl"]}
                            for year, point in zip(range(start_year, end_year + 1), points)]
        result["points"] = points
        return result

    return {"today": build_today(), "7d": build_days(7),
            "30d": build_days(30), "all": build_all()}


def _read_lifetime_pnl(user_id: int, market: str) -> float:
    from credentials.auth import DB_PATH
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(realized_pnl - COALESCE(entry_commission, 0)), 0) "
                "FROM auto_scan_signals WHERE user_id=? AND mode=? "
                # Plans the user took over are excluded from every Mini App total.
                "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'",
                (user_id, market),
            ).fetchone()
            total = _finite_float(row[0], 0.0)
            if market == "futures":
                # Funding is a real realized PnL component and is already part of
                # the session log; include it in the lifetime card too.
                try:
                    funding = conn.execute(
                        "SELECT COALESCE(SUM(income), 0) FROM auto_scan_session_income "
                        "WHERE user_id=? AND income_type='FUNDING_FEE'",
                        (user_id,),
                    ).fetchone()
                    total += _finite_float(funding[0], 0.0)
                except sqlite3.Error:
                    pass
        return total
    except (sqlite3.Error, TypeError, ValueError):
        return 0.0


def _read_pnl_series(user_id: int, market: str, limit: int = 14) -> list[dict]:
    """Return the user's real net Auto Scan P/L grouped by trading day (Asia/Ho_Chi_Minh).

    The Mini App chart must never invent market movement. Days without a closed
    plan are omitted/zeroed honestly and offset-aware ISO timestamps are parsed in
    Python so a `+07:00` timestamp is never shifted twice.
    """
    from credentials.auth import DB_PATH
    limit_value = max(1, min(int(limit), 31))
    vn = _vn_tz()
    by_day: dict[str, float] = {}
    try:
        with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
            sig_rows = conn.execute(
                """
                SELECT COALESCE(closed_at, updated_at, sent_at),
                       realized_pnl - COALESCE(entry_commission, 0)
                FROM auto_scan_signals
                WHERE user_id=? AND mode=?
                  AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'
                  AND (realized_pnl != 0 OR realized_commission != 0 OR closed_at IS NOT NULL)
                """,
                (user_id, market),
            ).fetchall()
            for raw_ts, total in sig_rows:
                if not raw_ts:
                    continue
                try:
                    moment = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    continue
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                day_key = moment.astimezone(vn).date().isoformat()
                by_day[day_key] = by_day.get(day_key, 0.0) + (_finite_float(total, 0.0) or 0.0)
            if market == "futures":
                try:
                    inc_rows = conn.execute(
                        """
                        SELECT income_time, income
                        FROM auto_scan_session_income
                        WHERE user_id=? AND income_type='FUNDING_FEE' AND income_time IS NOT NULL
                        """,
                        (user_id,),
                    ).fetchall()
                except sqlite3.Error:
                    inc_rows = []
                for income_time, income in inc_rows:
                    ts_ms = _finite_float(income_time, None)
                    amt = _finite_float(income, None)
                    if ts_ms is None or amt is None:
                        continue
                    day_key = datetime.fromtimestamp(
                        ts_ms / 1000.0, tz=timezone.utc
                    ).astimezone(vn).date().isoformat()
                    by_day[day_key] = by_day.get(day_key, 0.0) + amt
        ordered_days = sorted(by_day.keys())[-limit_value:]
        return [{"day": day, "value": round(_finite_float(by_day[day], 0.0), 8)}
                for day in ordered_days]
    except (sqlite3.Error, TypeError, ValueError):
        return []


def _finite_float(value, default=None):
    """float() that never leaks NaN/inf into JSON or comparisons."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _read_agent_plans(user_id: int, market: str, cfg: dict | None = None,
                      *, sleep_state: bool = True,
                      quota_paused: bool = False,
                      include_pnl: bool = True,
                      pnl_only: str | None = None) -> list[dict]:
    from credentials.auth import DB_PATH
    from core.analyze import (
        get_agent_quota_paused_map,
        get_agent_scan_times,
        get_miniapp_agent_configs,
    )
    from api.server import (
        AGENT_DEFAULTS,
        AGENT_ORDER_TERMINAL_STATES,
        AGENT_STATES,
        _agent_config_complete,
        _is_recent,
        _price_text,
        _read_futures_unrealized,
    )

    cfg = cfg or {}
    try:
        agent_configs = get_miniapp_agent_configs(user_id, market)
    except sqlite3.Error:
        agent_configs = {}
    agents = []
    for name, default in AGENT_DEFAULTS.get(market, ()):
        acfg = agent_configs.get(name) or {}
        agents.append((name, str(acfg.get("symbol") or default).upper(), acfg))
    # Actual wall-clock time the model returned its last result for this
    # symbol/market. evaluation_cases is written right after the Planner call,
    # so this is the real result time, not the scheduled slot time.
    last_scan_by_symbol: dict[str, str] = {}
    try:
        with sqlite3.connect(DB_PATH) as conn:
            for symbol, created_at in conn.execute(
                "SELECT UPPER(symbol), MAX(created_at) FROM evaluation_cases "
                "WHERE user_id=? AND mode=? AND source='autoscan' "
                "GROUP BY UPPER(symbol)",
                (user_id, market),
            ):
                if symbol and created_at:
                    last_scan_by_symbol[str(symbol)] = str(created_at)
    except sqlite3.Error:
        pass
    last_scan_by_agent = get_agent_scan_times(user_id, market)
    selected = {s.strip().upper() for s in str(cfg.get("symbol") or "").split(",") if s.strip()}
    intent_present = "user_enabled" in cfg
    enabled = bool(cfg.get("user_enabled", cfg.get("enabled")))
    # If the row has an explicit user intent, a pause flag cannot make an OFF agent
    # look active (defence against an accidental runtime enable).
    quota_effective = quota_paused and (enabled if intent_present else True)
    active = enabled or quota_effective
    states = {
        symbol: {
            "state": "Đang quét" if active and symbol in selected else "Nghỉ ngơi",
            "slot": "0/1", "entry": "-", "sl": "-", "tp1": "-", "tp2": "-",
            "entry_status": "-", "sl_status": "-", "tp1_status": "-",
            "tp2_status": "-", "pnl": "-", "has_tp2": False,
            "price_symbol": symbol, "plan_symbol": "",
            "direction": "", "plan_id": "", "order_status": "", "has_plan": False,
            "tp1_share": None,
        }
        for _, symbol, _ in agents
    }
    agent_symbols = {name: symbol for name, symbol, _ in agents}
    try:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT symbol, intent_status, order_status, entry_low, entry_high, "
                "sl, tp1, tp2, direction, plan_id, entry_price, entry_filled, "
                "tp1_filled, tp2_filled, sl_filled, realized_pnl, entry_commission, "
                "exchange_symbol, executed_qty, close_reason, agent, completed, "
                "updated_at, tp1_share FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? ORDER BY id DESC",
                (user_id, market),
            ).fetchall()
        seen = set()
        for (symbol, intent, order_status, low, high, sl, tp1, tp2, direction, plan_id,
             entry_price, entry_filled, tp1_filled, tp2_filled, sl_filled,
             realized_pnl, entry_commission, exchange_symbol, executed_qty,
             close_reason, row_agent, completed, updated_at, plan_tp1_share) in rows:
            symbol = str(symbol).upper()
            row_agent = str(row_agent or "")
            target_symbol = agent_symbols.get(row_agent, symbol)
            # PNL costs a live Binance call, so a 3s poll only pays it for the
            # agent the user is actually looking at (pnl_only); every other row
            # still gets its legs, state and scan time from the database.
            owner = row_agent or next(
                (name for name, agent_symbol in agent_symbols.items()
                 if agent_symbol == target_symbol), "")
            want_pnl = include_pnl and (pnl_only is None or owner == pnl_only)
            # Skip terminal rows BEFORE marking the symbol seen: a newer closed
            # row must never hide an older plan that is still live.
            intent_key = str(intent or "").lower()
            order_key = str(order_status or "").lower()
            terminal = (intent_key in AGENT_STATES
                        or order_key in AGENT_ORDER_TERMINAL_STATES)
            # Invisible "Completing" step: a just-closed order whose Status column
            # is still 0 keeps its last state (Short/Long/Pending order) instead of
            # snapping back to Scanning before teardown is confirmed. A 2-minute
            # cap guarantees an agent can never get stuck there.
            closing_pending = ((intent_key == "closed" or order_key == "closed")
                               and not int(completed or 0)
                               and _is_recent(updated_at, 120))
            if terminal and not closing_pending:
                continue
            if target_symbol in seen or target_symbol not in states:
                continue
            seen.add(target_symbol)
            direction_label = str(direction or "").upper()
            filled = (bool(entry_filled)
                      or str(order_status or "").upper() == "FILLED"
                      or (_finite_float(executed_qty, 0.0) or 0.0) > 0)
            if entry_price is not None:
                entry_text = _price_text(entry_price)
            elif direction_label == "LONG" and high is not None:
                entry_text = _price_text(high)
            elif direction_label == "SHORT" and low is not None:
                entry_text = _price_text(low)
            elif low is not None and high is not None:
                low_value, high_value = _finite_float(low), _finite_float(high)
                entry_text = _price_text(
                    (low_value + high_value) / 2
                    if low_value is not None and high_value is not None else low)
            else:
                entry_text = _price_text(low if low is not None else high)
            from core.tp_labels import tp_legs_not_applicable

            has_tp2 = tp2 is not None and (_finite_float(tp2, 0.0) or 0.0) > 0
            share_float = _finite_float(plan_tp1_share, None)
            tp1_na, tp2_na = tp_legs_not_applicable(has_tp2, share_float)
            tp1_done = bool(tp1_filled)
            tp2_done = bool(tp2_filled)
            sl_done = bool(sl_filled)
            close = str(close_reason or "").upper()
            details = {
                "entry": entry_text, "sl": _price_text(sl),
                "tp1": _price_text(tp1), "tp2": _price_text(tp2),
                "entry_status": "Đã khớp" if filled else "Chưa khớp",
                "sl_status": ("Đã khớp" if sl_done
                              else ("Đã hủy" if (tp2_done or close in {"TP1", "TP2"})
                                    else "Chưa khớp")),
                "tp1_status": ("Không áp dụng" if tp1_na else
                               ("Đã khớp" if tp1_done
                                else ("Đã hủy" if (sl_done or tp2_done or close in {"SL", "TP2"})
                                      else "Chưa khớp"))),
                "tp2_status": (("-" if not has_tp2 else
                                ("Không áp dụng" if tp2_na else
                                 ("Đã khớp" if tp2_done
                                  else ("Đã hủy" if (sl_done or close in {"SL", "TP1"})
                                        else "Chưa khớp"))))),
                "has_tp2": has_tp2,
                "tp1_na": tp1_na,
                "tp2_na": tp2_na,
                # The OPEN PLAN's own exit ratio (1.0 = whole position at TP1, 0.0 = at TP2).
                # The card's "Không áp dụng" labels must follow the plan, never the agent config:
                # the model chooses the leg per plan now that the user slider is gone.
                "tp1_share": share_float,
                "price_symbol": str(exchange_symbol or symbol).upper(),
                "plan_symbol": symbol,
                "pnl": "-",
                "direction": direction_label, "plan_id": str(plan_id or ""),
                "order_status": str(order_status or ""), "has_plan": True,
            }
            if want_pnl and market == "futures" and filled:
                # Live PNL is an ENRICHMENT: state, legs and scan time of this row
                # already come from the database. Wrap ONLY this block so a dead
                # exchange call (or an odd value that breaks the formatting below)
                # can never abort the row loop — one broken plan used to take every
                # other card down with it, leaving open positions painted "Scanning".
                try:
                    # realized_pnl already has the close fee deducted; only the entry fee still needs subtracting.
                    realized = ((_finite_float(realized_pnl, 0.0) or 0.0)
                                - (_finite_float(entry_commission, 0.0) or 0.0))
                    unreal = _read_futures_unrealized(
                        user_id, str(exchange_symbol or symbol), direction_label)
                    if unreal is not None:
                        details["pnl"] = f"{realized + unreal:+.2f} USDT"
                    elif realized:
                        details["pnl"] = f"{realized:+.2f} USDT"
                except Exception as exc:  # noqa: BLE001 - PNL must never hide the state
                    print(f"[PNL] enrichment failed plan={plan_id or symbol} "
                          f"err={type(exc).__name__}: {str(exc)[:120]}", flush=True)
            elif want_pnl and market == "spot" and filled:
                # Spot realized P/L already has entry+exit fees folded into cost.
                realized = _finite_float(realized_pnl, 0.0) or 0.0
                if realized:
                    details["pnl"] = f"{realized:+.2f} USDT"
            if target_symbol not in selected:
                # An unselected agent shows Resting, but an already open plan
                # remains 1/1 so protection/reconciliation keeps monitoring it.
                states[target_symbol] = {**states[target_symbol], **details,
                                         "state": "Nghỉ ngơi", "slot": "1/1"}
            else:
                # Filled -> the position side; waiting for entry -> Pending order.
                # Spot rows store BUY while futures store LONG/SHORT. The state
                # label is title case, the raw direction stays uppercase.
                side = {"SHORT": "Short", "LONG": "Long", "BUY": "Long"}.get(
                    direction_label, direction_label.title())
                states[target_symbol] = {
                    **states[target_symbol], **details,
                    "state": side if filled else "Lệnh chờ",
                    "slot": "1/1",
                }
    except sqlite3.Error as exc:
        # The payload still renders with default states, but swallowing this
        # silently hid real bugs — always say what failed.
        print(f"[MINIAPP] agent plan read failed user={user_id} "
              f"market={market}: {exc}", flush=True)
    rows = []
    for name, symbol, acfg in agents:
        if acfg:
            # Each agent's row is authoritative — never inherit another agent's
            # sizing after one card is saved.
            leverage = int(acfg.get("leverage") or 0)
            qty = str(acfg.get("qty") or "")
            share = acfg.get("tp1_share")
        else:
            leverage, qty, share = 0, "", None
        state = states[symbol]
        # A LIVE plan's ratio wins over the stored agent config: `recovery.py`, the Telegram
        # builders and the card's "Không áp dụng" labels must all describe the plan that is
        # actually running (the model picks 100 %-TP1 or 100 %-TP2 per plan).
        if state.get("has_plan") and state.get("tp1_share") is not None:
            share = state.get("tp1_share")
        rows.append({
            "name": name, "symbol": symbol, **state,
            "configured": _agent_config_complete(acfg, market),
            "has_config": bool(acfg),
            # Spot has no leverage: report 0 so the card can never paint a leverage
            # badge for a Spot agent whose stored config still carries a Futures x20.
            "leverage": 0 if str(market).lower() != "futures" else leverage,
            "qty": qty, "tp1_share": share,
            # Spot-only "Chế độ" (short|long). Always emitted so the drawer reopens on the
            # SAVED value; Futures ignores it and a missing/NULL value reads as long.
            "mode": str((acfg or {}).get("mode") or "long"),
            # Always emitted (null when unknown) so /api/market keeps the same key set
            # as /api/agent-status. The value is the LAST KNOWN price of the coin — filled
            # by every price read of the focused agent (this call never reads one) — and
            # None for a row with no plan or a coin nobody ever priced.
            "mark_price": (
                _last_known_price(user_id, market, state.get("plan_symbol") or symbol)
                if state.get("has_plan") else None),
            "last_scan_at": last_scan_by_agent.get(str(name)) or last_scan_by_symbol.get(
                str((states[symbol] if symbol in states else {}).get("plan_symbol") or symbol)),
        })
    agent_quota = get_agent_quota_paused_map(user_id, market)
    for row in rows:
        if row.get("state") == "Đang quét" and agent_quota.get(str(row.get("name") or "")):
            row["state"] = "Nghỉ ngơi"
    return rows


def _parse_float_text(raw) -> float | None:
    text = str(raw if raw is not None else "").strip().replace("%", "")
    if not text:
        return None
    if "," in text and "." in text:
        text = (text.replace(".", "").replace(",", ".")
                if text.rfind(",") > text.rfind(".") else text.replace(",", ""))
    elif "," in text:
        text = text.replace(",", ".")
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _resolve_username(user_id: int, current: str) -> str:
    """Stored username, or lazily fetched from Telegram and persisted if missing."""
    from api.server import (
        _tg_get_chat,
        add_whitelist_user,
        is_user_whitelisted,
    )
    if current:
        return current
    chat = _tg_get_chat(user_id)
    if not chat:
        return current
    username = str(chat.get("username") or chat.get("first_name") or user_id)
    if is_user_whitelisted(user_id):
        # Persist only for existing rows; a removed user just gets displayed.
        add_whitelist_user(user_id, username)
    return username
