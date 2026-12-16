# AD — `trading/recovery.py`

## Purpose
Restart-safe recovery, cleanup and notification queueing: rebuilds Spot/Futures intent state from
the exchange, manages session signals, enqueues and refreshes both **plan-close** and **plan-event**
(`entry_filled` / `entry_cancelled`) notifications, expires stale unfilled entries, cancels waiting
entries whose TP was already hit, and zeroes `entry_margin` on every statement that ends a plan.

## Public API / entry points
| Symbol | Role |
|---|---|
| `recover_spot_intent_ledger(user_id, keys)` | Spot crash/restart intent replay |
| `ensure_futures_recovery(user_id=None)` | serialized Futures recovery wrapper around `core/analyze.py::recover_intent_ledger` |
| `_run_intent_recovery` / `_run_intent_recovery_unlocked` | per-market `_RECOVERY_LOCKS`-serialized runner |
| `update_signal_orders(...)` / `_update_signal_fields(...)` | write exchange ids and lifecycle/reviewer fields back to `auto_scan_signals` |
| `delete_session_signals(user_id, market, keep_placed=False)` / `list_session_signals(user_id, market)` | session signal cleanup and listing |
| `_mark_signal_closed(signal_id, reason="UNKNOWN", ...)` | marks `order_status='closed'`, sets `completed`, `close_reason`, `close_price`, `closed_at`, zeroes `entry_margin=0`, and enqueues a close notification |
| `pending_plan_close_notifications` / `mark_plan_close_notification_sent` / `update_plan_close_notification_payload` / `_fresh_plan_close_payload` | `plan_close_notifications` queue helpers |
| `enqueue_plan_event_notification` / `pending_plan_event_notifications` / `mark_plan_event_notification_sent` | `plan_event_notifications` queue helpers (`entry_filled` / `entry_cancelled`, deduplicated per `(signal_id, kind)`) |
| `ensure_futures_entry_ttl_cleanup` / `ensure_spot_entry_ttl_cleanup` | TTL expiry for unfilled bot `{plan}-e` entries (excludes `user_controlled` and `sleep_overlap_ms`) |
| `cancel_waiting_entries_hit_tp(user_id=None)` | cancels unfilled resting entries once live price has already crossed the single chosen TP (`chosen_tp_price(tp1, tp2, tp1_share)`) and enqueues `entry_cancelled` |
| `_cleanup_futures_plan_algos` / `_mark_futures_plan_closing` | confirmed algo cleanup and `order_status='closing'` parking |

## Data / state it owns
`auto_scan_signals` lifecycle & `entry_margin` updates, `plan_close_notifications`, and
`plan_event_notifications`. Uses `_RECOVERY_LOCKS` from `core/analyze_tasks.py`.

## Dependencies
* **Depends on**: `execution.executor` / `execution.orders`, `trading.protection`, `trading.pnl`,
  `core.analyze_store`, `core.analyze_tasks`, `core.tp_labels`, `credentials.auth`,
  `credentials.key_store`.
* **Depended on by**: `scheduler/symbol_control.py`, `trading/protection.py`,
  `core/analyze_protection.py`, `core/analyze.py`.

## Failure modes
* Cancel/close is finalised only when exchange state is confirmed; otherwise the row is parked with
  `order_status='closing'` (`intent_status='recovery_required'`) and retried next tick.
* Unreadable entry state skips the row for the current tick (never assumed flat).
* Every cancel/expire/close update zeroes `entry_margin = 0` so ended plans never continue reserving
  capital in `core/analyze_capital.py`.
