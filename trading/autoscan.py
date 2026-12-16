"""Auto Scan scheduler helpers extracted from analyze.py (move-only refactor).

Slot / quota-day / daily-window bookkeeping for the Auto Scan cycle, the per-agent
quota + scan-time ledger, Mini App agent settings and the balance-alert de-dup state.

Bodies are copied verbatim from analyze.py; the only additions are the lazy
``from analyze import ...`` lines inside functions that still read module-level
constants/helpers that stayed behind (analyze.py itself imports this module, so a
top-level import back into analyze would be circular).  Those lazy lookups are also
what keeps ``patch("core.analyze.X")`` / ``monkeypatch.setattr(analyze, "X", ...)`` in the
tests effective for the calls made from this module.
"""

import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone

# Leaf module (imports nothing) → no cycle with core.analyze, which imports this file.
from core.telegram_icons import CAPITAL, COIN, WARNING


def _auto_scan_quota_day_key(now: datetime | None = None) -> str:
    """The Auto Scan quota day runs from 07:00 VN to 06:59 VN the next day."""
    from core.analyze import AUTOSCAN_WAKE_HOUR_VN, VN_TZ, utc_now
    local_now = (now or utc_now()).astimezone(VN_TZ)
    wake_hour = max(0, min(23, int(AUTOSCAN_WAKE_HOUR_VN)))
    quota_date = local_now.date() if local_now.hour >= wake_hour else (local_now - timedelta(days=1)).date()
    return quota_date.isoformat()


def _active_auto_scan_session_id(conn: sqlite3.Connection, user_id: int, market: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM auto_scan_sessions WHERE user_id=? AND market=? AND status='active' "
        "ORDER BY id DESC LIMIT 1", (user_id, market)).fetchone()
    return int(row[0]) if row else None


