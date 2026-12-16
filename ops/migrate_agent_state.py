"""Idempotent pre-restart migration for agent-bound plan rows.

- Converts legacy mode labels (long/swing/...) before matching agents.
- Adds the `agent` column to auto_scan_signals when missing.
- Backfills auto_scan_signals.agent from miniapp_agent_settings by
  (user_id, market/mode, symbol) ONLY when the mapping is unambiguous.
- Never changes plan prices, quantities, leverage or tp1_share.

Run on the VPS before restart:
    /opt/teopard_bot/.venv/bin/python /opt/teopard_bot/ops/migrate_agent_state.py /data/bot.db
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from storage.mode_migration import migrate_mode_values
except Exception:  # pragma: no cover - standalone fallback
    migrate_mode_values = None


TERMINAL_STATES = ("closed", "canceled", "expired", "failed", "manual_canceled", "signal_only")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]).lower() for row in conn.execute(f'PRAGMA table_info("{table}")')}


def migrate(db_path: str) -> dict:
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        mode_changed = 0
        if migrate_mode_values is not None:
            mode_changed = migrate_mode_values(conn)
            conn.commit()

        if "auto_scan_signals" not in tables:
            return {"db": db_path, "mode_changed": mode_changed,
                    "backfilled": 0, "ambiguous": 0, "remaining_null": 0,
                    "active_unbound": 0, "note": "auto_scan_signals chưa tồn tại"}

        cols = _table_columns(conn, "auto_scan_signals")
        added_column = False
        if "agent" not in cols:
            conn.execute("ALTER TABLE auto_scan_signals ADD COLUMN agent TEXT")
            conn.commit()
            added_column = True
            cols.add("agent")

        configs: dict[tuple[int, str, str], set[str]] = {}
        if "miniapp_agent_settings" in tables:
            for user_id, market, agent, symbol in conn.execute(
                "SELECT user_id, market, agent, symbol FROM miniapp_agent_settings"
            ):
                if not agent or not symbol:
                    continue
                key = (int(user_id), str(market or "").strip().lower(), str(symbol).upper())
                configs.setdefault(key, set()).add(str(agent))

        backfilled = 0
        ambiguous = 0
        rows = conn.execute(
            "SELECT id, user_id, mode, symbol, agent FROM auto_scan_signals"
        ).fetchall()
        for row_id, user_id, mode, symbol, agent in rows:
            if agent not in (None, ""):
                continue
            key = (int(user_id), str(mode or "").strip().lower(), str(symbol or "").upper())
            matches = sorted(configs.get(key, set()))
            if len(matches) == 1:
                conn.execute(
                    "UPDATE auto_scan_signals SET agent=? WHERE id=?", (matches[0], row_id)
                )
                backfilled += 1
            elif len(matches) > 1:
                ambiguous += 1
        conn.commit()

        marks = ",".join("?" for _ in TERMINAL_STATES)
        remaining_null = conn.execute(
            "SELECT COUNT(*) FROM auto_scan_signals WHERE agent IS NULL"
        ).fetchone()[0]
        active_unbound = conn.execute(
            f"SELECT COUNT(*) FROM auto_scan_signals "
            f"WHERE agent IS NULL AND COALESCE(order_status,'') <> 'no_auto' "
            f"AND (intent_status IS NULL OR intent_status NOT IN ({marks}))",
            TERMINAL_STATES,
        ).fetchone()[0]
        return {
            "db": db_path,
            "mode_changed": mode_changed,
            "added_agent_column": added_column,
            "backfilled": backfilled,
            "ambiguous": ambiguous,
            "remaining_null": int(remaining_null),
            "active_unbound": int(active_unbound),
        }
    finally:
        conn.close()


def main() -> None:
    db_path = sys.argv[1] if len(sys.argv) > 1 else "/data/bot.db"
    print(json.dumps(migrate(db_path), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
