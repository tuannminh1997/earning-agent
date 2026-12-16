# AD — `trading/lifecycle.py`

## Purpose
Prediction lifecycle persistence and scoring: save a prediction, find due rows, mark entry fills,
evaluate TP/SL from closed candles, record MAE/MFE excursion metrics and prune history.

## Public API / entry points
| Symbol | Role |
|---|---|
| `save_prediction(...)` | inserts a `PENDING_ENTRY` row with wait/hold budgets and prunes old rows |
| `get_due_predictions(force=False)` | fetches open rows with `next_check_at <= now` (or all open rows when forced, limit 200) |
| `get_result_check_interval(mode)` / `schedule_next_check(pid, mode)` / `mark_entry_filled(pid, entry_price, filled_at, mode)` | check interval lookup, rescheduling and entry-fill persistence |
| `evaluate_prediction_lifecycle(pred, candles, current_price)` | returns `{action: fill|close|reschedule|skip, result?, price?, reason}` |
| `_tp_sl_result(pred, candles)` | chronological per-candle TP/SL walk (`5m` Futures / `1h` Spot) |
| `update_prediction_result(...)` | writes final `result`, `hold_hours` and `rr_result` |
| `prune_prediction_history(user_id)` | keeps 10 visible + 5 hidden rows per user |
| `clear_prediction_history()` | wipes history tables while preserving whitelist and Auto Scan configuration |
| `_calculate_mae_mfe` / `_update_prediction_lifecycle_metrics` / `_row_to_pred` | excursion metrics and row mapper |

## Inputs / outputs
`pred` dict + candle `DataFrame` (`timestamp`, `close_time`, `high`, `low`, `close`). Results are
`WIN`, `LOSS`, `AMBIGUOUS`, `EXPIRED`, `NOT_FILLED`, `RUNNING`.

## Data / state it owns
`predictions` lifecycle columns (`result`, `entry_status`, `entry_price`, `entry_filled_at`,
`next_check_at`, `result_price`, `result_reason`, `trade_closed_at`, `hold_hours`, `rr_result`,
`lifecycle_status`, `mae`, `mfe`).

## Dependencies
* **Depends on**: `trading.engine_plan` (`_calc_rr`, `_entry_price`, `_entry_touched`,
  `_price_in_entry_range`, `_compat_lifecycle_status`), `core.analyze_config` (lazy),
  `core.analyze_utils`, `storage.evaluation_store` (`clear_evaluation_data`).
* **Depended on by**: `core/analyze_analysis.py`, `core/analyze.py`.

## Failure modes
* Only **closed** candles after signal creation and within `entry_wait_hours` are considered.
* TP and SL touched in the same candle → `AMBIGUOUS` (never guessed as `WIN`).
* Missing candles → `reschedule` (or `NOT_FILLED` once the entry deadline has passed).
