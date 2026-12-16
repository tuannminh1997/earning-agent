# Testing — spot order flow & recovery

**Validates**: [UD spot_flow](../UD/spot_flow.md), [UD spot_protection_oco](../UD/spot_protection_oco.md),
[AD execution_orders](../AD/execution_orders.md), [AD trading_recovery](../AD/trading_recovery.md)

## Covered
Spot placement (MARKET/LIMIT), OCO creation (single chosen TP for new plans, legacy 1–2 lists),
fee/quantity maths, idempotency, plan isolation, restart recovery, manual cancels, stale-OCO
cleanup, TTL cleanup and the user-stream helpers.

## Test cases (`tests/test_spot_order_flow.py` + companion files)
| group | examples (given → when → then) |
|---|---|
| base URL | `SPOT_API_BASE` defaults to `https://api.binance.com` and honours env overrides |
| entry | MARKET buy sends `{plan}-e`; a lost response with `-2010 duplicate` reuses the old order; `-2011` bumps the plan id; a network error soft-cancels |
| OCO | new `/api/v3/orderList/oco` endpoint with `abovePrice/belowStopPrice`; new plan single-TP → one OCO at the chosen TP (`tp1_share` 1.0 → `-list`, 0.0 → `-list2`); legacy split TP2 → two lists with distinct ids; duplicate coid → skip (never market-sell); TP2 attach failure → only the TP2 tranche is sold |
| fills | fee in base reduces sellable qty; fee in quote/BNB does not; multiple fills sum commission; free balance < executed clamps the sell qty |
| minimums | `min_qty`/`min_notional` enforced before the request; a split too small for min_notional merges back into one OCO |
| isolation | a plan-A `listStatus` never cancels plan B's OCO; shared balance stays within `free` |
| recovery | entry missing → `canceled`; full emergency sell detected; OCO re-created when missing; existing OCO skipped; TP2 failure closes the unprotected remainder |
| events | `entry_filled` does not cancel protection; manual TP-only cancel keeps SL; `listStatus ALL_DONE` keeps the other OCO |
| TTL | only old, unfilled, bot-created entries are cancelled; user orders, `user_controlled` and the night window excluded |
| OCO room | evicts oldest **dead** list only, never an `EXECUTING` one, never the current plan; pre-placement `cancel_stale_spot_ocos` only removes bot lists of dead/old plans on that symbol |
| stream | status/trade-aware dedup key shape, dedup cache drops repeats, disabled by default, live WS host |
| usdt sizing | futures qty = `USDT × leverage / price`, spot qty = `USDT / price`, tiny USDT aborts with an actionable message, ledger stores the USDT notional |

## Command
```bash
python -m pytest tests/test_spot_order_flow.py -q
```

## Execution flow
1. `monkeypatch.setattr(executor, "signed_request", fake)` — the fake inspects the path/params and
   returns a realistic Binance payload.
2. A temp DB (`db` fixture or `tmp_path` + `analysis.DB_PATH`) holds the intent row.
3. The function under test is called (`place_spot_plan`, `attach_spot_oco`, `handle_spot_user_event`,
   `cancel_expired_spot_entry_orders`, …).
4. Assertions check the recorded calls (path, params, client ids, quantities) and the returned
   dict; a `_market_sell` call is asserted **absent** in the duplicate paths.