def list_auto_scan_sessions(user_id: int, market: str, limit: int = 10) -> list[dict]:
    """Return recent Auto Scan sessions with exchange-realized P/L aggregates."""
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    limit = max(1, min(int(limit or 7), 50))
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT s.id, s.started_at, s.ended_at, s.status,
                   COALESCE(SUM(CASE WHEN (a.realized_pnl - COALESCE(a.entry_commission, 0)) > 0
                                     THEN (a.realized_pnl - COALESCE(a.entry_commission, 0)) ELSE 0 END), 0) AS profit,
                   COALESCE(SUM(CASE WHEN (a.realized_pnl - COALESCE(a.entry_commission, 0)) < 0
                                     THEN (a.realized_pnl - COALESCE(a.entry_commission, 0)) ELSE 0 END), 0) AS loss,
                   COALESCE(SUM(a.realized_pnl - COALESCE(a.entry_commission, 0)), 0) AS total,
                   COALESCE(SUM(COALESCE(a.entry_commission, 0) + COALESCE(a.realized_commission, 0)), 0) AS fees,
                   COUNT(a.id) AS plans
            FROM auto_scan_sessions s
            LEFT JOIN auto_scan_signals a ON a.session_id=s.id
            WHERE s.user_id=? AND s.market=?
            GROUP BY s.id
            ORDER BY s.id DESC LIMIT ?
            """, (user_id, market, limit)).fetchall()
    result = [dict(row) for row in rows]
    if not result:
        return result
    session_ids = [int(row["id"]) for row in result]
    placeholders = ",".join("?" for _ in session_ids)
    with sqlite3.connect(DB_PATH) as conn:
        funding_rows = conn.execute(
            f"SELECT session_id, "
            f"COALESCE(SUM(CASE WHEN income > 0 THEN income ELSE 0 END), 0), "
            f"COALESCE(SUM(CASE WHEN income < 0 THEN income ELSE 0 END), 0) "
            f"FROM auto_scan_session_income "
            f"WHERE session_id IN ({placeholders}) GROUP BY session_id",
            session_ids,
        ).fetchall()
    funding_by_session = {
        int(session_id): (float(positive or 0), float(negative or 0))
        for session_id, positive, negative in funding_rows
    }
    for row in result:
        funding_profit, funding_loss = funding_by_session.get(int(row["id"]), (0.0, 0.0))
        # Funding is folded into the same buckets as trading P/L; it is not
        # displayed as a separate line. Positive funding is profit, negative
        # funding is loss, matching Binance's signed income value.
        row["profit"] = float(row["profit"] or 0) + funding_profit
        row["loss"] = float(row["loss"] or 0) + funding_loss
        row["total"] = float(row["total"] or 0) + funding_profit + funding_loss
    return result


def get_auto_scan_quota_paused(user_id: int) -> bool:
    """True when legacy user-wide quota pause is active."""
    from core.analyze import DB_PATH, init_auto_scan_db
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT quota_resume FROM auto_scan_settings WHERE user_id=?",
                (user_id,),
            ).fetchone()
        return bool(row and row[0])
    except sqlite3.Error:
        return False


def _insert_agent_state_audit(
    conn: sqlite3.Connection,
    user_id: int,
    market: str,
    event: str,
    source: str,
    reason: str,
    before: dict | None,
    after: dict | None,
) -> None:
    from core.analyze import iso, utc_now
    conn.execute(
        "INSERT INTO agent_state_audit "
        "(user_id, market, event, source, reason, before_json, after_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            int(user_id), str(market), str(event), str(source), str(reason),
            json.dumps(before or {}, ensure_ascii=False, sort_keys=True),
            json.dumps(after or {}, ensure_ascii=False, sort_keys=True),
            iso(utc_now()),
        ),
    )


def _agent_quota_key(agent: str | None) -> str:
    return str(agent or "__session__")


def get_agent_quota_state(
    user_id: int, market: str, agent: str | None, now: datetime | None = None,
) -> dict:
    from core.analyze import AUTOSCAN_AGENT_QUOTA_PER_DAY, DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    current = now or utc_now()
    day_key = _auto_scan_quota_day_key(current)
    agent_key = _agent_quota_key(agent)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT calls, day, quota_resume FROM auto_scan_agent_quota "
            "WHERE user_id=? AND market=? AND agent=?",
            (user_id, market, agent_key),
        ).fetchone()
        calls = int(row[0] or 0) if row else 0
        stored_day = str(row[1] or "") if row else ""
        quota_resume = bool(row[2]) if row else False
        if stored_day != day_key:
            calls = 0
            quota_resume = False
        exhausted = calls >= AUTOSCAN_AGENT_QUOTA_PER_DAY
        if exhausted:
            quota_resume = True
        conn.execute(
            """
            INSERT INTO auto_scan_agent_quota
                (user_id, market, agent, day, calls, quota_resume, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, market, agent) DO UPDATE SET
                day=excluded.day, calls=excluded.calls,
                quota_resume=excluded.quota_resume, updated_at=excluded.updated_at
            """,
            (user_id, market, agent_key, day_key, calls,
             1 if quota_resume else 0, iso(current)),
        )
        conn.commit()
    return {
        "allowed": not exhausted,
        "used": calls,
        "remaining": max(0, AUTOSCAN_AGENT_QUOTA_PER_DAY - calls),
        "exhausted": exhausted,
        "quota_resume": quota_resume,
        "day": day_key,
        "agent": agent_key,
    }


def reserve_agent_quota_call(user_id: int, market: str, agent: str | None) -> dict:
    from core.analyze import AUTOSCAN_AGENT_QUOTA_PER_DAY, DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    day_key = _auto_scan_quota_day_key()
    agent_key = _agent_quota_key(agent)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT calls, day FROM auto_scan_agent_quota "
            "WHERE user_id=? AND market=? AND agent=?",
            (user_id, market, agent_key),
        ).fetchone()
        calls = int(row[0] or 0) if row else 0
        stored_day = str(row[1] or "") if row else ""
        if stored_day != day_key:
            calls = 0
        if calls >= AUTOSCAN_AGENT_QUOTA_PER_DAY:
            conn.execute(
                """
                INSERT INTO auto_scan_agent_quota
                    (user_id, market, agent, day, calls, quota_resume, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(user_id, market, agent) DO UPDATE SET
                    day=excluded.day, calls=excluded.calls,
                    quota_resume=1, updated_at=excluded.updated_at
                """,
                (user_id, market, agent_key, day_key, calls, iso(utc_now())),
            )
            conn.commit()
            return {"allowed": False, "used": calls, "remaining": 0,
                    "exhausted": True, "agent": agent_key}
        new_calls = calls + 1
        exhausted = new_calls >= AUTOSCAN_AGENT_QUOTA_PER_DAY
        conn.execute(
            """
            INSERT INTO auto_scan_agent_quota
                (user_id, market, agent, day, calls, quota_resume, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, market, agent) DO UPDATE SET
                day=excluded.day, calls=excluded.calls,
                quota_resume=excluded.quota_resume, updated_at=excluded.updated_at
            """,
            (user_id, market, agent_key, day_key, new_calls,
             1 if exhausted else 0, iso(utc_now())),
        )
        conn.commit()
    return {"allowed": True, "used": new_calls,
            "remaining": max(0, AUTOSCAN_AGENT_QUOTA_PER_DAY - new_calls),
            "exhausted": exhausted, "agent": agent_key}


def refund_agent_quota_call(user_id: int, market: str, agent: str | None) -> None:
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    day_key = _auto_scan_quota_day_key()
    agent_key = _agent_quota_key(agent)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT calls, day FROM auto_scan_agent_quota "
            "WHERE user_id=? AND market=? AND agent=?",
            (user_id, market, agent_key),
        ).fetchone()
        if row and str(row[1] or "") == day_key and int(row[0] or 0) > 0:
            calls = int(row[0]) - 1
            conn.execute(
                "UPDATE auto_scan_agent_quota SET calls=?, quota_resume=0, updated_at=? "
                "WHERE user_id=? AND market=? AND agent=?",
                (calls, iso(utc_now()), user_id, market, agent_key),
            )
        conn.commit()


def record_agent_scan_time(
    user_id: int, market: str, agent: str | None, symbol: str,
    when: datetime | None = None, *, source: str,
) -> None:
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    try:
        init_auto_scan_db()
        key = _agent_quota_key(agent)
        stamp = iso(when or utc_now())
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO agent_scan_state
                    (user_id, market, agent, symbol, last_scan_at, last_scan_source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, market, agent) DO UPDATE SET
                    symbol=excluded.symbol,
                    last_scan_at=excluded.last_scan_at,
                    last_scan_source=excluded.last_scan_source,
                    updated_at=excluded.updated_at
                """,
                (user_id, market, key, str(symbol or "").upper(), stamp, source, stamp),
            )
            conn.commit()
    except sqlite3.Error:
        pass


def get_agent_scan_times(user_id: int, market: str) -> dict[str, str]:
    from core.analyze import DB_PATH, init_auto_scan_db
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT agent, last_scan_at FROM agent_scan_state "
                "WHERE user_id=? AND market=?",
                (user_id, market),
            ).fetchall()
        return {str(agent): str(stamp) for agent, stamp in rows if agent and stamp}
    except sqlite3.Error:
        return {}


def get_agent_quota_paused_map(
    user_id: int, market: str, now: datetime | None = None,
) -> dict[str, bool]:
    from core.analyze import AUTOSCAN_AGENT_QUOTA_PER_DAY, DB_PATH, init_auto_scan_db
    try:
        init_auto_scan_db()
        day_key = _auto_scan_quota_day_key(now)
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT agent, calls, day, quota_resume FROM auto_scan_agent_quota "
                "WHERE user_id=? AND market=?",
                (user_id, market),
            ).fetchall()
        return {
            str(agent): bool(str(day) == day_key and (
                bool(quota_resume) or int(calls or 0) >= AUTOSCAN_AGENT_QUOTA_PER_DAY
            ))
            for agent, calls, day, quota_resume in rows
        }
    except sqlite3.Error:
        return {}


def get_agent_guard_alerts(user_id: int, market: str, limit: int = 1) -> list[dict]:
    from core.analyze import DB_PATH, init_auto_scan_db
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT event, source, reason, created_at FROM agent_state_audit "
                "WHERE user_id=? AND market=? AND event IN ('guard_restore','guard_enforce_off') "
                "ORDER BY id DESC LIMIT ?",
                (user_id, market, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error:
        return []


def get_agent_selection_state(user_id: int, market: str) -> dict | None:
    from core.analyze import DB_PATH, init_auto_scan_db
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT user_enabled, symbol, selection_epoch, enabled, night_resume "
                "FROM auto_scan_market_settings WHERE user_id=? AND market=?",
                (user_id, market),
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "user_enabled": bool(row[0]),
        "symbol": row[1] or "",
        "selection_epoch": int(row[2] or 0),
        "enabled": bool(row[3]),
        "night_resume": bool(row[4]),
    }


