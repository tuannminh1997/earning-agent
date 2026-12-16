"""SQLite bootstrap and persistence primitives (predictions, auto scan state, settings).

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import os
import sqlite3
from datetime import timedelta
from storage.evaluation_store import (
    AUTOSCAN_LOG_RETENTION_DAYS,
    cleanup_evaluation_data,
    prompt_hash,
    save_evaluation_case,
)
from storage.mode_migration import migrate_mode_values
from trading.autoscan import _active_auto_scan_session_id
from trading.engine_plan import (
    _extract_json_object,
    _num_or_none,
    parse_prediction_from_output,
)
from core.analyze_config import (
    BINANCE_QUOTE_ASSET,
    DB_PATH,
    HIDDEN_LEARNING_RESULTS,
    HIDDEN_LEARNING_RETENTION_LIMIT,
    MINIAPP_AGENT_COUNT_MAX,
    OPEN_PREDICTION_RESULTS,
    VISIBLE_PREDICTION_RETENTION_LIMIT,
    _env_int,
)
from core.analyze_utils import (
    iso,
    utc_now,
)
from core.analyze_prompts import load_system_prompt



# Auto Scan sleep window in Vietnam time: 00:00-07:00.
AUTOSCAN_SLEEP_HOUR_VN = _env_int("AUTOSCAN_SLEEP_HOUR_VN", 0, lo=0, hi=23)


AUTOSCAN_WAKE_HOUR_VN = _env_int("AUTOSCAN_WAKE_HOUR_VN", 7, lo=0, hi=23)




_prediction_db_initialized = False




def init_prediction_db() -> None:
    global _prediction_db_initialized
    if _prediction_db_initialized:
        return
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS predictions (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id             INTEGER,
                chat_id             INTEGER,
                symbol              TEXT NOT NULL,
                mode                TEXT NOT NULL,
                created_at          TEXT NOT NULL,
                check_after_hours   INTEGER NOT NULL DEFAULT 12,
                entry_wait_hours    INTEGER NOT NULL DEFAULT 12,
                max_hold_hours      INTEGER NOT NULL DEFAULT 72,
                next_check_at       TEXT,
                direction           TEXT NOT NULL,
                entry_low           REAL,
                entry_high          REAL,
                sl                  REAL,
                tp1                 REAL,
                tp2                 REAL,
                entry_status        TEXT NOT NULL DEFAULT 'PENDING_ENTRY',
                entry_filled_at     TEXT,
                entry_price         REAL,
                trade_closed_at     TEXT,
                rr_result           REAL,
                hold_hours          REAL,
                market_snapshot     TEXT,
                feature_snapshot    TEXT,
                reasoning_summary   TEXT,
                full_response       TEXT,
                result              TEXT NOT NULL DEFAULT 'PENDING_ENTRY',
                result_price        REAL,
                result_reason       TEXT,
                result_checked_at   TEXT
            )
        """)
        for col, definition in [
            ("user_id", "INTEGER"),
            ("chat_id", "INTEGER"),
            ("check_after_hours", "INTEGER NOT NULL DEFAULT 12"),
            ("entry_wait_hours", "INTEGER NOT NULL DEFAULT 12"),
            ("max_hold_hours", "INTEGER NOT NULL DEFAULT 72"),
            ("next_check_at", "TEXT"),
            ("entry_status", "TEXT NOT NULL DEFAULT 'PENDING_ENTRY'"),
            ("entry_filled_at", "TEXT"),
            ("entry_price", "REAL"),
            ("trade_closed_at", "TEXT"),
            ("rr_result", "REAL"),
            ("hold_hours", "REAL"),
            ("reasoning_summary", "TEXT"),
            ("full_response", "TEXT"),
            ("result_reason", "TEXT"),
            ("result_checked_at", "TEXT"),
            ("market_snapshot", "TEXT"),
            ("feature_snapshot", "TEXT"),
            ("setup_status", "TEXT"),
            ("lifecycle_status", "TEXT"),
            ("mae", "REAL"),
            ("mfe", "REAL"),
        ]:
            try:
                conn.execute(f"ALTER TABLE predictions ADD COLUMN {col} {definition}")
            except sqlite3.OperationalError:
                pass

        # Migrate old PENDING rows to lifecycle naming.
        try:
            conn.execute("UPDATE predictions SET result='PENDING_ENTRY' WHERE result='PENDING'")
            conn.execute("UPDATE predictions SET entry_status='PENDING_ENTRY' WHERE entry_status IS NULL OR entry_status='' ")
        except sqlite3.OperationalError:
            pass

        # Indexes actually used: history/prune (user_id, id) + auto-check (result, next_check_at).
        # idx_predictions_user_symbol_mode_id was dropped — no query filters by symbol/mode anymore
        # (/stats by symbol was removed, /history shows every coin).
        conn.execute("CREATE INDEX IF NOT EXISTS idx_predictions_user_id_id ON predictions(user_id, id DESC)")
        conn.execute("DROP INDEX IF EXISTS idx_predictions_user_symbol_mode_id")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_predictions_result_next_check ON predictions(result, next_check_at)")
        migrate_mode_values(conn)

        # Retention: each user keeps the 10 newest terminal rows, the hidden group keeps 5.
        # The limit MUST be split per group (hidden vs visible) — it used to be one shared limit
        # so the hidden group was retained using the visible group's limit.
        # Only terminal rows are counted, so open orders take no slot and are never deleted.
        hidden_a, hidden_b = HIDDEN_LEARNING_RESULTS
        open_a, open_b = OPEN_PREDICTION_RESULTS
        conn.execute(
            """
            DELETE FROM predictions
            WHERE id IN (
                SELECT id FROM (
                    SELECT
                        id,
                        ROW_NUMBER() OVER (
                            PARTITION BY user_id,
                                CASE WHEN result IN (?, ?) THEN 1 ELSE 0 END
                            ORDER BY id DESC
                        ) AS keep_rank,
                        CASE WHEN result IN (?, ?) THEN 1 ELSE 0 END AS is_hidden
                    FROM predictions
                    WHERE user_id IS NOT NULL
                      AND result NOT IN (?, ?)
                ) ranked
                WHERE keep_rank > CASE WHEN is_hidden = 1 THEN ? ELSE ? END
            )
            """,
            (hidden_a, hidden_b, hidden_a, hidden_b, open_a, open_b,
             HIDDEN_LEARNING_RETENTION_LIMIT, VISIBLE_PREDICTION_RETENTION_LIMIT),
        )
        conn.commit()
    _prediction_db_initialized = True




