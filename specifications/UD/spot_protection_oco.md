# UD — Spot protection OCO

**AD refs**: [execution_orders](../AD/execution_orders.md), [analyze_protection](../AD/analyze_protection.md),
[spot_flow](spot_flow.md), [trading_protection](../AD/trading_protection.md)

## Signature
```python
attach_spot_oco(base, keys, symbol, tp1, sl, plan_id, qty_filled,
                tp2=None, tp1_share=None) -> dict
```
`execution/orders.py`

## What is placed
| Case | Lists | TP leg | SL leg |
|---|---|---|---|
| no `tp2` | 1 OCO `{plan}-list` | LIMIT_MAKER sell at `tp1` for the whole sellable qty | STOP_LOSS (market) at `sl` |
| `tp2` + `tp1_share = 1` (model chose TP1) | 1 OCO `{plan}-list` | LIMIT_MAKER sell at `tp1` for the whole sellable qty | STOP_LOSS at `sl` |
| `tp2` + `tp1_share = 0` (model chose TP2) | 1 OCO `{plan}-list2` | LIMIT_MAKER sell at `tp2` for the whole sellable qty | STOP_LOSS at `sl` |
| legacy `0 < tp1_share < 1` | OCO-A `{plan}-list` + OCO-B `{plan}-list2` | TP1 share at `tp1`, remainder at `tp2` | both use the same `sl` |

New plans always close **100 % at ONE level** (`muc_tieu_chot` → `tp1_share` 1.0/0.0), so
`attach_spot_oco` creates exactly one OCO; the split path is kept only for older callers.
Endpoint: `POST /api/v3/orderList/oco` (`_post_oco`, `execution/executor.py`), falling back to
the legacy `/api/v3/order/oco` **only** on HTTP 404/405 (a missing endpoint cannot duplicate an
OCO).

## Sizing formula
```
free      = account free balance of base asset          # _free_base_qty (fees are taken in coin)
available = floor(min(qty_filled, free), step)
if available < max(min_qty, step) -> ExecutorError(-4164)   # no market sell: it would be rejected too
q1, q2    = split_tp_qty(available, step, tp1_share)    # split_tp_qty
if q1*tp1 < min_notional or q2*tp2 < min_notional -> merge into one OCO at tp1
```

## Slot management
Spot caps concurrent OCO lists per symbol (`MAX_NUM_ORDER_LISTS`).
`_ensure_oco_room` (`execution/executor.py`) is asked for `need = 2 if q2 else 1` slots and
cancels **only** the bot's own finished lists, oldest first:
* `_is_bot_oco` = `listClientOrderId` ends with `-list` / `-list2` and does not belong to `keep_plan_id`;
* `listOrderStatus == "EXECUTING"` lists are **armed** and are never evicted;
* if only armed lists remain, an `ExecutorError(-2010)` explains which agent to untick — the bot
  will not leave coins naked to free a slot.

Separately, **before a new Spot entry**, `core/analyze_scan._auto_execute_plan` calls
`trading.protection.cancel_stale_spot_ocos(user_id, exec_symbol, keys, {plan_id})`: any bot OCO
list on that symbol whose owner plan is not live in the ledger is cancelled
(`openOrderList` → only `spot-…-list|-list2`, live plan list ids and user OCOs preserved; other
symbols never touched). This keeps dead-plan lists from holding slots or selling the new coins.

## Pre/postconditions
* Pre: the BUY has filled (`sellable_qty > 0`) and `SPOT_OCO_DELAY_SECONDS` (3 s) passed so the
  coin balance is credited.
* Post: `{oco_list_id, list_client_order_id, tp_leg_order_id, sl_leg_order_id, qty_tp1, qty_tp2,
  tp2_oco_list_id, tp2_list_client_order_id}`; `tp2_closed=True` when the remainder had to be
  market-sold.

## Invariants (money)
1. **Never sell more than the plan produced**: `qty_filled = executedQty − base-asset fee`, then
   clamped to the real free balance; several plans can share one balance.
2. A failure on OCO-A → market-sell and raise with "ĐÃ BÁN NGAY theo thị trường (không giữ vị thế
   trần)"; if the sell also fails the message tells the user to close manually.
3. A failure on OCO-B → only the TP2 tranche is market-sold; OCO-A keeps protecting TP1.
4. A duplicate `clientOrderId` (-2010) is treated as "already created" — **no** market sell.
5. An unverifiable lookup (`spot_find_oco` raising) refuses to sell: duplicates are worse than a
   delayed repair.

## Error behaviour
* `-2011` / `404` while cancelling → `{"status": "GONE"}`, treated as success.
* Network error on the status read → error propagates; the recovery loop retries.

## Tests
`tests/test_spot_order_flow.py` (`test_spot_tp2_two_ocos_with_distinct_ids`,
`test_spot_duplicate_never_market_sells`, `test_ensure_oco_room_never_evicts_armed`,
`test_spot_min_notional_merges_tp2`), `tests/test_v4_fixes.py`
(`test_spot_protection_expects_only_the_chosen_tp_leg`), `tests/test_flat_close_classification.py`
(Spot stale OCO cleanup, manual/orphan flat close).