def agent_selection_allows(
    user_id: int, market: str, symbol: str, expected_epoch: int | None = None,
) -> bool:
    from core.analyze import _parse_auto_scan_symbols_text, get_agent_selection_state
    state = get_agent_selection_state(user_id, market)
    if not state or not state["user_enabled"]:
        return False
    if expected_epoch is not None and state["selection_epoch"] != int(expected_epoch):
        return False
    selected = set(_parse_auto_scan_symbols_text(state["symbol"], market))
    return str(symbol or "").upper() in selected


def get_auto_scan_market_settings(user_id: int, market: str) -> dict | None:
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT chat_id, enabled, symbol, night_resume, qty, leverage, tp1_share, "
            "user_enabled, selection_epoch, last_disable_source, last_disable_reason, last_disable_at "
            "FROM auto_scan_market_settings WHERE user_id=? AND market=?",
            (user_id, market),
        ).fetchone()
    if row is None:
        return None
    return {
        "chat_id": row[0], "enabled": bool(row[1]), "symbol": row[2] or "",
        "night_resume": bool(row[3]), "qty": row[4] or "", "leverage": int(row[5] or 0),
        "tp1_share": float(row[6]) if row[6] is not None else None,
        "user_enabled": bool(row[7]), "selection_epoch": int(row[8] or 0),
        "last_disable_source": row[9], "last_disable_reason": row[10],
        "last_disable_at": row[11],
    }


def get_miniapp_agent_symbols(user_id: int, market: str) -> dict[str, str]:
    """Agent name → coin currently assigned to that card in the Mini App."""
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT agent, symbol FROM miniapp_agent_settings WHERE user_id=? AND market=?",
            (user_id, market),
        ).fetchall()
    return {str(agent): str(symbol) for agent, symbol in rows if agent and symbol}


def set_miniapp_agent_settings(
    user_id: int, market: str, agent: str, symbol: str,
    qty: str = "", leverage: int = 0, tp1_share: float | None = None,
    mode: str | None = None,
) -> None:
    """Store one agent card. ``mode`` is the Spot-only "Chế độ" (``short`` / ``long``).

    ``None`` / an unreadable value is stored as ``long`` (today's behaviour), so a caller that
    knows nothing about the mode can never invent a new scan cadence.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    from core.agent_mode import normalize_spot_mode
    init_auto_scan_db()
    if tp1_share is None:
        raise ValueError("mỗi agent phải có tỷ lệ TP1 từ 0% đến 100%")
    try:
        share = float(tp1_share)
    except (TypeError, ValueError) as exc:
        raise ValueError("mỗi agent phải có tỷ lệ TP1 từ 0% đến 100%") from exc
    if not math.isfinite(share) or not (0.0 <= share <= 1.0):
        raise ValueError("mỗi agent phải có tỷ lệ TP1 từ 0% đến 100%")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO miniapp_agent_settings
                (user_id, market, agent, symbol, qty, leverage, tp1_share, mode, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, market, agent) DO UPDATE SET
                symbol=excluded.symbol,
                qty=excluded.qty,
                leverage=excluded.leverage,
                tp1_share=excluded.tp1_share,
                mode=excluded.mode,
                updated_at=excluded.updated_at
            """,
            (user_id, market, agent, symbol, str(qty or ""),
             int(leverage or 0), share, normalize_spot_mode(mode), iso(utc_now())),
        )
        conn.commit()


def read_miniapp_agent_configs(user_id: int, market: str) -> dict[str, dict]:
    """agent → {symbol, qty, leverage, tp1_share, mode}; DB errors propagate."""
    from core.analyze import DB_PATH, init_auto_scan_db
    from core.agent_mode import normalize_spot_mode
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT agent, symbol, qty, leverage, tp1_share, mode FROM miniapp_agent_settings "
            "WHERE user_id=? AND market=?",
            (user_id, market),
        ).fetchall()
    configs: dict[str, dict] = {}
    for agent, symbol, qty, leverage, tp1_share, mode in rows:
        if not agent or not symbol:
            continue
        configs[str(agent)] = {
            "agent": str(agent),
            "symbol": str(symbol).upper(),
            "qty": str(qty or ""),
            "leverage": int(leverage or 0),
            # NULL means this agent is not configured for automatic orders yet.
            "tp1_share": float(tp1_share) if tp1_share is not None else None,
            # Spot-only "Chế độ"; a row written before this feature reads as "long".
            "mode": normalize_spot_mode(mode),
        }
    return configs


def get_miniapp_agent_configs(user_id: int, market: str) -> dict[str, dict]:
    """Read-only UI helper: a broken DB must not take the Mini App down."""
    from core.analyze import read_miniapp_agent_configs
    try:
        return read_miniapp_agent_configs(user_id, market)
    except sqlite3.Error:
        return {}


