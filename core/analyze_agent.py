"""Agent enable/disable gates and Mini App market selection.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import math
import sqlite3
from trading.autoscan import (
    _active_auto_scan_session_id,
    _auto_scan_order_cfg,
    _autoscan_balance_alert_reset,
    _insert_agent_state_audit,
    get_auto_scan_market_settings,
)
from core.analyze_config import (
    AUTOSCAN_AGENT_QUOTA_PER_DAY,
    AUTOSCAN_MAX_SYMBOLS_PER_SESSION,
    DB_PATH,
    _ENABLE_CHECKS,
    _parse_auto_scan_symbols_text,
)
from core.analyze_utils import (
    iso,
    utc_now,
)
from core.analyze_store import init_auto_scan_db
from core.analyze_capital import (
    _capital_leverage,
    _session_capital_symbols,
    capital_needs,
)




def _agent_enable_capital_block(user_id: int, market: str, symbol_csv: str) -> str | None:
    """Block enabling an agent when the WALLET IS SHORT for the TOTAL of the agents that would run.

    Capital per agent ("Edit" popup): Futures = C × max(1, L×FUTURES_BALANCE_RISK_PCT)
    (100@20x →160, 100@50x →400); Spot = C. Enabling at once or one after another both share1
    formula: the available wallet must cover the TOTAL requirement of the selected agent set
    (Case: A already on needs180, wallet150 → enabling B which needs400 is BLOCKED).

    An agent that already HAS orders is not dropped entirely, nor counted0: only the part the exchange has NOT
    yet held must sit in the wallet (160 required − 100 held = 60). The "exchange is
    holding" figure comes from ``capital_needs`` (real equity = isolatedWallet + unrealised
    P/L, pending order → required/1.6).
    """
    if not _ENABLE_CHECKS:
        return None
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    symbols = [s.strip().upper() for s in str(symbol_csv or "").split(",") if s.strip()]
    if not symbols:
        return None
    # D8/M18: drop symbols of agents over the admin quota before adding (an agent past
    # ``agent_count`` may never run, so its coin must not spend money). Order is kept.
    symbols = _session_capital_symbols(user_id, market, symbols)
    if not symbols:
        return None
    try:
        keys = get_api_keys(user_id)
    except KeyError_ as exc:
        keys = None
        key_error = str(exc)
    else:
        key_error = None
    total, parts, invalid = capital_needs(user_id, market, symbols, keys=keys,
                                         # The agents being enabled ARE the question, so their
                                         # symbols are counted even while they are still off;
                                         # symbols of OTHER agents that are off are dropped
                                         # inside capital_needs (`_disabled_agent_symbols`).
                                         always_count=symbols)
    for one in invalid:
        print(f"[CAPITAL] skip {one}: qty config unreadable -> not counted", flush=True)
    # I14/K16: an ENABLED symbol whose quantity is unreadable (<=0, nan/inf,
    # garbage) used to be dropped from the total → total<=0 → let through, the agent runs with no
    # order and nobody knows. Enabling/editing must BLOCK and say exactly what is wrong.
    if invalid:
        return f"Cấu hình {invalid[0]} không hợp lệ — kiểm tra lại Khối lượng."
    if total <= 0:
        return None
    if keys is None:
        return key_error or "Chưa kết nối API key — vào Settings để thêm key trước khi bật agent."
    if not keys:
        return "Chưa kết nối API key — vào Settings để thêm key trước khi bật agent."
    try:
        base = executor.FUTURES_API_BASE if market == "futures" else executor.SPOT_API_BASE
        first_cfg = _auto_scan_order_cfg(user_id, market, symbols[0]) or {}
        executor.verify_order_balance(
            base, keys, symbols[0], market, total,
            # G11/G12: Futures missing leverage → 20 (no longer falls back to1).
            leverage=_capital_leverage(first_cfg.get("leverage"), market, symbols[0]),
        )
    except executor.ExecutorError as exc:
        return (f"Số dư không đủ: tổng vốn cần {total:.2f} USDT "
                f"({', '.join(parts)}) — {exc}")
    except Exception as exc:
        return f"Không kiểm tra được số dư để bật agent: {exc}"
    return None




def _agent_enable_block_reason(user_id: int, market: str, symbol: str) -> str | None:
    """Reason the agent may NOT be enabled: missing key / no trading permission / Futures ISOLATED."""
    if not _ENABLE_CHECKS:
        return None
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    try:
        keys = get_api_keys(user_id)
    except KeyError_ as exc:
        return str(exc)
    except Exception:
        return "Không đọc được API key lúc này, thử lại sau."
    if not keys:
        return "Chưa kết nối API key — vào Settings để thêm key trước khi bật agent."
    try:
        checked = executor.validate_api_credentials(keys, (market,))
    except Exception:
        return f"Không kiểm tra được quyền giao dịch {market.upper()}, thử lại sau."
    if not checked.get(str(market).lower(), {}).get("ok"):
        return f"API key chưa bật quyền giao dịch {market.upper()} trên Binance."
    if market == "futures" and symbol:
        # NEW strategy: Futures enables the agent when the coin is on ISOLATED (so that a filled
        # entry can be topped up with more margin to push the liquidation price further away — see
        # _futures_topup_isolated_margin). CROSS is blocked. Spot does not check margin.
        for one in [s.strip() for s in str(symbol).split(",") if s.strip()]:
            try:
                margin_type = executor.get_futures_margin_type(keys, one)
            except Exception:
                return "Không kiểm tra được chế độ margin Futures, thử lại sau."
            if margin_type != "isolated":
                return (f"Coin {one} cần đang ở chế độ ISOLATED — vào Binance "
                        f"Futures, chuyển Margin mode của {one} sang ISOLATED "
                        "trước khi bật agent.")
    return None




def set_auto_scan_market_enabled(
    user_id: int, chat_id: int, market: str, enabled: bool, symbol: str,
    qty: str = "", leverage: int | None = None, tp1_share: float | None = None,
    source: str = "user",
) -> dict:
    """Enable/disable the scan session per (user, market) + save the session's order-placing config.

    Enabling runs the key/permission/ISOLATED check (`_agent_enable_block_reason`) and the
    cross-agent wallet capital check (`_agent_enable_capital_block`).
    Disabling a session KEEPS the old symbol/qty/leverage — only `enabled` changes.
    """
    init_auto_scan_db()
    if enabled and market == "futures" and leverage is not None and not (1 <= int(leverage) <= 50):
        return {
            "enabled": False,
            "leverage_invalid": True,
            "error": "Futures Auto Scan chỉ cho phép đòn bẩy từ x1 đến x50.",
        }
    leverage = int(leverage or 0)
    symbol = ",".join(_parse_auto_scan_symbols_text(symbol, market)) if symbol else ""
    if enabled:
        block = _agent_enable_block_reason(user_id, market, symbol)
        if block:
            return {"enabled": False, "enable_blocked": True, "error": block}
        cap_block = _agent_enable_capital_block(user_id, market, symbol)
        if cap_block:
            return {"enabled": False, "enable_blocked": True, "error": cap_block}
    if tp1_share is None:
        default_share = 0.8
        with sqlite3.connect(DB_PATH) as conn:
            old = conn.execute(
                "SELECT tp1_share FROM auto_scan_market_settings WHERE user_id=? AND market=?",
                (user_id, market),
            ).fetchone()
        tp1_share = float(old[0]) if old and old[0] is not None else default_share
    try:
        tp1_share = float(tp1_share)
    except (TypeError, ValueError):
        tp1_share = 0.8
    if not math.isfinite(tp1_share) or not (0.0 <= tp1_share <= 1.0):
        raise ValueError("tp1_share phải nằm trong khoảng [0, 1]")
    quota_blocked = False
    if enabled:
        if source != "user":
            with sqlite3.connect(DB_PATH) as guard_conn:
                existing = guard_conn.execute(
                    "SELECT user_enabled FROM auto_scan_market_settings "
                    "WHERE user_id=? AND market=?",
                    (user_id, market),
                ).fetchone()
            if existing is not None and not existing[0]:
                return {
                    "enabled": False,
                    "user_action_required": True,
                    "error": "Chỉ thao tác bật agent từ Mini App mới được phép.",
                }
    effective = bool(enabled and not quota_blocked)
    manual_disable = not enabled
    now = iso(utc_now())
    with sqlite3.connect(DB_PATH) as conn:
        previous = conn.execute(
            "SELECT enabled, symbol, user_enabled, night_resume "
            "FROM auto_scan_market_settings WHERE user_id=? AND market=?",
            (user_id, market)).fetchone()
        was_enabled = bool(previous and previous[0])
        if enabled and was_enabled and previous and previous[2]:
            old_symbols = set(_parse_auto_scan_symbols_text(previous[1] or "", market))
            new_symbols = set(_parse_auto_scan_symbols_text(symbol, market))
            if old_symbols == new_symbols:
                return {
                    "enabled": True,
                    "already_enabled": True,
                    "quota_blocked": False,
                    "glm_calls_today": 0,
                    "glm_calls_remaining": AUTOSCAN_AGENT_QUOTA_PER_DAY,
                }
        # The per-user quota row must exist for the window/quota logic to work.
        conn.execute(
            """
            INSERT OR IGNORE INTO auto_scan_settings (user_id, chat_id, enabled, updated_at)
            VALUES (?, ?, 0, ?)
            """,
            (user_id, chat_id, now),
        )
        if manual_disable:
            conn.execute(
                "UPDATE auto_scan_settings SET quota_resume=0, night_resume=0 WHERE user_id=?",
                (user_id,),
            )
            conn.execute(
                "UPDATE auto_scan_sessions SET status='closed', ended_at=? "
                "WHERE user_id=? AND market=? AND status='active'",
                (now, user_id, market),
            )
        if effective:
            conn.execute(
                """
                INSERT INTO auto_scan_market_settings
                    (user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, qty, leverage, tp1_share, updated_at)
                VALUES (?, ?, ?, 1, 1, ?, 0, ?, ?, ?, ?)
                ON CONFLICT(user_id, market) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    enabled=1,
                    user_enabled=1,
                    symbol=excluded.symbol,
                    night_resume=0,
                    qty=excluded.qty,
                    leverage=excluded.leverage,
                    tp1_share=excluded.tp1_share,
                    selection_epoch=selection_epoch+1,
                    updated_at=excluded.updated_at
                """,
                (user_id, market, chat_id, symbol,
                str(qty or ""), int(leverage or 0), tp1_share, now),
            )
            if not was_enabled or _active_auto_scan_session_id(conn, user_id, market) is None:
                conn.execute(
                    "INSERT INTO auto_scan_sessions(user_id, market, chat_id, started_at, status) "
                    "VALUES (?, ?, ?, ?, 'active')",
                    (user_id, market, chat_id, now),
                )
        elif manual_disable:
            # Disabling a session: keep the old symbol/qty/leverage, only lower the user intent to 0.
            conn.execute(
                """
                INSERT INTO auto_scan_market_settings
                    (user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, qty, leverage, tp1_share, updated_at)
                VALUES (?, ?, ?, 0, 0, ?, 0, '', 0, ?, ?)
                ON CONFLICT(user_id, market) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    enabled=0,
                    user_enabled=0,
                    night_resume=0,
                    selection_epoch=selection_epoch+1,
                    last_disable_source=?,
                    last_disable_reason='manual_disable',
                    last_disable_at=?,
                    updated_at=excluded.updated_at
                """,
                (user_id, market, chat_id, symbol, tp1_share, now, source, now),
            )
        else:
            # Enable blocked by quota: save the user intent + symbol, but the runtime stays idle.
            conn.execute(
                """
                INSERT INTO auto_scan_market_settings
                    (user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, qty, leverage, tp1_share, updated_at)
                VALUES (?, ?, ?, 0, 1, ?, 0, ?, ?, ?, ?)
                ON CONFLICT(user_id, market) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    enabled=0,
                    user_enabled=1,
                    symbol=excluded.symbol,
                    night_resume=0,
                    qty=excluded.qty,
                    leverage=excluded.leverage,
                    tp1_share=excluded.tp1_share,
                    selection_epoch=selection_epoch+1,
                    updated_at=excluded.updated_at
                """,
                (user_id, market, chat_id, symbol,
                str(qty or ""), int(leverage or 0), tp1_share, now),
            )
        before_state = (
            {"enabled": bool(previous[0]), "symbol": previous[1] or "",
             "user_enabled": bool(previous[2]), "night_resume": bool(previous[3])}
            if previous else {}
        )
        after_state = {
            "enabled": bool(effective), "symbol": symbol,
            "user_enabled": bool(enabled), "night_resume": False,
        }
        if before_state != after_state:
            _insert_agent_state_audit(
                conn, user_id, market,
                "enable" if enabled else "disable",
                source,
                "manually_enabled" if enabled else "manual_disable",
                before_state, after_state,
            )
        conn.commit()
    # A new explicit enable starts a fresh balance-alert transition. Without
    # this reset, /off + /on after a previous -2019 could stay silent forever.
    for active_symbol in _parse_auto_scan_symbols_text(symbol, market):
        _autoscan_balance_alert_reset(user_id, market, active_symbol)
    return {
        "enabled": effective,
        "quota_blocked": quota_blocked,
        "glm_calls_today": 0,
        "glm_calls_remaining": AUTOSCAN_AGENT_QUOTA_PER_DAY,
    }




def set_auto_scan_session_symbols(user_id: int, chat_id: int, market: str,
                                   symbols: list[str], *, enable_intent: bool = False) -> None:
    """Change the coin list of an ENABLED session without losing qty/leverage.

    Used when the user unticks an agent (e.g. ETH) in the Mini App while the session is scanning
    eth,btc,xrp: ETH is removed from the list, the session stays on with btc,xrp and still uses the exact
    old qty/leverage. Previously every call to this function overwrote qty="" and leverage=0
    → the user had to re-enter everything.
    """
    init_auto_scan_db()
    clean = []
    seen = set()
    for s in symbols or []:
        for sym in _parse_auto_scan_symbols_text(s, market):
            if sym and sym not in seen:
                clean.append(sym)
                seen.add(sym)
    joined = ",".join(clean[:AUTOSCAN_MAX_SYMBOLS_PER_SESSION])
    now_str = iso(utc_now())
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO auto_scan_market_settings
                (user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, qty, leverage, tp1_share, updated_at)
            VALUES (?, ?, ?, 0, ?, ?, 0, '', 0, 0.8, ?)
            ON CONFLICT(user_id, market) DO UPDATE SET
                symbol=excluded.symbol,
                chat_id=COALESCE(excluded.chat_id, auto_scan_market_settings.chat_id),
                user_enabled=CASE WHEN ? THEN 1 ELSE auto_scan_market_settings.user_enabled END,
                selection_epoch=auto_scan_market_settings.selection_epoch+1,
                updated_at=excluded.updated_at
            """,
            (user_id, market, chat_id, 1 if enable_intent else 0, joined, now_str,
             1 if enable_intent else 0),
        )
        conn.commit()