def _ensure_v50_tables() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS analysis_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                user_id INTEGER,
                chat_id INTEGER,
                symbol TEXT NOT NULL,
                mode TEXT NOT NULL,
                source TEXT NOT NULL,
                model TEXT,
                data_variant TEXT,
                planner_input TEXT,
                planner_output TEXT,
                setup_status TEXT,
                current_price REAL,
                outcome TEXT DEFAULT 'SETUP_CREATED',
                mae REAL,
                mfe REAL
            )
        """)
        for table in ("predictions",):
            for col, definition in [
                ("setup_status", "TEXT"),
                ("mae", "REAL"),
                ("mfe", "REAL"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
                except sqlite3.OperationalError:
                    pass




def _save_analysis_snapshot(**kwargs) -> None:
    """Save the full case whenever Planner is called; the older history and Auto log still serve their own separate UI."""
    try:
        planner_output = kwargs.get("planner_output") or ""
        public_output = kwargs.get("public_output") or planner_output
        # Prefer parsing JSON (the futures/spot flow returns raw JSON); fall back to the legacy text parser.
        parsed_json = _extract_json_object(public_output)
        if parsed_json is not None and parsed_json.get("quyet_dinh") is not None:
            raw = str(parsed_json["quyet_dinh"]).upper().replace(" ", "_").replace("-", "_")
            direction = {"BUY": "LONG", "MUA": "LONG", "SELL": "SHORT"}.get(raw, raw)
            entry_low = _num_or_none(parsed_json.get("entry_thap"))
            entry_high = _num_or_none(parsed_json.get("entry_cao"))
            sl = _num_or_none(parsed_json.get("sl"))
            tp1 = _num_or_none(parsed_json.get("tp1"))
            tp2 = _num_or_none(parsed_json.get("tp2"))
        else:
            parsed = parse_prediction_from_output(public_output)
            direction = (parsed.get("direction") or "").upper()
            entry_low = parsed.get("entry_low")
            entry_high = parsed.get("entry_high")
            sl = parsed.get("sl")
            tp1 = parsed.get("tp1")
            tp2 = parsed.get("tp2")
        # Two states: LONG/SHORT = TRADE, everything else (including an unreadable decision) = NO_TRADE.
        if direction in ("LONG", "SHORT"):
            status, phase, final_result = "TRADE", "PLANNER_APPROVED", direction
        else:
            if direction not in ("NO_TRADE",):
                print(
                    f"[PLANNER_INVALID_DECISION] symbol={kwargs.get('symbol')} mode={kwargs.get('mode')} "
                    f"direction={direction!r} -> ghi nhận như NO_TRADE",
                    flush=True,
                )
            status, phase, final_result = "NO_TRADE", "PLANNER_NO_TRADE", "NO_TRADE"

        funding_ctx = kwargs.get("funding_context") or {}
        save_evaluation_case(
            user_id=kwargs.get("user_id"), chat_id=kwargs.get("chat_id"), source=kwargs.get("source") or "unknown",
            symbol=kwargs.get("symbol"), mode=kwargs.get("mode"), pipeline_phase=phase, final_result=final_result,
            current_price=kwargs.get("current_price"),
            planner_direction=direction, planner_status=status,
            entry_low=entry_low,
            entry_high=entry_high, sl=sl, tp1=tp1, tp2=tp2,
            market_packet=kwargs.get("planner_input"), planner_output=planner_output,
            public_output=public_output, planner_prompt_hash=prompt_hash(load_system_prompt(kwargs.get("mode") or "spot")),
            funding_rate_pct=funding_ctx.get("latest_pct"),
            created_at=kwargs.get("snapshot_at"),
        )
        cleanup_evaluation_data()
    except Exception as exc:
        print(f"[SNAPSHOT_SAVE_ERROR] {exc}", flush=True)




# ─── Auto Scan Mode: hourly Planner call, gated only on NO_TRADE ─────────────

_auto_scan_db_initialized = False




def init_auto_scan_db() -> None:
    """Separate DB for auto scan, kept apart from manual mode/drafts."""
    global _auto_scan_db_initialized
    if _auto_scan_db_initialized:
        return
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_settings (
                user_id     INTEGER PRIMARY KEY,
                chat_id     INTEGER,
                enabled     INTEGER NOT NULL DEFAULT 0,
                symbols     TEXT NOT NULL DEFAULT '',
                night_resume INTEGER NOT NULL DEFAULT 0,
                quota_resume INTEGER NOT NULL DEFAULT 0,
                glm_calls_today INTEGER NOT NULL DEFAULT 0,
                glm_calls_day TEXT NOT NULL DEFAULT '',
                updated_at  TEXT NOT NULL
            )
        """)
        # Scan session per (user, market): futures and spot are independent, with their order-placing config.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key         TEXT PRIMARY KEY,
                value       TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_market_settings (
                user_id     INTEGER NOT NULL,
                market      TEXT NOT NULL,
                chat_id     INTEGER,
                enabled     INTEGER NOT NULL DEFAULT 0,
                symbol      TEXT NOT NULL DEFAULT '',
                night_resume INTEGER NOT NULL DEFAULT 0,
                qty         TEXT NOT NULL DEFAULT '',
                leverage    INTEGER NOT NULL DEFAULT 0,
                tp1_share   REAL NOT NULL DEFAULT 0.8,
                updated_at  TEXT NOT NULL,
                PRIMARY KEY(user_id, market)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_signals (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id       INTEGER,
                chat_id       INTEGER,
                symbol        TEXT NOT NULL,
                mode          TEXT NOT NULL,
                direction     TEXT NOT NULL,
                confidence    INTEGER,
                sent_at       TEXT NOT NULL,
                prediction_id INTEGER
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_logs (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id           INTEGER,
                chat_id           INTEGER,
                symbol            TEXT NOT NULL,
                mode              TEXT NOT NULL,
                scan_slot         TEXT,
                scanned_at        TEXT NOT NULL,
                stage             TEXT NOT NULL,
                status            TEXT NOT NULL,
                final_direction   TEXT,
                final_confidence  INTEGER,
                reason            TEXT,
                prediction_id     INTEGER
            )
        """)
        # E1 — audit of every plan refused because its OWN invalidation level was already crossed
        # when placement was attempted. One row per refusal, with the numbers the decision used, so
        # the rule can later be judged on data ("did the market really keep going against us?")
        # instead of on a text log line. Additive: nothing else reads or writes this table.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS plan_invalidation_skips (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id         INTEGER,
                chat_id         INTEGER,
                symbol          TEXT NOT NULL,
                mode            TEXT NOT NULL,
                direction       TEXT NOT NULL,
                scan_slot       TEXT,
                scanned_at      TEXT NOT NULL,
                live_price      REAL,
                sl_original     REAL,
                sl_final        REAL,
                entry_low       REAL,
                entry_high      REAL,
                entry_mid       REAL,
                tp1             REAL,
                tp2             REAL,
                distance_pct    REAL,
                plan_created_at TEXT,
                reason          TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_plan_invalidation_scanned
            ON plan_invalidation_skips (scanned_at)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_state (
                key        TEXT PRIMARY KEY,
                value      TEXT,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_sessions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                market      TEXT NOT NULL,
                chat_id     INTEGER,
                started_at  TEXT NOT NULL,
                ended_at    TEXT,
                status      TEXT NOT NULL DEFAULT 'active'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_session_income (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id   INTEGER NOT NULL,
                user_id      INTEGER NOT NULL,
                symbol       TEXT NOT NULL,
                income_type  TEXT NOT NULL,
                tran_id      TEXT NOT NULL,
                income       REAL NOT NULL DEFAULT 0,
                asset        TEXT,
                income_time  INTEGER,
                UNIQUE(session_id, income_type, tran_id)
            )
        """)
        # Mini App agent cards: each agent keeps its own coin + leverage/qty/tp1_share.
        # The session row remains the fallback for coins not assigned to an agent.
        # `mode` is the Spot-only "Chế độ" ("short" | "long"); NULL/absent reads as long.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS miniapp_agent_settings (
                user_id    INTEGER NOT NULL,
                market     TEXT NOT NULL,
                agent      TEXT NOT NULL,
                symbol     TEXT NOT NULL,
                qty        TEXT,
                leverage   INTEGER,
                tp1_share  REAL,
                mode       TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, market, agent)
            )
        """)
        for col, definition in [
            ("qty", "TEXT"),
            ("leverage", "INTEGER"),
            ("tp1_share", "REAL"),
            ("mode", "TEXT"),
        ]:
            try:
                conn.execute(f"ALTER TABLE miniapp_agent_settings ADD COLUMN {col} {definition}")
            except sqlite3.OperationalError:
                pass
        # One coin can belong to exactly one agent in a tab. The app-level check
        # is not atomic, so the DB must reject a concurrent double-assignment.
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_miniapp_agent_symbol_unique_insert
            BEFORE INSERT ON miniapp_agent_settings
            WHEN EXISTS (
                SELECT 1 FROM miniapp_agent_settings
                WHERE user_id=NEW.user_id AND market=NEW.market
                  AND agent<>NEW.agent AND UPPER(symbol)=UPPER(NEW.symbol)
            )
            BEGIN
                SELECT RAISE(ABORT, 'agent_symbol_already_assigned');
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_miniapp_agent_symbol_unique_update
            BEFORE UPDATE OF symbol ON miniapp_agent_settings
            WHEN EXISTS (
                SELECT 1 FROM miniapp_agent_settings
                WHERE user_id=NEW.user_id AND market=NEW.market
                  AND agent<>NEW.agent AND UPPER(symbol)=UPPER(NEW.symbol)
            )
            BEGIN
                SELECT RAISE(ABORT, 'agent_symbol_already_assigned');
            END
        """)
        for col, definition in [
            ("symbols", "TEXT NOT NULL DEFAULT ''"),
            ("night_resume", "INTEGER NOT NULL DEFAULT 0"),
            ("quota_resume", "INTEGER NOT NULL DEFAULT 0"),
            ("glm_calls_today", "INTEGER NOT NULL DEFAULT 0"),
            ("glm_calls_day", "TEXT NOT NULL DEFAULT ''"),
        ]:
            try:
                conn.execute(f"ALTER TABLE auto_scan_settings ADD COLUMN {col} {definition}")
            except sqlite3.OperationalError:
                pass
        try:
            conn.execute("ALTER TABLE auto_scan_market_settings ADD COLUMN tp1_share REAL NOT NULL DEFAULT 0.8")
        except sqlite3.OperationalError:
            pass
        user_enabled_added = False
        for col, definition in [
            ("user_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("selection_epoch", "INTEGER NOT NULL DEFAULT 0"),
            ("last_disable_source", "TEXT"),
            ("last_disable_reason", "TEXT"),
            ("last_disable_at", "TEXT"),
        ]:
            try:
                conn.execute(f"ALTER TABLE auto_scan_market_settings ADD COLUMN {col} {definition}")
                if col == "user_enabled":
                    user_enabled_added = True
            except sqlite3.OperationalError:
                pass
        if user_enabled_added:
            conn.execute(
                """
                UPDATE auto_scan_market_settings
                SET user_enabled=1
                WHERE enabled=1
                   OR night_resume=1
                   OR user_id IN (
                       SELECT user_id FROM auto_scan_settings WHERE quota_resume=1
                   )
                """
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_state_audit (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL,
                market       TEXT NOT NULL,
                event        TEXT NOT NULL,
                source       TEXT NOT NULL,
                reason       TEXT,
                before_json  TEXT,
                after_json   TEXT,
                created_at   TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_state_audit_user_market "
            "ON agent_state_audit(user_id, market, id DESC)"
        )
        agent_quota_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='auto_scan_agent_quota'"
        ).fetchone()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auto_scan_agent_quota (
                user_id    INTEGER NOT NULL,
                market     TEXT NOT NULL,
                agent      TEXT NOT NULL,
                day        TEXT NOT NULL,
                calls      INTEGER NOT NULL DEFAULT 0,
                quota_resume INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(user_id, market, agent)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_scan_state (
                user_id      INTEGER NOT NULL,
                market       TEXT NOT NULL,
                agent        TEXT NOT NULL,
                symbol       TEXT,
                last_scan_at TEXT NOT NULL,
                last_scan_source TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                PRIMARY KEY(user_id, market, agent)
            )
        """)
        if not agent_quota_exists:
            # The old counter was user-wide. It must not keep the whole account
            # paused after switching to per-agent quota.
            conn.execute(
                "UPDATE auto_scan_settings SET quota_resume=0, glm_calls_today=0, "
                "glm_calls_day=''"
            )
        # Columns for plan_id + price + Binance order ids of each order in the session.
        for col, definition in [
            ("plan_id", "TEXT"),
            ("signal_symbol", "TEXT"),  # original symbol from the analysis (e.g. ETHUSDT)
            ("exchange_symbol", "TEXT"),  # symbol used to call Binance
            ("entry_low", "REAL"),
            ("entry_high", "REAL"),
            ("sl", "REAL"),
            ("sl_original", "REAL"),
            ("tp1", "REAL"),
            # tp2 + tp2_algo_id: the 2-level take-profit plan and the 2nd algo/OCO order.
            ("tp2", "REAL"),
            ("entry_order_id", "TEXT"),
            ("tp_algo_id", "TEXT"),
            ("tp2_algo_id", "TEXT"),
            ("sl_algo_id", "TEXT"),
            ("sl2_algo_id", "TEXT"),
            ("tp_client_algo_id", "TEXT"),
            ("tp2_client_algo_id", "TEXT"),
            ("sl_client_algo_id", "TEXT"),
            ("sl2_client_algo_id", "TEXT"),
            ("qty", "TEXT"),
            ("leverage", "INTEGER"),
            ("tp1_share", "REAL"),
            ("agent", "TEXT"),
            # Single entry price (limit/fill), per-leg fill flags for the Mini App.
            ("entry_price", "REAL"),
            ("entry_filled", "INTEGER NOT NULL DEFAULT 0"),
            ("tp1_filled", "INTEGER NOT NULL DEFAULT 0"),
            ("tp2_filled", "INTEGER NOT NULL DEFAULT 0"),
            ("sl_filled", "INTEGER NOT NULL DEFAULT 0"),
            ("sl1_filled", "INTEGER NOT NULL DEFAULT 0"),
            ("sl2_filled", "INTEGER NOT NULL DEFAULT 0"),
            # Order status column: 0 = position still working, 1 = fully closed.
            ("completed", "INTEGER NOT NULL DEFAULT 0"),
            ("tp1_qty", "REAL"),
            ("tp2_qty", "REAL"),
            ("sl_after_tp1", "INTEGER NOT NULL DEFAULT 0"),
            ("order_status", "TEXT"),
            ("close_reason", "TEXT"),  # TP1, TP2, SL, UNKNOWN
            ("close_price", "REAL"),
            ("closed_at", "TEXT"),
            # Intent ledger fields for recovery
            ("intent_status", "TEXT"),  # preparing, entry_submitting, entry_unknown, entry_accepted, protection_submitting, placed, partially_filled, closed, canceled, expired, recovery_required, failed
            ("entry_new_client_order_id", "TEXT"),
            ("updated_at", "TEXT"),
            # Spot OCO specific fields
            ("list_client_order_id", "TEXT"),
            ("above_client_order_id", "TEXT"),
            ("below_client_order_id", "TEXT"),
            ("tp2_above_client_order_id", "TEXT"),
            ("tp2_below_client_order_id", "TEXT"),
            ("tp2_list_client_order_id", "TEXT"),
            ("executed_qty", "REAL"),
            ("fee_qty", "REAL"),
            ("fee_asset", "TEXT"),
            ("sellable_qty", "REAL"),
            ("session_id", "INTEGER"),
            ("realized_pnl", "REAL NOT NULL DEFAULT 0"),
            ("realized_commission", "REAL NOT NULL DEFAULT 0"),
            ("pnl_order_ids", "TEXT NOT NULL DEFAULT '[]'"),
            # Entry commission is kept separately because realized_pnl is the
            # exchange-realized exit P/L (already net of exit commission).
            ("entry_commission", "REAL NOT NULL DEFAULT 0"),
            ("fee_order_ids", "TEXT NOT NULL DEFAULT '[]'"),
            # ISOLATED margin already topped up INTO the position (reserve spent).
            # Read by core/analyze_capital.py: a FILLED + funded plan holds its whole
            # requirement, so it must never fall back to the "pending order" reserve
            # `required / 1.6` — that wrongly blocked the next agent's config while
            # the money was already inside the position (ToTo BTC filled+funded, BoBo
            # rejected with "60 USDT reserved").
            ("margin_funded", "INTEGER NOT NULL DEFAULT 0"),
            # REAL initial margin of the entry order = notional / max(1, leverage) = the
            # configured capital C, at EVERY leverage. Written at placement
            # (core/analyze_scan._auto_execute_plan), refreshed on fill from the real
            # position (trading/protection) and zeroed when the plan ends (cancel /
            # expire / close). Read by core/analyze_capital._capital_ledger_entry_margins:
            # it is what the exchange really locks for a resting entry, so it replaces the
            # `required / 1.6` approximation that was only exact at x20 (0 = unknown).
            ("entry_margin", "REAL NOT NULL DEFAULT 0"),
            # The capital REQUIREMENT of the plan AS COMPUTED AT ENTRY:
            # `required_balance_usdt(C, L, mode)` = `C × max(1, L × 5 %)` for Futures (= `C`
            # for Spot) — the same number the capital layer checks against the wallet.
            # Written ONCE at placement (`core/analyze_scan._auto_execute_plan`) and never
            # moved afterwards, so a later config edit (qty 100 → 200) can neither move the
            # target nor trigger another pump. Read by
            # `trading/protection._futures_topup_isolated_margin`: the isolated-margin top-up
            # pumps `margin_target − isolatedWallet` EXACTLY ONCE and then latches
            # `margin_funded=1` (owner's rule: `specifications/UD/margin_topup.md`).
            # `0` = unknown (row written before this column existed) → the top-up derives the
            # target from `qty`/`leverage` once and stores it here.
            ("margin_target", "REAL NOT NULL DEFAULT 0"),
            # Top-up RETRY state, per plan (trading/protection._set_plan_topup_state):
            # at most ONE `POST /fapi/v1/positionMargin` per plan per protection tick, then a
            # growing backoff — 30 s → 2 min → 10 min (cap). The old code retried 5× with
            # `time.sleep(2)` inside the 10 s protection loop and blocked EVERY user's
            # protection while one plan could not be funded.
            #   topup_attempts   — consecutive failed POSTs (0 = none / last one succeeded)
            #   topup_last_error — last failure text ('ambiguous: …' for a lost response)
            #   topup_next_at    — ISO instant before which the plan must NOT post again
            #                      ('' = no backoff). The position READ is never gated by it:
            #                      a wallet already at the target must still latch.
            ("topup_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("topup_last_error", "TEXT"),
            ("topup_next_at", "TEXT"),
            # C2 — the plan reviewer's verdict + the reason behind it, persisted next to the
            # money the plan committed: PASS / REJECT / ERROR (fail-closed) / OFF (reviewer
            # disabled). Written by core/analyze._auto_scan_futures at placement; a REJECTed
            # plan never gets a row at all (the slot is skipped and only `auto_scan_logs`
            # records it), so a ledger row that says REJECT/ERROR is an audit trail of the
            # reviewer having been overruled by nothing — it is simply what the reviewer said.
            ("reviewer_verdict", "TEXT"),
            ("reviewer_reason", "TEXT"),
        ]:
            try:
                conn.execute(f"ALTER TABLE auto_scan_signals ADD COLUMN {col} {definition}")
            except sqlite3.OperationalError:
                pass
        # No query filters on auto_scan_settings.enabled anymore (every query goes by user_id
        # or glm_calls_day) → drop the dead index.
        conn.execute("DROP INDEX IF EXISTS idx_auto_scan_settings_enabled")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auto_scan_signals_user_symbol_mode ON auto_scan_signals(user_id, symbol, mode, sent_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auto_scan_logs_user_id ON auto_scan_logs(user_id, id DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auto_scan_sessions_user_market ON auto_scan_sessions(user_id, market, started_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auto_scan_session_income_session ON auto_scan_session_income(session_id)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plan_close_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER,
                signal_id INTEGER NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                sent_at TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_plan_close_notifications_pending "
            "ON plan_close_notifications(user_id, sent_at, id)"
        )
        # MIRROR of `plan_close_notifications` for the OTHER plan messages (entry filled,
        # entry cancelled because a TP was hit before the fill). It is a separate table only
        # because the close queue encodes "one row per plan" (`signal_id ... UNIQUE`) while a
        # plan emits at least two different events over its life:
        #   `event_key` = `{signal_id}:{kind}` — the unique key that makes enqueueing
        #   idempotent across restarts / watcher+recovery races (INSERT OR IGNORE), exactly the
        #   role the `sent` marker plays for the close queue; `sent_at` is the sent marker.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plan_event_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER,
                signal_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                event_key TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                sent_at TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_plan_event_notifications_pending "
            "ON plan_event_notifications(user_id, sent_at, id)"
        )
        migrate_mode_values(conn)

        # Migration: old settings row → futures session (only migrate when the new table is empty; do not drop the old table).
        market_count = int(conn.execute("SELECT COUNT(*) FROM auto_scan_market_settings").fetchone()[0] or 0)
        if market_count == 0:
            legacy = conn.execute(
                "SELECT user_id, chat_id, enabled, symbols, night_resume FROM auto_scan_settings"
            ).fetchall()
            for user_id, chat_id, enabled, symbols_text, night_resume in legacy:
                first_symbol = (symbols_text or "").split(",")[0].strip()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO auto_scan_market_settings
                        (user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, updated_at)
                    VALUES (?, 'futures', ?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, chat_id, int(enabled or 0),
                     1 if (enabled or night_resume) else 0, first_symbol,
                     int(night_resume or 0), iso(utc_now())),
                )

        # Migration for installations that already had an enabled market row when
        # session history was introduced.  The status screen reads
        # auto_scan_market_settings, while auto_scan_sessions reads the session history;
        # without this backfill those two views disagree ("enabled" but "no session").
        # Use the setting's last update as the session start so existing signals can
        # be assigned to the session they actually belong to.
        active_market_rows = conn.execute(
            """
            SELECT user_id, market, chat_id, COALESCE(updated_at, ?)
            FROM auto_scan_market_settings
            WHERE enabled=1
            """,
            (iso(utc_now()),),
        ).fetchall()
        for user_id, market, chat_id, started_at in active_market_rows:
            active_session = _active_auto_scan_session_id(conn, int(user_id), str(market))
            if active_session is None:
                conn.execute(
                    """
                    INSERT INTO auto_scan_sessions
                        (user_id, market, chat_id, started_at, status)
                    VALUES (?, ?, ?, ?, 'active')
                    """,
                    (user_id, market, chat_id, started_at),
                )
                active_session = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

            # Signals written before the session row existed are still Auto Scan
            # signals (this table is not used by manual analysis). Attach only
            # orphaned rows for this user/market; never move rows from another
            # already-known session.
            conn.execute(
                """
                UPDATE auto_scan_signals
                SET session_id=?
                WHERE user_id=? AND mode=? AND session_id IS NULL
                """,
                (active_session, user_id, market),
            )

        # Keep a lightweight log over time; the UI still only shows the 5 most recent rows.
        log_cutoff = iso(utc_now() - timedelta(days=AUTOSCAN_LOG_RETENTION_DAYS))
        conn.execute("DELETE FROM auto_scan_logs WHERE scanned_at < ?", (log_cutoff,))
        # Clean up stale entry-cancellation rows produced by older recovery:
        # intent_status was already terminal but order_status was left 'placed'
        # and close_reason empty, making /history and ledger audits misleading.
        conn.execute(
            "UPDATE auto_scan_signals "
            "SET order_status='canceled', "
            "close_reason=COALESCE(close_reason, 'ENTRY_CANCELED'), updated_at=? "
            "WHERE intent_status='canceled' "
            "AND COALESCE(order_status,'')='placed' "
            "AND COALESCE(entry_filled,0)=0",
            (iso(utc_now()),),
        )
        # Policy: canceled protection legs are rebuilt, including plans that the
        # old code had parked as manual_canceled after all legs were deleted.
        conn.execute(
            "UPDATE auto_scan_signals SET intent_status='placed', order_status='placed', "
            "updated_at=? WHERE intent_status='manual_canceled' "
            "AND COALESCE(entry_filled,0)=1",
            (iso(utc_now()),),
        )
        conn.commit()
        # MiMi was renamed to ToTo. Preserve an existing agent config and any
        # open/historical plan attribution when upgrading an installation.
        try:
            old_exists = conn.execute(
                "SELECT 1 FROM miniapp_agent_settings "
                "WHERE market='futures' AND agent='MiMi'"
            ).fetchone()
            new_exists = conn.execute(
                "SELECT 1 FROM miniapp_agent_settings "
                "WHERE market='futures' AND agent='ToTo'"
            ).fetchone()
            if old_exists and not new_exists:
                conn.execute(
                    "UPDATE miniapp_agent_settings SET agent='ToTo' "
                    "WHERE market='futures' AND agent='MiMi'"
                )
            elif old_exists and new_exists:
                conn.execute(
                    "DELETE FROM miniapp_agent_settings "
                    "WHERE market='futures' AND agent='MiMi'"
                )
            conn.execute(
                "UPDATE auto_scan_signals SET agent='ToTo' "
                "WHERE mode='futures' AND agent='MiMi'"
            )
        except sqlite3.Error:
            pass
        try:
            stored = dict(conn.execute(
                "SELECT key, value FROM bot_settings "
                "WHERE key IN ('sleep_hour', 'wake_hour')"
            ))
            if "sleep_hour" in stored and "wake_hour" in stored:
                _apply_sleep_window(int(stored["sleep_hour"]), int(stored["wake_hour"]))
        except (sqlite3.Error, TypeError, ValueError):
            pass
    _auto_scan_db_initialized = True




def _apply_sleep_window(sleep_hour: int, wake_hour: int) -> None:
    global AUTOSCAN_SLEEP_HOUR_VN, AUTOSCAN_WAKE_HOUR_VN
    AUTOSCAN_SLEEP_HOUR_VN = int(sleep_hour)
    AUTOSCAN_WAKE_HOUR_VN = int(wake_hour)
    os.environ["AUTOSCAN_SLEEP_HOUR_VN"] = str(AUTOSCAN_SLEEP_HOUR_VN)
    os.environ["AUTOSCAN_WAKE_HOUR_VN"] = str(AUTOSCAN_WAKE_HOUR_VN)




def get_sleep_window_hours() -> tuple[int, int]:
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            stored = dict(conn.execute(
                "SELECT key, value FROM bot_settings "
                "WHERE key IN ('sleep_hour', 'wake_hour')"
            ))
        if "sleep_hour" in stored and "wake_hour" in stored:
            return int(stored["sleep_hour"]), int(stored["wake_hour"])
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return int(AUTOSCAN_SLEEP_HOUR_VN), int(AUTOSCAN_WAKE_HOUR_VN)




def get_agent_count() -> int:
    """How many agents the account may toggle on (Mini App "Enable agent")."""
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT value FROM bot_settings WHERE key='agent_count'"
            ).fetchone()
        if row:
            return max(1, min(MINIAPP_AGENT_COUNT_MAX, int(row[0])))
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return MINIAPP_AGENT_COUNT_MAX




def set_agent_count(count) -> int:
    try:
        count = int(count)
    except (TypeError, ValueError) as exc:
        raise ValueError("Số lượng agent phải là số từ 1 đến 5.") from exc
    if not (1 <= count <= MINIAPP_AGENT_COUNT_MAX):
        raise ValueError("Số lượng agent phải là số từ 1 đến 5.")
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO bot_settings(key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value=excluded.value,
                updated_at=excluded.updated_at
            """,
            ("agent_count", str(count), iso(utc_now())),
        )
        conn.commit()
    return count




AGENT_PLAN_TERMINAL_STATES = (
    "closed", "canceled", "expired", "failed", "manual_canceled", "signal_only",
    "user_controlled",
)




def _plan_is_bot_managed(user_id: int, mode: str, plan_id: str) -> bool:
    """False once the user unchecks the agent or the plan reaches another terminal state."""
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT order_status, intent_status FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? AND plan_id=? ORDER BY id DESC LIMIT 1",
                (user_id, mode, plan_id),
            ).fetchone()
    except sqlite3.Error:
        return False
    if not row:
        return False
    order_status = str(row[0] or "").lower()
    intent_status = str(row[1] or "").lower()
    return (order_status not in {"closed", "canceled", "expired", "failed",
                                 "manual_canceled", "user_controlled", "no_auto"}
            and intent_status not in AGENT_PLAN_TERMINAL_STATES)