def _auto_scan_order_cfg(user_id: int, market: str, symbol: str) -> dict:
    """Return order sizing owned by exactly one agent for this coin.

    Never fall back to a session value while per-agent configs exist: a coin with
    no owner (or with two owners) must place no automatic order. The old fallback
    could make agent A's scan spend agent B's qty/leverage.
    """
    from core.analyze import read_miniapp_agent_configs
    target = str(symbol or "").upper()
    try:
        configs = read_miniapp_agent_configs(user_id, market)
    except sqlite3.Error as exc:
        print(
            f"[AGENT_CONFIG_UNAVAILABLE] user={user_id} market={market} "
            f"symbol={target} error={exc} -> no auto order",
            flush=True,
        )
        return {
            "qty": "", "leverage": 0, "tp1_share": None,
            "agent_config_unavailable": True,
        }
    if not configs:
        return {
            "qty": "", "leverage": 0, "tp1_share": None,
            "agent_config_missing": True,
        }
    matches = [cfg for cfg in configs.values() if cfg["symbol"] == target]
    if len(matches) > 1:
        print(
            f"[AGENT_CONFIG_AMBIGUOUS] user={user_id} market={market} "
            f"symbol={target} agents={','.join(c['agent'] for c in matches)} "
            "-> no auto order",
            flush=True,
        )
        return {
            "qty": "", "leverage": 0, "tp1_share": None,
            "agent_config_ambiguous": True,
        }
    if not matches:
        print(
            f"[AGENT_CONFIG_MISSING] user={user_id} market={market} "
            f"symbol={target} -> no auto order",
            flush=True,
        )
        return {
            "qty": "", "leverage": 0, "tp1_share": None,
            "agent_config_missing": True,
        }
    agent = matches[0]
    # The agent row is authoritative. Missing sizing means "not configured yet"
    # (no automatic order) — never borrow another agent/session value.
    share = agent.get("tp1_share")
    if share is None:
        return {
            "agent": agent.get("agent"),
            "qty": "", "leverage": 0, "tp1_share": None,
            "agent_config_incomplete": True,
        }
    return {
        "agent": agent.get("agent"),
        "qty": agent.get("qty") or "",
        "leverage": int(agent.get("leverage") or 0),
        "tp1_share": float(share),
        # Spot-only "Chế độ" — the scan uses it to pick the frame set (short → Futures
        # frames). Missing/NULL already reads as "long" inside read_miniapp_agent_configs.
        "mode": agent.get("mode") or "long",
    }


def maintain_auto_scan_daily_window(now: datetime | None = None, allow_wipe: bool = True) -> dict:
    """Manage the sleep window and daily quota for the Auto Scan day (07:00-06:59 VN).

    Key rules:
    - 00:00-07:00: only users who are currently enabled get paused, via ``night_resume=1``.
    - A user who ran out of quota keeps ``enabled=0, quota_resume=1`` for the rest of the day;
      they must never be re-enabled by a daytime scheduler tick.
    - Only once a new quota day starts at 06:00 does the call count reset to 0, and only then
      is a quota-paused user re-enabled.
    - A user who manually used /autoscanoff has both resume flags set to 0, so they don't get auto re-enabled.
    """
    from core.analyze import AUTOSCAN_SLEEP_HOUR_VN, AUTOSCAN_WAKE_HOUR_VN, DB_PATH, VN_TZ, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    current = now or utc_now()
    local_now = current.astimezone(VN_TZ)
    hour = local_now.hour
    sleep_hour = max(0, min(23, int(AUTOSCAN_SLEEP_HOUR_VN)))
    wake_hour = max(0, min(23, int(AUTOSCAN_WAKE_HOUR_VN)))
    # sleep == wake (e.g. both = 0) -> treated as having NO sleep window. With the old formula,
    # "hour >= sleep or hour < wake" was always true -> autoscan disabled forever with no warning.
    in_sleep_window = (
        False if sleep_hour == wake_hour else
        (sleep_hour <= hour < wake_hour)
        if sleep_hour < wake_hour
        else (hour >= sleep_hour or hour < wake_hour)
    )
    day_key = _auto_scan_quota_day_key(current)
    disabled = 0
    resumed = 0
    quota_reset = 0
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")

        # On a new quota day (the 07:00 VN mark): reset the final-AI call count.
        # Doesn't change the enabled/resume flags here; the section below decides who gets re-enabled.
        cur = conn.execute(
            """
            UPDATE auto_scan_settings
            SET glm_calls_today=0, glm_calls_day=?, updated_at=?
            WHERE glm_calls_day IS NULL OR glm_calls_day<>?
            """,
            (day_key, iso(current), day_key),
        )
        quota_reset = int(cur.rowcount or 0)

        if in_sleep_window:
            # Only pause sessions that are on and NOT paused for exhausted quota (flag in the old table).
            cur = conn.execute(
                """
                UPDATE auto_scan_market_settings
                SET enabled=0, night_resume=1, updated_at=?
                WHERE user_enabled=1
                  AND user_id IN (SELECT user_id FROM auto_scan_settings WHERE quota_resume=0)
                """,
                (iso(current),),
            )
            disabled = int(cur.rowcount or 0)
        else:
            # Sessions paused for the night are turned back on once outside the sleep window.
            cur = conn.execute(
                """
                UPDATE auto_scan_market_settings
                SET enabled=1, night_resume=0, updated_at=?
                WHERE night_resume=1 AND user_enabled=1
                  AND user_id IN (SELECT user_id FROM auto_scan_settings WHERE quota_resume=0)
                """,
                (iso(current),),
            )
            resumed += int(cur.rowcount or 0)

            # A user with exhausted quota is only turned back on after the new day's quota has reset.
            cur = conn.execute(
                """
                UPDATE auto_scan_market_settings
                SET enabled=1, night_resume=0, updated_at=?
                WHERE user_enabled=1 AND user_id IN (
                    SELECT user_id FROM auto_scan_settings
                    WHERE quota_resume=1 AND glm_calls_day=? AND glm_calls_today=0
                )
                """,
                (iso(current), day_key),
            )
            resumed += int(cur.rowcount or 0)
            if resumed:
                # Clear the quota_resume flag in the old table so later windows handle this user normally.
                conn.execute(
                    """
                    UPDATE auto_scan_settings
                    SET quota_resume=0, enabled=1, night_resume=0
                    WHERE quota_resume=1 AND glm_calls_day=? AND glm_calls_today=0
                    """,
                    (day_key,),
                )

        conn.commit()

    # Entering the night sleep window (00:00-07:00): cancel EVERY OPEN unfilled order (per the ledger),
    # filled orders are left as they are; then clear the previous day's session order history -
    # once per night (idempotent per VN day), turned back on at 07:00 with an empty log.
    #
    # At night open orders are NO LONGER cancelled: Waiting plans live through sleep hours. They are only cancelled when
    # the 24-hour AWAKE TTL (excluding sleep hours 00:00-07:00) expires, after which the agent returns to Searching.
    wiped = 0

    return {
        "in_sleep_window": in_sleep_window,
        "disabled": disabled,
        "resumed": resumed,
        "quota_reset": quota_reset,
        "signals_wiped": wiped,
        "quota_day": day_key,
        "local_time": local_now.isoformat(),
        "sleep_hour": sleep_hour,
        "wake_hour": wake_hour,
    }