def save_auto_scan_market_config(
    user_id: int, market: str, symbols: list[str], qty: str,
    leverage: int, tp1_share: float, chat_id: int | None = None,
    update_sizing: bool = True,
) -> dict:
    """Persist symbol list WITHOUT enabling/disabling the session.

    ``update_sizing=False`` is used by the per-agent editor: each agent's
    leverage/qty/tp1_share belongs to its own row, so saving one agent must
    never overwrite the session fallback used by another agent.
    """
    init_auto_scan_db()
    if market == "futures" and not (1 <= int(leverage or 0) <= 50):
        raise ValueError("Futures chỉ cho phép đòn bẩy từ x1 đến x50")
    share = float(tp1_share)
    if not math.isfinite(share) or not (0.0 <= share <= 1.0):
        raise ValueError("tp1_share phải nằm trong khoảng [0, 1]")
    clean = _parse_auto_scan_symbols_text(",".join(symbols or []), market)
    joined = ",".join(clean)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO auto_scan_settings (user_id, chat_id, enabled, updated_at) "
            "VALUES (?, ?, 0, ?)",
            (user_id, chat_id or user_id, iso(utc_now())),
        )
        sizing_update = (
            "qty=excluded.qty, leverage=excluded.leverage, "
            "tp1_share=excluded.tp1_share,"
            if update_sizing else ""
        )
        conn.execute(
            f"""
            INSERT INTO auto_scan_market_settings
                (user_id, market, chat_id, enabled, user_enabled, symbol, night_resume,
                 qty, leverage, tp1_share, updated_at)
            VALUES (?, ?, ?, 0, 0, ?, 0, ?, ?, ?, ?)
            ON CONFLICT(user_id, market) DO UPDATE SET
                chat_id=excluded.chat_id,
                symbol=excluded.symbol,
                {sizing_update}
                selection_epoch=selection_epoch+1,
                updated_at=excluded.updated_at
            """,
            (
                user_id, market, chat_id or user_id, joined,
                str(qty or "") if update_sizing else "",
                int(leverage or 0) if update_sizing else 0,
                share if update_sizing else 0.8,
                iso(utc_now()),
            ),
        )
        conn.commit()
    return get_auto_scan_market_settings(user_id, market) or {}