def _plan_is_user_controlled(user_id: int, mode: str, plan_id: str) -> bool:
    """True when the user detached this plan (`user_controlled`) via Mini App agent turn-off."""
    if not plan_id:
        return False
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT order_status, intent_status FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? AND plan_id=? ORDER BY id DESC LIMIT 1",
                (user_id, mode, plan_id),
            ).fetchone()
    except sqlite3.Error:
        return False
    if not row:
        return False
    return (
        str(row[0] or "").strip().lower() == "user_controlled"
        or str(row[1] or "").strip().lower() == "user_controlled"
    )




def release_user_controlled_plans(
    user_id: int, market: str, symbols: list[str], *, source: str = "user",
) -> list[int]:
    """Detach open plans from the bot without touching exchange orders.

    Called only when the user unchecks an agent in the Mini App. The existing
    entry/TP/SL orders stay on Binance for the user to manage; no protection
    job or PNL updater may touch these rows afterwards.
    """
    if source != "user":
        print(
            f"[AGENT_RELEASE_BLOCKED] user={user_id} market={market} "
            f"source={source} — chỉ manual Mini App uncheck được release plan",
            flush=True,
        )
        return []
    clean = sorted({str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()})
    if not clean:
        return []
    init_auto_scan_db()
    marks = ",".join("?" for _ in clean)
    with sqlite3.connect(DB_PATH) as conn:
        # Also resolve agent names configured on `clean` so a plan opened under an earlier coin
        # by the same agent is detached when that agent is switched off.
        agent_rows = conn.execute(
            f"SELECT DISTINCT UPPER(TRIM(agent)) FROM miniapp_agent_settings "
            f"WHERE user_id=? AND LOWER(market)=LOWER(?) AND UPPER(symbol) IN ({marks}) "
            f"AND TRIM(COALESCE(agent,'')) <> ''",
            (user_id, market, *clean),
        ).fetchall()
        agent_names = [str(r[0]) for r in agent_rows if r and r[0]]
        agent_clause = ""
        agent_params: list[str] = []
        if agent_names:
            agent_marks = ",".join("?" for _ in agent_names)
            agent_clause = f" OR UPPER(TRIM(COALESCE(agent,''))) IN ({agent_marks})"
            agent_params = agent_names
        rows = conn.execute(
            f"SELECT id FROM auto_scan_signals "
            f"WHERE user_id=? AND mode=? "
            f"AND (UPPER(symbol) IN ({marks}) "
            f"     OR UPPER(COALESCE(exchange_symbol,'')) IN ({marks})"
            f"     {agent_clause}) "
            f"AND LOWER(COALESCE(order_status,'')) NOT IN "
            f"('closed','canceled','expired','failed','manual_canceled','user_controlled','no_auto','signal_only') "
            f"AND LOWER(COALESCE(intent_status,'')) NOT IN "
            f"('closed','canceled','expired','failed','manual_canceled','user_controlled','signal_only')",
            (user_id, market, *clean, *clean, *agent_params),
        ).fetchall()
        ids = [int(row[0]) for row in rows]
        if ids:
            now_str = iso(utc_now())
            id_marks = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE auto_scan_signals "
                f"SET order_status='user_controlled', intent_status='user_controlled', "
                f"updated_at=? WHERE id IN ({id_marks})",
                (now_str, *ids),
            )
            conn.execute(
                f"DELETE FROM plan_event_notifications "
                f"WHERE user_id=? AND sent_at IS NULL AND signal_id IN ({id_marks})",
                (user_id, *ids),
            )
            conn.execute(
                f"DELETE FROM plan_close_notifications "
                f"WHERE user_id=? AND sent_at IS NULL AND signal_id IN ({id_marks})",
                (user_id, *ids),
            )
            conn.commit()
    return ids