def _sleep_window_active(now: datetime) -> bool:
    from core.analyze import VN_TZ, get_sleep_window_hours
    sleep_hour, wake_hour = get_sleep_window_hours()
    hour = now.astimezone(VN_TZ).hour
    if sleep_hour == wake_hour:
        return False
    if sleep_hour < wake_hour:
        return sleep_hour <= hour < wake_hour
    return hour >= sleep_hour or hour < wake_hour


def ensure_agent_intent_guard(now: datetime | None = None) -> dict:
    """Repair runtime drift without ever overriding the user's manual on/off intent.

    ``user_enabled`` is the only manual intent. Sleep/quota are runtime pauses and
    must never clear it. A row with intent=1 that is off without a pause reason is
    restored here; a row with intent=0 is never re-enabled.
    """
    from core.analyze import AGENT_GUARD_ENABLED, DB_PATH, init_auto_scan_db, iso, utc_now
    if not AGENT_GUARD_ENABLED:
        return {"restored": 0, "enforced_off": 0, "anomalies": 0,
                "in_sleep_window": None, "disabled": True}
    init_auto_scan_db()
    current = now or utc_now()
    in_sleep = _sleep_window_active(current)
    restored = 0
    enforced_off = 0
    anomalies = 0
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT m.user_id, m.market, m.enabled, m.symbol, m.night_resume, "
            "m.user_enabled, m.last_disable_source "
            "FROM auto_scan_market_settings m "
            "ORDER BY m.user_id, m.market"
        ).fetchall()
        for row in rows:
            user_id = int(row["user_id"])
            market = str(row["market"])
            enabled = bool(row["enabled"])
            night = bool(row["night_resume"])
            intent = bool(row["user_enabled"])
            symbol = str(row["symbol"] or "").strip()
            if intent and not symbol:
                anomalies += 1
                continue
            if intent:
                if in_sleep:
                    desired_enabled, desired_night = False, True
                    event, source = "guard_sleep", "guard"
                else:
                    desired_enabled, desired_night = True, False
                    event, source = "guard_restore", "guard"
            else:
                desired_enabled, desired_night = False, False
                event, source = "guard_enforce_off", "guard"
            if enabled == desired_enabled and night == desired_night:
                continue
            before = {
                "enabled": enabled, "symbol": symbol,
                "night_resume": night, "user_enabled": intent,
            }
            after = {
                "enabled": desired_enabled, "symbol": symbol,
                "night_resume": desired_night, "user_enabled": intent,
            }
            conn.execute(
                "UPDATE auto_scan_market_settings "
                "SET enabled=?, night_resume=?, "
                "last_disable_source=CASE WHEN ?=0 THEN ? ELSE last_disable_source END, "
                "last_disable_reason=CASE WHEN ?=0 THEN ? ELSE last_disable_reason END, "
                "last_disable_at=CASE WHEN ?=0 THEN ? ELSE last_disable_at END, "
                "updated_at=? "
                "WHERE user_id=? AND market=?",
                (
                    int(desired_enabled), int(desired_night),
                    int(desired_enabled), source,
                    int(desired_enabled), event,
                    int(desired_enabled), iso(current),
                    iso(current), user_id, market,
                ),
            )
            _insert_agent_state_audit(
                conn, user_id, market, event, source,
                "runtime_drift_repaired" if desired_enabled else "runtime_pause_enforced",
                before, after,
            )
            if desired_enabled:
                restored += 1
            else:
                enforced_off += 1
        conn.commit()
    if restored or enforced_off or anomalies:
        print(
            f"[AGENT_GUARD] restored={restored} enforced_off={enforced_off} "
            f"anomalies={anomalies} sleep={int(in_sleep)}",
            flush=True,
        )
    return {
        "restored": restored,
        "enforced_off": enforced_off,
        "anomalies": anomalies,
        "in_sleep_window": in_sleep,
    }


def get_auto_scan_glm_quota_state(user_id: int, now: datetime | None = None) -> dict:
    """Read the quota before any heavy work and lock Auto Scan if the quota is already used up.

    This function does not hold or deduct quota. It's an early guard so Binance or DeepSeek
    aren't called once a user has used up their GLM quota. ``reserve_auto_scan_glm_call`` is
    still where the quota is atomically incremented right before the GLM request.
    """
    from core.analyze import AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY, DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    current = now or utc_now()
    day_key = _auto_scan_quota_day_key(current)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT glm_calls_today, glm_calls_day FROM auto_scan_settings WHERE user_id=?",
            (user_id,),
        ).fetchone()
        calls = int(row[0] or 0) if row else 0
        stored_day = str(row[1] or "") if row else ""
        if stored_day != day_key:
            calls = 0
            if row:
                conn.execute(
                    """
                    UPDATE auto_scan_settings
                    SET glm_calls_today=0, glm_calls_day=?, updated_at=?
                    WHERE user_id=?
                    """,
                    (day_key, iso(current), user_id),
                )
        exhausted = calls >= AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY
        if exhausted and row:
            conn.execute(
                """
                UPDATE auto_scan_settings
                SET enabled=0, quota_resume=1, glm_calls_today=?, glm_calls_day=?, updated_at=?
                WHERE user_id=?
                """,
                (calls, day_key, iso(current), user_id),
            )
        conn.commit()
    return {
        "allowed": not exhausted,
        "used": calls,
        "remaining": max(0, AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY - calls),
        "exhausted": exhausted,
        "day": day_key,
    }


