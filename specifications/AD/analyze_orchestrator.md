# AD — `core/analyze.py` (Auto Scan orchestrator, Futures intent recovery & module facade)

## Purpose
Owns the end-to-end Auto Scan cycle (`run_auto_scan_once` / `_run_auto_scan_cycle` /
`auto_scan_symbol_for_user` / `_auto_scan_futures`), pre- and post-LLM balance/position/invalidation
guards, the Futures crash/restart intent recovery state machine (`recover_intent_ledger`), fast
Futures entry-fill watching (`_watch_futures_entry_and_protect`), single-leg repair for
user-cancelled Futures protection (`_repair_cancelled_futures_leg`), and the compatibility facade
re-exporting symbols from `core/analyze_*.py`, `trading/*` and `storage/*`.

## Public API / entry points
| Symbol | Role |
|---|---|
| `run_auto_scan_once(bot=None, force=False)` | overlap-locked Auto Scan runner with 1-slot catch-up |
| `_run_auto_scan_cycle(bot=None, force=False)` | single candle-close slot execution across due users and symbols |
| `auto_scan_symbol_for_user(symbol, mode, user_id, chat_id, scan_slot=None)` | per-symbol Auto Scan pipeline (dispatches Futures to `_auto_scan_futures` and runs Spot directly) |
| `_auto_scan_futures(...)` | Futures Auto Scan pipeline: Planner → Reviewer → Validator/Repair → Gates → B3 wallet check → E1 live-tick invalidation → `_auto_execute_plan` → watchers |
| `recover_intent_ledger(user_id, keys, mode)` | Futures crash/restart intent recovery (`entry_submitting`, `entry_unknown`, `entry_accepted`, `placed`, `protection_submitting`, `recovery_required`) |
| `_autoscan_balance_preflight(user_id, mode, symbol)` | pre-Planner wallet + cross-agent capital reservation check |
| `_futures_plan_preflight(user_id, mode, symbol, sl_total_pct=None)` | B3 post-gate wallet check against `required_balance_usdt` (drops plan, never resizes) |
| `_autoscan_manual_position_conflict(user_id, mode, symbol)` | skips Futures Auto Scan (both before Planner and right before placement) when an open position or resting manual/`user_controlled` LIMIT/Algo order exists on the symbol |
| `_plan_invalidated_at_placement(direction, plan, live_price)` / `_live_price_at_placement(symbol, mode)` | E1 placement-time live-tick invalidation guard |
| `_evaluate_futures_plan_gates(...)` / `_evaluate_spot_plan_gates(...)` | wrappers around `trading.plan_gates` pre-placement gates |
| `_watch_futures_entry_and_protect(...)` | fast background poller attaching Futures TP/SL + margin top-up once a LIMIT entry fills |
| `_repair_cancelled_futures_leg(row, keys, role, old_algo_id)` | re-arms a single user-cancelled Futures TP/SL algo leg |
| `_AnalyzeEntryModule` / `__getattr__` | compatibility module class mirroring attribute monkeypatches onto split `core/analyze_*.py` modules |

## Inputs / outputs
Inputs: Telegram `bot` instance (optional), `user_id`, `chat_id`, `symbol`, `mode` (`futures` | `spot`),
`scan_slot`. Outputs: cycle summary dicts (`checked`, `sent`, `skipped_reasons`, `errors`) and
per-symbol result dicts (`send`, `order_status`, `plan_notification`, `prediction_id`, `reason`).

## Data / state it owns
In-memory `_PREFLIGHT_BALANCE` cache for B3 post-gate re-checks; coordinates writes to
`auto_scan_signals`, `auto_scan_logs`, `plan_invalidation_skips`, `predictions`,
`analysis_snapshots` and `evaluation_cases` through `core.analyze_store`, `trading.autoscan`,
`trading.lifecycle` and `trading.recovery`.

## Dependencies
* **Depends on**: `core.agent_mode`, `core.analyze_*`, `trading.autoscan`, `trading.engine_indicators`,
  `trading.engine_plan`, `trading.lifecycle`, `trading.market_data`, `trading.packet`,
  `trading.plan_gates`, `trading.plan_validator`, `trading.pnl`, `trading.protection`,
  `trading.recovery`, `execution.executor`, `credentials.auth`, `credentials.key_store`,
  `scheduler.miniapp_telegram`, `streams.*`.
* **Depended on by**: `bot.py`, `api/server.py`, `api/readers.py`, `scheduler/symbol_control.py`,
  `streams/*`, `credentials/auth.py` and the test suite.

## Failure modes
* Concurrent scan ticks cannot overlap (`_AUTO_SCAN_RUN_LOCK`) and duplicate slots are prevented by
  `claim_auto_scan_slot`.
* Any pre-placement refusal (preflight, manual position conflict, `NO_TRADE`, Reviewer `REJECT`/`ERROR`,
  validator failure, E1 invalidation, or `_auto_execute_plan` abort) is recorded in `auto_scan_logs`
  (plus `plan_invalidation_skips` for E1) and sends **no** Telegram message to the user.
* `recover_intent_ledger` treats unreadable exchange state as unknown (retries next tick) rather than
  assuming flat or cancelling blindly.