def _auto_scan_symbol_has_active_plan(user_id: int, mode: str, symbol: str) -> bool:
    """True while this coin still has a live plan → the agent must not re-scan."""
    marks = ",".join("?" for _ in AGENT_PLAN_TERMINAL_STATES)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                f"SELECT 1 FROM auto_scan_signals "
                f"WHERE user_id=? AND mode=? AND UPPER(symbol)=? "
                f"AND COALESCE(order_status,'') <> 'no_auto' "
                f"AND COALESCE(order_status,'') NOT IN "
                f"('closed','canceled','expired','failed','manual_canceled','user_controlled') "
                f"AND (intent_status IS NULL OR intent_status NOT IN ({marks})) "
                f"ORDER BY id DESC LIMIT 1",
                (user_id, mode, str(symbol or "").upper(), *AGENT_PLAN_TERMINAL_STATES),
            ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None




def _auto_scan_agent_has_active_plan(user_id: int, mode: str, agent: str) -> bool:
    """True while this AGENT still has a live plan, even if its configured coin changed."""
    agent = str(agent or "").strip()
    if not agent:
        return False
    marks = ",".join("?" for _ in AGENT_PLAN_TERMINAL_STATES)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                f"SELECT 1 FROM auto_scan_signals "
                f"WHERE user_id=? AND mode=? AND agent=? "
                f"AND COALESCE(order_status,'') <> 'no_auto' "
                f"AND COALESCE(order_status,'') NOT IN "
                f"('closed','canceled','expired','failed','manual_canceled','user_controlled') "
                f"AND (intent_status IS NULL OR intent_status NOT IN ({marks})) "
                f"ORDER BY id DESC LIMIT 1",
                (user_id, mode, agent, *AGENT_PLAN_TERMINAL_STATES),
            ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None