def reserve_auto_scan_glm_call(user_id: int) -> dict:
    """Reserve one GLM call slot for the user. The Nth call still runs, and Auto Scan then turns itself off."""
    from core.analyze import AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY, DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    day_key = _auto_scan_quota_day_key()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT glm_calls_today, glm_calls_day FROM auto_scan_settings WHERE user_id=?",
            (user_id,),
        ).fetchone()
        calls = int(row[0] or 0) if row else 0
        stored_day = str(row[1] or "") if row else ""
        if stored_day != day_key:
            calls = 0
        if calls >= AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY:
            conn.execute(
                "UPDATE auto_scan_settings SET enabled=0, quota_resume=1, glm_calls_today=?, glm_calls_day=?, updated_at=? WHERE user_id=?",
                (calls, day_key, iso(utc_now()), user_id),
            )
            conn.commit()
            return {"allowed": False, "used": calls, "remaining": 0, "exhausted": True}
        new_calls = calls + 1
        exhausted = new_calls >= AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY
        # UPSERT, not UPDATE: legacy sessions can exist without a settings row,
        # and a zero-row UPDATE would silently disable the daily quota.
        conn.execute(
            """
            INSERT INTO auto_scan_settings
                (user_id, enabled, glm_calls_today, glm_calls_day, quota_resume, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                enabled=excluded.enabled,
                glm_calls_today=excluded.glm_calls_today,
                glm_calls_day=excluded.glm_calls_day,
                quota_resume=excluded.quota_resume,
                updated_at=excluded.updated_at
            """,
            (user_id, 0 if exhausted else 1, new_calls, day_key,
             1 if exhausted else 0, iso(utc_now())),
        )
        conn.commit()
    return {
        "allowed": True, "used": new_calls,
        "remaining": max(0, AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY - new_calls),
        "exhausted": exhausted,
    }


def disable_user_auto_scan(user_id: int) -> None:
    """Stop all new scans/orders for a user without touching open plans.

    Called when an admin removes the user from the whitelist. Existing filled
    plans keep their TP/SL and REST reconciliation; only new scanning stops.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    now = iso(utc_now())
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT market, enabled, symbol, user_enabled, night_resume "
            "FROM auto_scan_market_settings WHERE user_id=?",
            (user_id,),
        ).fetchall()
        for market, was_enabled, symbol, was_user_enabled, was_night in rows:
            conn.execute(
                "UPDATE auto_scan_market_settings "
                "SET enabled=0, user_enabled=0, night_resume=0, "
                "last_disable_source='admin', last_disable_reason='admin_disable', "
                "last_disable_at=?, updated_at=? WHERE user_id=? AND market=?",
                (now, now, user_id, market),
            )
            _insert_agent_state_audit(
                conn, user_id, market, "disable", "admin", "admin_disable",
                {"enabled": bool(was_enabled), "symbol": symbol or "",
                 "user_enabled": bool(was_user_enabled), "night_resume": bool(was_night)},
                {"enabled": False, "symbol": symbol or "",
                 "user_enabled": False, "night_resume": False},
            )
        conn.execute(
            "UPDATE auto_scan_settings SET enabled=0, night_resume=0, quota_resume=0, "
            "updated_at=? WHERE user_id=?",
            (now, user_id),
        )
        conn.execute(
            "UPDATE auto_scan_sessions SET status='closed', ended_at=? "
            "WHERE user_id=? AND status='active'",
            (now, user_id),
        )
        conn.commit()


def reset_user_auto_scan_config(user_id: int) -> None:
    """Reset Futures/Spot configuration to the state as if the user had never been added.

    Called when an admin removes a user: clears the coin list, the session qty/leverage/TP1 ratio,
    the agent config card, legacy sizing rows, the queue of unsent PNL results and
    turns all state back off. PnL/session history and open plans are KEPT AS IS -
    open plans still need to be tracked by the bot until they close.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    now = iso(utc_now())
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "DELETE FROM auto_scan_market_settings WHERE user_id=?", (user_id,))
        conn.execute(
            "DELETE FROM auto_scan_settings WHERE user_id=?", (user_id,))
        conn.execute(
            "DELETE FROM miniapp_agent_settings WHERE user_id=?", (user_id,))
        conn.execute(
            "UPDATE auto_scan_sessions SET status='closed', ended_at=? "
            "WHERE user_id=? AND status='active'",
            (now, user_id),
        )
        conn.execute(
            "DELETE FROM plan_close_notifications WHERE user_id=?", (user_id,))
        conn.execute(
            "DELETE FROM plan_event_notifications WHERE user_id=?", (user_id,))
        conn.commit()


def get_auto_scan_enabled_users() -> list[dict]:
    """Sessions that are on - each row is one (user, market) so the scheduler scans futures/spot separately."""
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT user_id, chat_id, symbol, market FROM auto_scan_market_settings "
            "WHERE enabled=1 AND user_enabled=1 AND chat_id IS NOT NULL "
            "ORDER BY user_id, market"
        ).fetchall()
    return [
        {"user_id": int(r[0]), "chat_id": int(r[1]), "symbols": r[2] or "", "market": r[3]}
        for r in rows
    ]


def _auto_scan_state_get(key: str) -> str | None:
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM auto_scan_state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _auto_scan_state_set(key: str, value: str) -> None:
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO auto_scan_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, iso(utc_now())),
        )
        conn.commit()


def _spot_agent_modes() -> list[tuple[int, str, str]]:
    """(user_id, agent, mode) for every stored Spot agent card.

    The mode lives on the agent row itself (``miniapp_agent_settings.mode``), so the Spot
    cadence is read from exactly what the Mini App saved. A database without the column (or
    with NULL) reads as ``long`` — today's behaviour, never a new cadence by accident.
    """
    from core.analyze import DB_PATH, init_auto_scan_db
    from core.agent_mode import normalize_spot_mode
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT user_id, agent, mode FROM miniapp_agent_settings WHERE market='spot'"
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"[SCAN] spot mode unreadable ({type(exc).__name__}: {exc}) -> mode=long",
              flush=True)
        return []
    return [(int(uid or 0), str(agent or ""), normalize_spot_mode(mode))
            for uid, agent, mode in rows]


def spot_scan_mode_for_user(user_id: int) -> str:
    """The Spot "Chế độ" that owns this user's scan cadence.

    ``short`` wins as soon as ANY of the user's Spot agents is short-term (a 15-minute slot
    must exist for that agent); otherwise the user keeps the hourly cadence.
    """
    from core.agent_mode import SPOT_MODE_LONG, SPOT_MODE_SHORT
    modes = [mode for uid, _agent, mode in _spot_agent_modes() if uid == int(user_id or 0)]
    return SPOT_MODE_SHORT if SPOT_MODE_SHORT in modes else SPOT_MODE_LONG


