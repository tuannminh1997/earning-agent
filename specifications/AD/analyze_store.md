# AD — `core/analyze_store.py`

## Purpose
Schema owner + persistence layer for predictions and Auto Scan state (single SQLite file,
`DB_PATH`, default `bot.db`). Also holds the intent ledger (`auto_scan_signals`) that every
protection/recovery/PnL module reads and writes.

## Public API / entry points
* Bootstrap: `init_prediction_db()`, `init_auto_scan_db()` (idempotent, guarded by
  `_auto_scan_db_initialized`), `_ensure_v50_tables()`.
* Snapshots: `_save_analysis_snapshot(**kwargs)` (stores prompt/response snapshots and delegates to
  `storage.evaluation_store.save_evaluation_case`).
* Settings: `get_sleep_window_hours` / `_apply_sleep_window`,
  `get_agent_count` / `set_agent_count`.
* Ledger: `_upsert_intent(...)`, `_record_auto_scan_signal(...)`, `_rollback_auto_scan_signal`,
  `mark_futures_protection_pending(plan_id, note, entry_client_order_ids=())`,
  `next_session_plan_id`.
* Queries: `_plan_is_bot_managed`, `_plan_is_user_controlled`, `release_user_controlled_plans`
  (detaches every non-terminal `order_status` / `intent_status` row matching `symbol`,
  `exchange_symbol` or `agent` to `order_status='user_controlled'` and
  `intent_status='user_controlled'`, and deletes unsent `plan_event_notifications` /
  `plan_close_notifications` for those `signal_id`s),
  `_auto_scan_symbol_has_active_plan`, `_auto_scan_agent_has_active_plan`,
  `get_active_agent_plan_snapshot`, `AGENT_PLAN_TERMINAL_STATES`.

## Tables created / migrated
`predictions`, `analysis_snapshots`, `auto_scan_settings`, `bot_settings`,
`auto_scan_market_settings`, `auto_scan_signals` (intent ledger: plan ids, client ids,
`intent_status`, filled flags, realized PnL, fee ids, capital columns, reviewer verdict/reason),
`auto_scan_logs`, `plan_invalidation_skips` (E1 placement-invalidation audit),
`auto_scan_state`, `auto_scan_sessions`, `auto_scan_session_income` (unique on
`session_id+income_type+tran_id`), `miniapp_agent_settings` (incl. `mode`), `agent_state_audit`,
`auto_scan_agent_quota`, `agent_scan_state`, `plan_close_notifications`, and
`plan_event_notifications` (`entry_filled` / `entry_cancelled` queue).

### Key `auto_scan_signals` columns for capital, top-up & reviewer audit
All are additive `ALTER TABLE ... ADD COLUMN` migrations in `init_auto_scan_db()`:

| column | written by | read by |
|---|---|---|
| `margin_funded` (`INTEGER NOT NULL DEFAULT 0`) | `trading/protection._mark_margin_funded` — latch after the ONE isolated-margin pump (or when measured hold already ≥ target); cleared only on definitive rejection or when position is gone | `core/analyze_capital._capital_ledger_fill_states`, `trading/protection._futures_topup_isolated_margin` |
| `entry_margin` (`REAL NOT NULL DEFAULT 0`) | `core/analyze_scan._auto_execute_plan` at placement (`notional / max(1, leverage) = C`); refreshed on fill by `trading/protection._set_plan_entry_margin`; zeroed on cancel/expire/close | `core/analyze_capital._capital_ledger_entry_margins` |
| `margin_target` (`REAL NOT NULL DEFAULT 0`) | `core/analyze_scan._auto_execute_plan` at placement (`C × max(1, L × 5 %)`), write-once (or lowered once on partial fill via `allow_lower=True`) | `trading/protection._futures_topup_isolated_margin` |
| `leverage` (`INTEGER`) | `core/analyze_scan._auto_execute_plan` at placement, write-once entry leverage | `trading/protection._futures_topup_isolated_margin`, `api/readers._read_pnl_detail` (`avg_leverage`) |
| `topup_attempts`, `topup_last_error`, `topup_next_at` | `trading/protection._set_plan_topup_state` | `trading/protection._futures_topup_isolated_margin` |
| `reviewer_verdict`, `reviewer_reason` | `trading/recovery._update_signal_fields` (`PASS` / `REJECT` / `ERROR` / `OFF` + ≤240-char reason) | audit / inspection |

## Inputs / outputs
Plain ids/dicts in, rows/dicts out; no direct exchange access. `_upsert_intent` is an UPSERT keyed
on `(user_id, mode, plan_id)` preserving existing `entry_margin` when omitted and preserving the
first positive `margin_target` and `leverage`.

## Data / state it owns
All Auto Scan persistence plus module globals `AUTOSCAN_SLEEP_HOUR_VN` / `AUTOSCAN_WAKE_HOUR_VN`
and `_auto_scan_db_initialized`.

## Dependencies
* **Depends on**: `core.analyze_config` (`DB_PATH`), `core.analyze_utils`,
  `core.analyze_prompts`, `storage.evaluation_store`, `storage.mode_migration`,
  `trading.autoscan`, `trading.engine_plan`.
* **Depended on by**: `core/analyze*.py`, `trading/*`, `execution/orders.py`, `api/readers.py`,
  `api/server.py`.

## Failure modes
* Schema initialization is memoised and idempotent; `ALTER TABLE ... ADD COLUMN` migrations swallow
  duplicate-column `OperationalError`s and never drop user tables.
* `mark_futures_protection_pending` safely parks unreadable-entry Futures orders as
  `intent_status='entry_unknown'` so the periodic recovery loop owns them.