def get_active_agent_plan_snapshot(
    user_id: int, mode: str, agent: str, symbol: str | None = None,
) -> dict | None:
    """Snapshot of the plan an agent is currently holding (None if free)."""
    marks = ",".join("?" for _ in AGENT_PLAN_TERMINAL_STATES)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                f"SELECT plan_id, symbol, tp1_share, qty, leverage, "
                f"intent_status, order_status, entry_price "
                f"FROM auto_scan_signals "
                f"WHERE user_id=? AND mode=? AND COALESCE(order_status,'') <> 'no_auto' "
                f"AND COALESCE(order_status,'') NOT IN "
                f"('closed','canceled','expired','failed','manual_canceled','user_controlled') "
                f"AND (intent_status IS NULL OR intent_status NOT IN ({marks})) "
                f"AND (agent=? OR (agent IS NULL AND UPPER(symbol)=?)) "
                f"ORDER BY id DESC LIMIT 1",
                (user_id, mode, *AGENT_PLAN_TERMINAL_STATES,
                 str(agent or ""), str(symbol or "").upper()),
            ).fetchone()
    except sqlite3.Error:
        return None
    return dict(row) if row else None




def next_session_plan_id(user_id: int, market: str, symbol: str) -> str:
    """futu-eth-77-1, futu-eth-77-2, ... — globally unique, counted per session (off wipes the data so it resets itself).

    Two differences from the old form (futu-eth-1):
    1. user_id is in the id → two users scanning the same symbol no longer share a plan_id (before, both
       produced 'futu-eth-1', so a single unscoped UPDATE was enough for this user's ledger
       to be overwritten into the other user's).
    2. The sequence number is MAX(suffix) + 1 instead of COUNT(*)+1: the executor may bump plan_id when
       the clientOrderId collides (futu-eth-77-1 → futu-eth-77-2) and write it back to the DB. COUNT does not
       increase, so the next generation still returns the id just bumped → collides again immediately.
    """
    init_auto_scan_db()
    prefix = "futu" if market == "futures" else "spot"
    short = symbol[:-len(BINANCE_QUOTE_ASSET)] if symbol.endswith(BINANCE_QUOTE_ASSET) else symbol
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT plan_id FROM auto_scan_signals WHERE user_id=? AND mode=? AND symbol=?",
            (user_id, market, symbol),
        ).fetchall()
    max_n = 0
    for (plan_id,) in rows:
        tail = str(plan_id or "").rpartition("-")[2]
        if tail.isdigit():
            max_n = max(max_n, int(tail))
    return f"{prefix}-{short.lower()}-{user_id}-{max_n + 1}"