def _spot_scan_mode_state() -> tuple[str, str]:
    """(mode, agent) that drives the next Spot slot — ``agent`` only feeds the log line."""
    from core.agent_mode import SPOT_MODE_LONG, SPOT_MODE_SHORT
    stored = _spot_agent_modes()
    for _uid, agent, mode in stored:
        if mode == SPOT_MODE_SHORT:
            return SPOT_MODE_SHORT, agent or "-"
    return SPOT_MODE_LONG, (stored[0][1] if stored else "-")


# Last mode printed by `_log_spot_scan_mode` — a switch is logged ONCE, not on every tick.
_SPOT_SCAN_MODE_LOGGED: str | None = None


def _log_spot_scan_mode(mode: str, interval: int, agent: str) -> None:
    """Print the Spot cadence once per mode change (the scheduler ticks every few seconds)."""
    global _SPOT_SCAN_MODE_LOGGED
    if mode == _SPOT_SCAN_MODE_LOGGED:
        return
    _SPOT_SCAN_MODE_LOGGED = mode
    print(f"[SCAN] spot mode={mode} interval={interval}s agent={agent}", flush=True)


def _spot_auto_scan_interval_seconds() -> int:
    """Spot scan interval from the STORED mode: ``short`` = 900 s, ``long`` = 3600 s.

    ``long`` keeps today's cadence and still honours ``AUTOSCAN_SPOT_INTERVAL_SECONDS``
    (default 3600); ``short`` is fixed at 900 s because it has to line up with the Futures
    15m candle close it now analyses.
    """
    from core.analyze import AUTOSCAN_INTERVAL_SECONDS
    from core.agent_mode import SPOT_MODE_LONG, spot_scan_interval_seconds
    mode, agent = _spot_scan_mode_state()
    if mode == SPOT_MODE_LONG:
        interval = max(60, int(AUTOSCAN_INTERVAL_SECONDS.get("spot", 3600) or 3600))
    else:
        interval = spot_scan_interval_seconds(mode)
    _log_spot_scan_mode(mode, interval, agent)
    return interval


def _auto_scan_interval_seconds(market: str) -> int:
    from core.analyze import AUTOSCAN_INTERVAL_SECONDS
    # Spot follows the per-agent "Chế độ"; Futures keeps the env/config interval untouched.
    if str(market or "").lower() == "spot":
        return _spot_auto_scan_interval_seconds()
    return max(60, int(AUTOSCAN_INTERVAL_SECONDS.get(market, 3600) or 900))


def _slot_is_hour_aligned(slot: str | None) -> bool:
    """True when the slot starts exactly on the hour (…T10:00:00+00:00)."""
    from core.analyze_utils import parse_utc_datetime
    dt = parse_utc_datetime(slot)
    if dt is None:
        return True
    return dt.minute == 0 and dt.second == 0


def spot_user_scan_due_in_slot(user_id: int, slot: str | None) -> bool:
    """Cadence is per agent while the slot is per market: keep the two consistent.

    When a ``short`` agent in the roster pushes the Spot slot to 15 minutes, an agent still set
    to ``long`` must NOT be scanned 4× per hour — it keeps today's hourly cadence and only runs
    on the hour-aligned slots. With no ``short`` agent anywhere the market interval is already
    3600 s and this is a no-op.
    """
    from core.agent_mode import SPOT_MODE_SHORT, spot_scan_interval_seconds
    if _auto_scan_interval_seconds("spot") >= spot_scan_interval_seconds("long"):
        return True
    if spot_scan_mode_for_user(user_id) == SPOT_MODE_SHORT:
        return True
    return _slot_is_hour_aligned(slot)


def _slot_state_key(market: str) -> str:
    """Slot state split per market - each market has its own scan frequency, hence its own slot."""
    return f"last_scan_slot:{market}"


