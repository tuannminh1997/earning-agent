# UD — entry fill detection

**AD refs**: [trading_lifecycle](../AD/trading_lifecycle.md), [analyze_scan](../AD/analyze_scan.md),
[trading_recovery](../AD/trading_recovery.md), [trading_protection](../AD/trading_protection.md)

## Purpose
Answer "did the entry fill, and if so at which price and when?" for two different consumers:
the prediction scorer (candles) and the live order ledger (exchange state).

## 1. Prediction side — `evaluate_prediction_lifecycle`
`trading/lifecycle.py`, pure function.

```
status == PENDING_ENTRY:
    deadline = created_at + entry_wait_hours (default 24h)
    if now <= deadline and entry_low <= current_price <= entry_high:
        -> action = "fill", price = _entry_price(direction, low, high, current_price)
    candles = candles[close_time <= deadline]  AND  timestamp >= created_at
    first candle with _entry_touched(direction, low, high, candle.high, candle.low) -> fill
        fill price = _entry_price(direction, low, high)      # LONG upper edge, SHORT lower edge
        then evaluate TP/SL on candles with close_time >= that candle
    now >= deadline and never touched -> close NOT_FILLED
    otherwise -> reschedule

status == ENTRY_FILLED:
    candles after entry_filled_at only; _tp_sl_result -> WIN / LOSS / AMBIGUOUS / RUNNING
    RUNNING and now >= entry_filled_at + max_hold_hours (default 72h) -> close EXPIRED
```

### Pre/postconditions
* Only **closed** candles are used (`timestamp` is the open time, filtered against `created_at`);
  a candle that was already running when the signal was created can never fill the entry.
* A candle after the entry deadline cannot fill the entry.
* Post: `action ∈ {fill, close, reschedule, skip}`; `close` always carries a `result`.

### Invariants
* Entry price is inside `[entry_low, entry_high]` by construction.
* TP+SL inside one candle → `AMBIGUOUS` (never scored as a win).
* `WIN` price is exactly `tp1`, `LOSS` price is exactly `sl`.

## 2. Live ledger side — futures
* Placement returns `entry_accepted` with `protection_pending=True`
  (`core/analyze_scan.py` final upsert); TP/SL are attached only after Binance confirms the fill
  (`defer_protection=True`, `execution/orders.py`).
* `ensure_futures_recovery` (`trading/recovery.py`) polls `futures_entry_state`; on
  `FILLED` it attaches protection, records the entry commission and starts the margin top-up.
* A partial fill cancels the remainder first (`cancel_futures_entry_remainder`) and protects the
  confirmed quantity; an unconfirmed cancel means **do not** attach to a quantity that may grow.
* `ALGO_UPDATE: TRIGGERED` is *not* treated as filled — the REST reconcile waits for `FINISHED`
  (`trading/protection.py`).

## 3. Live ledger side — spot
* `place_spot_plan(limit_entry=True)` returns `protection_pending=True` while the LIMIT BUY has
  `executedQty == 0`.
* `_watch_spot_fill_and_protect` (`core/analyze_protection.py`) and
  `ensure_spot_protection` ask the exchange (`spot_pending_state`,
  `spot_order_state`) — never the DB column — then attach the OCO.
* A partial fill cancels the rest before attaching, so the bought part cannot grow unprotected.

## Error behaviour
* Missing candles → `reschedule` (retry next tick); after the deadline → `NOT_FILLED`.
* Exchange read failure → the row is skipped for this tick and retried; never assumed filled or
  flat.
* `entry_filled_at` missing on an `ENTRY_FILLED` row → `reschedule` with
  "Thiếu entry_filled_at.".

## Tests
`tests/test_pipeline_mock.py` (fill/no-fill paths), `tests/test_protection_chaos.py`
(`test_futures_recovery_uses_executed_qty_when_position_risk_is_stale`),
`tests/test_spot_fill_watch.py`, `tests/test_spot_order_flow.py`.
