# AD — `scheduler/symbol_control.py`

## Purpose
Registers every background job on the Telegram `Application`'s `JobQueue`. No chat handlers —
in the Mini App era the engine runs silently while chat input is dropped.

## Public API / entry points
* `register_symbol_jobs(app)` — wires all **7** repeating background jobs.
* `init_symbol_db()` — kept for import compatibility (no-op).
* Scheduled jobs:
  1. `job_check_predictions` — every **1800 s** (first at 300 s): scores due predictions and runs
     Spot protection, Spot recovery, Futures recovery, TP-passed entry cleanup, Futures/Spot TTL
     cleanup, Futures orphan protection, and evaluation cleanup + tracking.
  2. `job_futures_protection` — every `FUTURES_PROTECTION_POLL_SECONDS` (default **10 s**, first
     5 s): runs `cancel_waiting_entries_hit_tp`, `ensure_futures_recovery`,
     `ensure_no_futures_orphan_protection`, `reconcile_margin_funded_flags`,
     `ensure_spot_protection`, and `ensure_spot_recovery`.
  3. `job_refresh_futures_pnl` — every **60 s** (first 20 s): `refresh_auto_scan_futures_pnl`.
  4. `job_plan_close_notifications` — every **60 s** (first 25 s): drains
     `plan_close_notifications` via `_send_pending_plan_close_notifications`.
  5. `job_plan_entry_notifications` — every **60 s** (first 30 s): drains
     `plan_event_notifications` (`entry_filled` / `entry_cancelled`) via
     `_send_pending_plan_event_notifications`, isolated from the close queue so PnL wait windows
     never delay entry notifications.
  6. `job_auto_scan` — every `AUTOSCAN_SCHEDULER_TICK_SECONDS` (≥30 s, default **60 s**, first
     10 s): `run_auto_scan_once` (no-op if the current candle slot was already claimed).
  7. `job_agent_guard` — every `AGENT_GUARD_INTERVAL_SECONDS` (≥30 s, default **60 s**, first
     20 s): `ensure_agent_intent_guard` when `AGENT_GUARD_ENABLED` is on.

## Inputs / outputs
`app` (`telegram.ext.Application`) → `None`. Each job logs concise summary/error lines.

## Data / state it owns
None directly; delegates all work to `core.analyze` and `storage.evaluation_store`.

## Dependencies
* **Depends on**: `asyncio`, `core.analyze`, `storage.evaluation_store`.
* **Depended on by**: `bot.py` (`register_symbol_jobs(app)`).

## Failure modes
* Every sub-stage of `job_check_predictions` and `job_futures_protection` is wrapped in its own
  `try/except`, so one exchange/DB failure never skips the remaining safety stages.
* Blocking exchange/DB work runs via `asyncio.to_thread` to keep the Telegram event loop responsive.
* Missing `JobQueue` logs a clear warning and allows the bot to boot without crashing.
* `misfire_grace_time` prevents duplicate job bursts after VPS stalls.