def _auto_scan_slot_info(now: datetime | None = None, market: str = "futures") -> dict:
    from core.analyze import AUTOSCAN_CANDLE_CLOSE_DELAY_SECONDS, iso, utc_now
    now = (now or utc_now()).astimezone(timezone.utc)
    interval = _auto_scan_interval_seconds(market)
    delay = max(0, int(AUTOSCAN_CANDLE_CLOSE_DELAY_SECONDS.get(market, 5) or 0))
    epoch = int(now.timestamp())
    slot_epoch = (epoch // interval) * interval
    slot_dt = datetime.fromtimestamp(slot_epoch, tz=timezone.utc)
    next_slot_dt = datetime.fromtimestamp(slot_epoch + interval, tz=timezone.utc)
    due = epoch >= slot_epoch + delay
    return {
        "market": market,
        "slot_epoch": slot_epoch,
        "slot": iso(slot_dt),
        "next_slot": iso(next_slot_dt),
        "due": due,
        "seconds_after_slot": epoch - slot_epoch,
        "delay_seconds": delay,
        "interval_seconds": interval,
    }


def should_run_auto_scan_now(market: str = "futures") -> tuple[bool, dict]:
    from core.analyze import _auto_scan_state_get
    info = _auto_scan_slot_info(market=market)
    last_slot = _auto_scan_state_get(_slot_state_key(market))
    if last_slot is None:
        # The old DB only has one shared 'last_scan_slot' key -> inherit it, otherwise the first deploy would
        # rescan the slot just scanned -> duplicate orders for the same signal.
        last_slot = _auto_scan_state_get("last_scan_slot")
    if not info.get("due"):
        info["skip_reason"] = f"waiting candle close delay {info.get('delay_seconds')}s"
        return False, info
    if last_slot == info.get("slot"):
        info["skip_reason"] = "slot already scanned"
        return False, info
    return True, info


def claim_auto_scan_slot(slot: str, market: str = "futures") -> bool:
    """ATOMICALLY claim the slot in the DB, PER MARKET - safe when 2 processes share bot.db.

    `should_run_auto_scan_now()` only READS last_scan_slot:{market}; two processes ticking together can both
    pass that check before the other process writes -> both scan and PLACE DUPLICATE ORDERS.
    This claim merges check + write under one write lock (BEGIN IMMEDIATE) so only one side wins.
    Returns False if the slot was already claimed - the loser must skip.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    now = iso(utc_now())
    key = _slot_state_key(market)
    with sqlite3.connect(DB_PATH, timeout=30) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT value FROM auto_scan_state WHERE key=?", (key,)
        ).fetchone()
        claimed = row[0] if row else None
        if claimed is None:
            # Mirrors the fallback in should_run_auto_scan_now: the old DB has no per-market key.
            legacy = conn.execute(
                "SELECT value FROM auto_scan_state WHERE key='last_scan_slot'"
            ).fetchone()
            claimed = legacy[0] if legacy else None
        if claimed is not None and str(claimed) == str(slot):
            conn.rollback()
            return False
        conn.execute(
            """
            INSERT INTO auto_scan_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, slot, now),
        )
        conn.execute(
            """
            INSERT INTO auto_scan_state (key, value, updated_at)
            VALUES ('last_scan_at', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (now, now),
        )
        conn.commit()
    return True


def _record_auto_scan_log(
    user_id: int | None,
    chat_id: int | None,
    symbol: str,
    mode: str,
    *,
    scan_slot: str | None = None,
    stage: str,
    status: str,
    reason: str | None = None,
    final_direction: str | None = None,
    final_confidence: int | None = None,
    prediction_id: int | None = None,
) -> None:
    from core.analyze import AUTOSCAN_DEBUG, AUTOSCAN_LOG_RETENTION_DAYS, DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO auto_scan_logs
                (user_id, chat_id, symbol, mode, scan_slot, scanned_at, stage, status,
                 final_direction, final_confidence, reason, prediction_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, chat_id, symbol, mode, scan_slot, iso(utc_now()), stage, status,
             final_direction, final_confidence, reason, prediction_id),
        )
        log_cutoff = iso(utc_now() - timedelta(days=AUTOSCAN_LOG_RETENTION_DAYS))
        conn.execute("DELETE FROM auto_scan_logs WHERE scanned_at < ?", (log_cutoff,))
        conn.commit()
    if AUTOSCAN_DEBUG:
        print(
            f"[AUTO_SCAN] log user={user_id} symbol={symbol} mode={mode} stage={stage} "
            f"status={status} final={final_direction}/{final_confidence} reason={reason}",
            flush=True,
        )


def record_plan_invalidation_skip(
    user_id: int | None,
    chat_id: int | None,
    symbol: str,
    mode: str,
    direction: str,
    *,
    live_price,
    plan: dict | None,
    scan_slot: str | None = None,
    plan_created_at: str | None = None,
    reason: str | None = None,
) -> None:
    """E1 audit row — one per plan refused because its invalidation level was already crossed.

    Records the numbers the decision actually used (live tick, `sl_original`, the entry zone) so
    the rule can be judged later: skip too eagerly and the market keeps going the plan's way;
    skip correctly and price stays past the level. A DB failure is swallowed — an audit row must
    never turn a safe skip into a crash.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now

    def _num(value):
        try:
            out = float(value)
        except (TypeError, ValueError):
            return None
        return out if out == out and out not in (float("inf"), float("-inf")) else None

    plan = plan or {}
    live = _num(live_price)
    sl_original = _num(plan.get("sl_original"))
    if sl_original is None:
        sl_original = _num(plan.get("sl"))
    entry_low = _num(plan.get("entry_thap"))
    entry_high = _num(plan.get("entry_cao"))
    entry_mid = None
    if entry_low is not None and entry_high is not None:
        entry_mid = (entry_low + entry_high) / 2
    distance = None
    if live is not None and sl_original:
        distance = (live - sl_original) / sl_original * 100

    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO plan_invalidation_skips
                    (user_id, chat_id, symbol, mode, direction, scan_slot, scanned_at,
                     live_price, sl_original, sl_final, entry_low, entry_high, entry_mid,
                     tp1, tp2, distance_pct, plan_created_at, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, chat_id, str(symbol).upper(), str(mode), str(direction).upper(),
                 scan_slot, iso(utc_now()), live, sl_original, _num(plan.get("sl")),
                 entry_low, entry_high, entry_mid, _num(plan.get("tp1")), _num(plan.get("tp2")),
                 distance, plan_created_at, reason),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 — auditing must never break the skip itself
        print(f"[PLAN_INVALIDATION] audit insert failed symbol={symbol}: "
              f"{type(exc).__name__}", flush=True)


def _auto_scan_text_header(symbol: str, mode: str) -> str:
    mode_label = "FUTURES" if mode == "futures" else "SPOT"
    return f"{COIN} AUTO SCAN — {symbol} — {mode_label}\n"


def _autoscan_balance_alert_key(user_id: int, mode: str, symbol: str) -> str:
    return f"balance_alert:{user_id}:{mode}:{symbol.upper()}"


def _autoscan_balance_alert_once(user_id: int, mode: str, symbol: str,
                                 reason: str) -> str | None:
    """Return a user notice only on the transition into insufficient balance."""
    from core.analyze import _auto_scan_state_get, _auto_scan_state_set
    if "-2019" not in reason:
        return None
    key = _autoscan_balance_alert_key(user_id, mode, symbol)
    if _auto_scan_state_get(key) == "insufficient":
        return None
    _auto_scan_state_set(key, "insufficient")
    match = re.search(
        r"cần ít nhất\s+([0-9.,]+).*?hiện có\s+([0-9.,]+)", reason,
        flags=re.IGNORECASE,
    )
    if match:
        try:
            required = float(match.group(1).replace(",", ""))
            available = float(match.group(2).replace(",", ""))
            return (
                f"{WARNING} Auto Scan bỏ qua: số dư {mode.upper()} khả dụng không đủ.\n"
                f"{CAPITAL} Cần: {required:.2f} USDT\n"
                f"{CAPITAL} Hiện có: {available:.2f} USDT"
            )
        except (TypeError, ValueError):
            pass
    return f"{WARNING} Auto Scan bỏ qua: số dư {mode.upper()} khả dụng không đủ."


def _autoscan_balance_alert_reset(user_id: int, mode: str, symbol: str) -> None:
    from core.analyze import _auto_scan_state_get, _auto_scan_state_set
    key = _autoscan_balance_alert_key(user_id, mode, symbol)
    if _auto_scan_state_get(key) == "insufficient":
        _auto_scan_state_set(key, "ok")
