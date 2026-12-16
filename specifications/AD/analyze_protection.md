# AD — `core/analyze_protection.py`

## Purpose
Keeps live positions **protected** and drains outbound Telegram plan notifications: ATR SL-buffer
wrappers (no-op while `SL_BUFFER_ENABLED=False`), Spot OCO attach after a fill, restart-safe Spot
recovery entry point, Spot/Futures flat-close watchers, and both the **plan-close** and
**plan-event** (entry filled / entry cancelled) notification queues. Also zeroes `entry_margin` on
`ENTRY_CANCELED` so cancelled Spot entries stop reserving capital.

## Public API / entry points
| Symbol | Role |
|---|---|
| `_apply_futures_sl_buffer(plan, atr_pct=None)` / `_futures_sl_buffer_pct(atr_pct=None)` / `_futures_atr14_pct(timeframe_data)` | Futures SL-buffer wrappers around `trading.plan_gates` (no-op while `SL_BUFFER_ENABLED` is `False`) |
| `_apply_spot_sl_buffer(plan, atr_pct=None, mode=None)` / `_spot_sl_buffer_pct(atr_pct=None, mode=None)` | mode-aware Spot SL-buffer wrappers around `trading.plan_gates` (no-op while `SL_BUFFER_ENABLED` is `False`) |
| `_reviewer_finished_at(review)` | reviewer completion timestamp helper |
| `ensure_spot_protection(user_id=None)` | serialized Spot OCO reconciler/attacher; classifies external coin disappearance via `resolve_spot_flat_close` |
| `ensure_spot_recovery(user_id=None)` | serialized Spot intent-ledger recovery (`_run_intent_recovery(..., recover_spot_intent_ledger)`) |
| `_watch_spot_fill_and_protect(...)` | background poller attaching Spot OCO as soon as a LIMIT BUY fills |
| `_watch_futures_close_and_cleanup(...)` | background poller closing the ledger and cancelling sibling algos when a Futures position exits |
| `_send_pending_plan_close_notifications(bot)` / `_drain_plan_close_notifications(bot)` | drains `plan_close_notifications` (`PLAN_CLOSE_DEADLINE_SECONDS` wait window for realized PnL) |
| `_queue_entry_filled_notification(...)` / `_send_pending_plan_event_notifications(bot)` / `_drain_plan_event_notifications(bot)` | enqueues and drains `plan_event_notifications` (`entry_filled` / `entry_cancelled`) |

## Spot single-TP protection + flat-close classification
* `ensure_spot_protection` checks only the expected legs (`expect_tp1 = (tp2 is None or tp1_share > 0)`,
  `expect_tp2 = (tp2 is not None and tp1_share < 1)`), so a single-TP plan (`tp1_share` `1.0` or `0.0`)
  never rebuilds the unused leg.
* When `spot_pending_state` reports a FILLED leg, PnL is recorded and `_mark_signal_closed` stores
  `filled_price`.
* When protection is missing and `attach_spot_oco` raises `-4164` with
  `spot_base_availability.free < min_qty`, `resolve_spot_flat_close` classifies the external sell
  (`TP1`/`TP2`/`SL`, `ORPHAN_TP`/`ORPHAN_SL`, or `MANUAL`), records PnL + `close_price`, and closes
  the ledger.

## Inputs / outputs
* `ensure_spot_protection` returns `{candidates, protected, waiting, failed, settled}` (or
  `{users: 0, ..., skipped: "spot safety already running"}` when locked).
* `ensure_spot_recovery` returns `{users, recovered}` from `_run_intent_recovery`.
* Notification drainers return the number of messages sent (`int`).

## Data / state it owns
Mutates `auto_scan_signals`, `plan_close_notifications`, and `plan_event_notifications`. Holds
`_SPOT_SAFETY_LOCK`, `_PLAN_CLOSE_DRAIN_LOCK`, and `_PLAN_EVENT_DRAIN_LOCK`.

## Dependencies
* **Depends on**: `trading.plan_gates`, `execution.executor` (`spot_pending_state`,
  `spot_cancel_oco`, `attach_spot_oco`, `spot_base_availability`, `spot_order_state`,
  `cancel_spot_entry_remainder`, `spot_fill_fees`), `trading.pnl` (`resolve_futures_flat_close`,
  `resolve_spot_flat_close`, `_record_spot_realized_pnl_retry`), `trading.protection`
  (`cancel_stale_spot_ocos`), `trading.recovery` (`enqueue_plan_event_notification`,
  `pending_plan_*`, `mark_plan_*_sent`, `recover_spot_intent_ledger`, `_run_intent_recovery`,
  `_mark_signal_closed`), `scheduler.miniapp_telegram`, `core.analyze_config`, `core.analyze_store`,
  `credentials.auth`, `credentials.key_store`.
* **Depended on by**: `scheduler/symbol_control.py` (`job_check_predictions`,
  `job_futures_protection`, `job_plan_close_notifications`, `job_plan_entry_notifications`),
  `core/analyze.py`, `trading/recovery.py`.

## Failure modes
* Always queries the exchange (`spot_pending_state`), never trusting the DB column alone; network
  errors on status reads are treated as `"alive"` so OCOs are never duplicated.
* Concurrent Spot safety runs are skipped via non-blocking `_SPOT_SAFETY_LOCK`.
* Close and entry-event notification drains run under independent locks so a close waiting on its
  PnL observation window never delays an entry-filled notification.