def _record_auto_scan_signal(
    user_id: int, chat_id: int, symbol: str, mode: str, direction: str,
    confidence: int | None, prediction_id: int | None, plan_id: str | None = None,
    order_status: str = "pending",
    entry_low: float | None = None, entry_high: float | None = None,
    sl: float | None = None, sl_original: float | None = None,
    tp1: float | None = None, tp2: float | None = None,
    tp1_share: float | None = None,
    signal_symbol: str | None = None,
    exchange_symbol: str | None = None,
    intent_status: str | None = None,
    entry_new_client_order_id: str | None = None,
    list_client_order_id: str | None = None,
    tp2_list_client_order_id: str | None = None,
    above_client_order_id: str | None = None,
    below_client_order_id: str | None = None,
    tp2_above_client_order_id: str | None = None,
    tp2_below_client_order_id: str | None = None,
    executed_qty: float | None = None,
    fee_qty: float | None = None,
    fee_asset: str | None = None,
    sellable_qty: float | None = None,
    agent: str | None = None,
) -> None:
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        session_id = _active_auto_scan_session_id(conn, user_id, mode)
        # UPSERT by (user_id, mode, plan_id): `_auto_execute_plan` has already created the intent row
        # BEFORE placing the order. A plain INSERT would leave 2 rows for 1 plan → the log/PnL
        # shows duplicates, delete_session_signals counts double, and 1 row stays 'preparing' with no id forever.
        cur = conn.execute(
            """
            UPDATE auto_scan_signals
            SET chat_id=COALESCE(?, chat_id), symbol=COALESCE(?, symbol),
                direction=COALESCE(?, direction), confidence=?, sent_at=?,
                prediction_id=?, plan_id=?, order_status=?,
                entry_low=COALESCE(?, entry_low), entry_high=COALESCE(?, entry_high),
                sl=?, sl_original=COALESCE(?, sl_original),
                tp1=?, tp2=?, tp1_share=COALESCE(?, tp1_share),
                signal_symbol=COALESCE(signal_symbol, ?),
                exchange_symbol=COALESCE(?, exchange_symbol),
                agent=COALESCE(?, agent),
                intent_status=COALESCE(?, intent_status),
                entry_new_client_order_id=COALESCE(?, entry_new_client_order_id),
                list_client_order_id=COALESCE(?, list_client_order_id),
                tp2_list_client_order_id=COALESCE(?, tp2_list_client_order_id),
                above_client_order_id=COALESCE(?, above_client_order_id),
                below_client_order_id=COALESCE(?, below_client_order_id),
                tp2_above_client_order_id=COALESCE(?, tp2_above_client_order_id),
                tp2_below_client_order_id=COALESCE(?, tp2_below_client_order_id),
                executed_qty=?, fee_qty=?, fee_asset=?, sellable_qty=?,
                session_id=COALESCE(session_id, ?)
            WHERE user_id=? AND mode=? AND plan_id=?
            """,
            (chat_id, symbol, direction, confidence, iso(utc_now()),
             prediction_id, plan_id, order_status, entry_low, entry_high,
             sl, sl_original, tp1, tp2, tp1_share, signal_symbol, exchange_symbol, agent, intent_status,
             entry_new_client_order_id, list_client_order_id, tp2_list_client_order_id,
             above_client_order_id, below_client_order_id,
             tp2_above_client_order_id, tp2_below_client_order_id,
             executed_qty, fee_qty, fee_asset, sellable_qty, session_id,
             user_id, mode, plan_id),
        )
        if cur.rowcount == 0:
            conn.execute(
                """
                INSERT INTO auto_scan_signals
                    (user_id, chat_id, symbol, mode, direction, confidence, sent_at, prediction_id,
                     plan_id, order_status, entry_low, entry_high, sl, sl_original, tp1, tp2, tp1_share,
                     signal_symbol, exchange_symbol, agent, intent_status, entry_new_client_order_id,
                     list_client_order_id, tp2_list_client_order_id,
                     above_client_order_id, below_client_order_id,
                     tp2_above_client_order_id, tp2_below_client_order_id,
                     executed_qty, fee_qty, fee_asset, sellable_qty, session_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, chat_id, symbol, mode, direction, confidence, iso(utc_now()),
                 prediction_id, plan_id, order_status, entry_low, entry_high, sl, sl_original, tp1, tp2, tp1_share,
                 signal_symbol, exchange_symbol, agent, intent_status, entry_new_client_order_id,
                 list_client_order_id, tp2_list_client_order_id,
                 above_client_order_id, below_client_order_id,
                 tp2_above_client_order_id, tp2_below_client_order_id,
                 executed_qty, fee_qty, fee_asset, sellable_qty, session_id),
            )
        conn.commit()




def _rollback_auto_scan_signal(prediction_id: int | None) -> None:
    """Undo the auto_scan_signals row when Telegram send ultimately fails, so the signal-history
    log doesn't record a signal the user never actually saw. The prediction itself stays in
    the predictions table.

    Do NOT delete any row whose order was placed (order_status='placed'): that row is the only record of the
    entry/TP/SL orderIds on the exchange. Delete it and the key-removal flow and the P/L reports have no
    way to find the orders again — a position left ownerless. That row is changed to 'send_failed' so it
    still shows in the log but is known not to have reached the user.
    """
    if prediction_id is None:
        return
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        # DELETE first, change the status AFTER. Reversed, the row just changed to 'send_failed'
        # would immediately match DELETE WHERE order_status<>'placed' and be deleted.
        conn.execute(
            "DELETE FROM auto_scan_signals "
            "WHERE prediction_id=? AND COALESCE(order_status,'') NOT IN ('placed','send_failed')",
            (prediction_id,),
        )
        conn.execute(
            """
            UPDATE auto_scan_signals
            SET order_status='send_failed'
            WHERE prediction_id=? AND order_status='placed'
            """,
            (prediction_id,),
        )
        conn.commit()




def _upsert_intent(
    user_id: int,
    mode: str,
    signal_symbol: str,
    exchange_symbol: str,
    direction: str,
    plan_id: str,
    entry_new_client_order_id: str,
    tp_client_algo_id: str | None,
    tp2_client_algo_id: str | None,
    sl_client_algo_id: str | None,
    qty: float,
    entry_price: float,
    tp1: float,
    tp2: float | None,
    sl: float,
    intent_status: str,
    sl_original: float | None = None,
    sl2_client_algo_id: str | None = None,
    list_client_order_id: str | None = None,
    tp2_list_client_order_id: str | None = None,
    above_client_order_id: str | None = None,
    below_client_order_id: str | None = None,
    tp2_above_client_order_id: str | None = None,
    tp2_below_client_order_id: str | None = None,
    executed_qty: float | None = None,
    fee_qty: float | None = None,
    fee_asset: str | None = None,
    sellable_qty: float | None = None,
    agent: str | None = None,
    entry_margin: float | None = None,
    margin_target: float | None = None,
    leverage: int | None = None,
) -> None:
    """Record or update intent ledger for order placement recovery.

    Uses plan_id + user_id + mode as logical key (no unique constraint in DB yet).
    Covers both markets: futures uses tp_client_algo_id/sl_client_algo_id, while spot
    instead uses list_client_order_id / above_client_order_id / below_client_order_id.

    `tp2_list_client_order_id` is written ahead of time (not only once OCO-B is created) so recovery
    can find OCO-B again by listClientOrderId when the DB has not stored orderListId yet.

    `entry_margin` = the REAL initial margin of the entry order (`notional / max(1, leverage)`,
    i.e. the configured capital) — the amount the exchange locks for a resting entry, at every
    leverage. ``None`` (older callers) keeps the stored value; the capital layer reads the
    column as the primary source for its "already held" reserve.

    `margin_target` = the capital REQUIREMENT of the plan at entry
    (``required_balance_usdt(entry_margin, leverage, mode)`` = ``C × max(1, L ×
    FUTURES_BALANCE_RISK_PCT)`` for
    Futures, ``C`` for Spot). It is written **once** — the UPDATE keeps the FIRST positive value
    (`CASE WHEN COALESCE(margin_target,0)>0 THEN margin_target ELSE …`), so a retried placement,
    a later recovery write or a config edit after funding can never move the target the
    isolated-margin top-up pumps to (`trading/protection._futures_topup_isolated_margin`).

    `leverage` = the leverage the plan was PLACED with ("entry leverage"). Persisted here so
    the isolated-margin top-up can derive a missing `margin_target` from the LEDGER instead of
    the CURRENT agent config: a legacy row (``qty`` = notional 2000, ``leverage`` = NULL) used to
    be re-derived with the config's x5 → target 400 for a 160 plan. Also written **once**
    (``CASE WHEN COALESCE(leverage,0)>0 THEN leverage ELSE …``); ``0`` = unknown (rows written
    before this parameter existed), and an unknown entry leverage makes the top-up refuse to
    invent a target.
    """
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        existing_uc = conn.execute(
            "SELECT 1 FROM auto_scan_signals "
            "WHERE user_id=? AND mode=? AND plan_id=? "
            "AND (LOWER(COALESCE(intent_status,''))='user_controlled' "
            "     OR LOWER(COALESCE(order_status,''))='user_controlled') LIMIT 1",
            (user_id, mode, plan_id),
        ).fetchone()
        if existing_uc:
            return
        session_id = _active_auto_scan_session_id(conn, user_id, mode)
        # Try to update existing row first
        cur = conn.execute(
            """
            UPDATE auto_scan_signals
            SET intent_status=?, agent=COALESCE(?, agent), signal_symbol=?, exchange_symbol=?,
                entry_new_client_order_id=?, tp_client_algo_id=?,
                tp2_client_algo_id=?, sl_client_algo_id=?, sl2_client_algo_id=?,
                list_client_order_id=?, tp2_list_client_order_id=?,
                above_client_order_id=?, below_client_order_id=?,
                tp2_above_client_order_id=?, tp2_below_client_order_id=?,
                executed_qty=?, fee_qty=?, fee_asset=?, sellable_qty=?, session_id=COALESCE(session_id, ?),
                sl_original=COALESCE(?, sl_original),
                entry_margin=COALESCE(?, entry_margin),
                margin_target=CASE WHEN COALESCE(margin_target, 0) > 0 THEN margin_target
                                   ELSE COALESCE(?, 0) END,
                leverage=CASE WHEN COALESCE(leverage, 0) > 0 THEN leverage
                              ELSE COALESCE(?, 0) END,
                updated_at=?
            WHERE user_id=? AND mode=? AND plan_id=?
              AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'
              AND LOWER(COALESCE(order_status,'')) <> 'user_controlled'
            """,
            (intent_status, agent, signal_symbol, exchange_symbol,
             entry_new_client_order_id, tp_client_algo_id,
             tp2_client_algo_id, sl_client_algo_id, sl2_client_algo_id,
             list_client_order_id, tp2_list_client_order_id,
             above_client_order_id, below_client_order_id,
             tp2_above_client_order_id, tp2_below_client_order_id,
             executed_qty, fee_qty, fee_asset, sellable_qty, session_id,
             sl_original, entry_margin, float(margin_target or 0.0),
             int(leverage or 0),
             iso(utc_now()), user_id, mode, plan_id),
        )
        if cur.rowcount == 0:
            # No existing row, insert new
            conn.execute(
                """
                INSERT INTO auto_scan_signals
                    (user_id, chat_id, symbol, mode, direction, confidence, sent_at, prediction_id,
                     plan_id, order_status, entry_low, entry_high, sl, tp1, tp2,
                     signal_symbol, exchange_symbol, agent, intent_status, entry_new_client_order_id,
                     tp_client_algo_id, tp2_client_algo_id, sl_client_algo_id, sl2_client_algo_id,
                     list_client_order_id, tp2_list_client_order_id,
                     above_client_order_id, below_client_order_id,
                     tp2_above_client_order_id, tp2_below_client_order_id,
                     executed_qty, fee_qty, fee_asset, sellable_qty, session_id, sl_original,
                     entry_margin, margin_target, leverage, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                 (user_id, 0, signal_symbol, mode, direction, 0, iso(utc_now()), None,
                  plan_id, "preparing", None, None, sl, tp1, tp2,
                  signal_symbol, exchange_symbol, agent, intent_status, entry_new_client_order_id,
                  tp_client_algo_id, tp2_client_algo_id, sl_client_algo_id, sl2_client_algo_id,
                  list_client_order_id, tp2_list_client_order_id,
                  above_client_order_id, below_client_order_id,
                  tp2_above_client_order_id, tp2_below_client_order_id,
                  executed_qty, fee_qty, fee_asset, sellable_qty, session_id, sl_original,
                  # INSERT cannot use COALESCE: `None` (a caller that does not know the
                  # margin) is stored as 0 = "unknown", never NULL (NOT NULL column).
                  float(entry_margin or 0.0), float(margin_target or 0.0),
                  int(leverage or 0), iso(utc_now())),
            )
        conn.commit()




def mark_futures_protection_pending(plan_id: str, note: str,
                                    entry_client_order_ids: tuple[str, ...] | list[str] = ()) -> int:
    """Persist "entry state UNKNOWN → protection still pending" for one futures plan.

    Money-critical: when the executor cannot read the entry order NOR the position it must
    not cancel the entry and must not pretend the plan finished. It writes this marker so the
    periodic protection loop (``ensure_futures_recovery`` → ``recover_intent_ledger``) re-reads
    the order + position every cycle and attaches TP/SL the moment a position shows up.

    - ``intent_status='entry_unknown'``: a LIVE state — ``recover_intent_ledger`` picks it up
      (it is not in any terminal list) and ``_CAPITAL_LIVE_INTENT_STATUSES`` keeps the symbol's
      capital committed, so nothing frees the reserve as if the plan were flat;
    - ``order_status='placed'``: the entry order really was placed; the TTL / entry watchers
      keep tracking it;
    - ``close_reason`` carries ``note`` (which names the entry clientOrderId) until the real
      close reason overwrites it.

    Never writes a terminal state. Returns the number of updated rows (0 = no ledger row yet).
    """
    clean_plan = str(plan_id or "").strip()
    if not clean_plan:
        return 0
    coids = tuple(dict.fromkeys(
        [str(coid) for coid in entry_client_order_ids if coid] + [f"{clean_plan}-e"]))
    marks = ",".join("?" for _ in coids)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "UPDATE auto_scan_signals "
                "SET intent_status='entry_unknown', order_status='placed', "
                "close_reason=?, updated_at=? "
                f"WHERE mode='futures' AND entry_new_client_order_id IN ({marks})",
                (str(note or ""), iso(utc_now()), *coids),
            )
            conn.commit()
            return int(cur.rowcount or 0)
    except sqlite3.Error as exc:
        print(f"[PROTECTION_UNKNOWN] plan={clean_plan} không ghi được marker: {exc}", flush=True)
        return 0

