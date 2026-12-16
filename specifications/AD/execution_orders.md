# AD — `execution/orders.py`

## Purpose
Order placement, protection attachment and cancellation for both Futures and Spot. Shared names
(`ExecutorError`, `*_API_BASE`, `signed_request`, `_market_filters`, `_fmt`, `_floor_to`, ...) are
resolved lazily through `execution.executor` so test monkeypatches on `execution.executor` take
effect everywhere.

## Public API / entry points
| Symbol | Role |
|---|---|
| `place_plan(market, symbol, direction, entry_price, tp1, sl, qty, leverage, keys, plan_id, ...)` | final `verify_order_balance` guard, then dispatches to Futures or Spot |
| `place_futures_plan(...)` | rejects `|entry_price − sl| / entry_price > 4.5 %` (`FUTURES_MAX_SL_DISTANCE_PCT`), then places LIMIT GTC entry with optional deferred TP/SL (`defer_protection=True`) and cleanup on partial failure |
| `place_futures_protection(...)` / `place_futures_single_protection(...)` / `place_futures_single_sl(...)` | attach or replace Futures TP/SL algos after a confirmed fill |
| `place_spot_plan(...)` | LIMIT GTC BUY + OCO attach (Spot is long-only `BUY`) |
| `attach_spot_oco(...)` | single-TP OCO for new plans (`tp1_share == 1.0` → `{plan}-list` at TP1; `tp1_share == 0.0` → `{plan}-list2` at TP2; legacy `0 < tp1_share < 1` splits into 2 OCOs); market-sells unprotected tranche on failure |
| `cancel_spot_entry_remainder(...)` / `cancel_futures_entry_remainder(...)` | cancels the unfilled remainder of a partially filled entry before attaching protection |
| `split_tp_qty(qty, step, tp1_share=None)` | step-safe `(qty_tp1, qty_tp2)` with `qty_tp1 + qty_tp2 == qty` |
| `add_isolated_position_margin(keys, symbol, position_side, amount)` | `POST /fapi/v1/positionMargin` (`type=1`) |
| `emergency_close_futures_quantity(...)` | deterministic MARKET `reduceOnly` close of the exact filled quantity |
| `cancel_pending_plan_orders(keys, market, rows)` | cancels only still-unfilled pending plans |
| `cancel_expired_futures_entry_orders` / `cancel_expired_spot_entry_orders` | TTL cleanup for bot `{plan}-e` entries with `executedQty == 0` |
| `_bump_plan_id`, `_set_leverage`, `_cancel_entry_soft`, `_cancel_entry_soft_spot`, `_is_bot_coid`, `_find_open_algo_by_client_id` | idempotency and client-id helpers |

## Inputs / outputs
`keys = (api_key, secret)`; `qty` in **coins** (callers convert USDT → coins). Returns dicts
carrying `plan_id`, `entry_order_id`, `tp_algo_id`/`tp2_algo_id`/`sl_algo_id`/`sl2_algo_id`, client
ids, `qty_tp1`/`qty_tp2`, `protection_pending`, `hedge`.

## Data / state it owns
Deterministic `clientOrderId` / `clientAlgoId` conventions: entry `{plan}-e`, TP `{plan}-tp`,
TP2 `{plan}-tp2`, SL `{plan}-sl`, SL2 `{plan}-sl2`, Spot lists `{plan}-list` / `{plan}-list2`.
When both the Futures entry status and `positionRisk` remain unreadable after retries,
`place_futures_plan` calls `core.analyze_store.mark_futures_protection_pending` to record
`intent_status='entry_unknown'` for the periodic recovery loop.

## Dependencies
* **Depends on**: `execution.executor` (lazy), `execution.market`, and lazily
  `core.analyze_store.mark_futures_protection_pending`.
* **Depended on by**: `core/analyze_scan.py`, `core/analyze.py`, `core/analyze_protection.py`,
  `trading/protection.py`, `trading/recovery.py`.

## Failure modes
* Duplicate `clientOrderId` (`-2010 duplicate`) → re-queries by client id and reuses the existing
  order (never double-buys).
* TP/SL attach failure after fill → cancels any unfilled remainder and MARKET-closes the filled
  quantity; if emergency close fails, reports a naked-position warning.
* Unreadable Futures entry status → falls back to `positionRisk` quantity, then fails closed with
  `{protection_pending: True, entry_unknown: True, filled: False, executed: 0.0, status: "UNKNOWN"}`.
* TTL cleanup cancels only bot `{plan}-e` orders with `executedQty == 0`, excluding user orders,
  `user_controlled` plans and `sleep_overlap_ms`.
