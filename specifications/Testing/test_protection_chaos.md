# Testing — protection chaos / adversarial states

**Validates**: [AD trading_protection](../AD/trading_protection.md),
[UD futures_flow](../UD/futures_flow.md), [UD entry_fill_detection](../UD/entry_fill_detection.md),
[UD tp_sl_guard](../UD/tp_sl_guard.md), [AD trading_recovery](../AD/trading_recovery.md)

## Covered
Race conditions and malformed exchange state: TP hit before the entry filled, legacy TP splits
(`split_tp_qty` for old plans), Spot pending-state edge cases, futures recovery with stale
positionRisk, manual GUI cancels being re-armed, partial-entry cancels, legacy single-SL plans
and restart-safe protection.

## Test cases (`tests/test_protection_chaos.py`)
| id | given → when → then |
|---|---|
| tp2-before-entry | price already beyond TP2 while the LIMIT entry is still pending → the futures plan is cancelled, state returns to scanning |
| tp1-before-entry-no-tp2 | plan without TP2 and price past TP1 → cancel |
| tp2-not-reached | price between entry and TP2 → plan kept |
| tp2-before-entry-short-spot | same rule for SHORT and Spot |
| tp2-race-fill | price touches TP2 but the entry fills in the same tick → plan kept and protected |
| split-extremes | `split_tp_qty` over `share ∈ {0, 0.5, 1}`, tiny/huge qty and steps → sum equals qty, both parts are step multiples |
| split-invalid-share | share `NaN`/`inf`/`-0.1`/`1.1` → `ExecutorError` |
| spot-pending-filled-tp | TP1 already FILLED, TP2 still NEW → `{"alive": True, "leg": "tp2"}` |
| spot-pending-network | status read raises → `alive: True` (fail closed, no duplicate OCO) |
| spot-duplicate-never-sells | duplicate coid → no `_market_sell` |
| recovery-executed-qty | positionRisk stale but `executedQty` present → protection uses the executed qty |
| manual-gui-cancel-rearmed | algo `CANCELED` in history while the plan is bot-managed → that leg is re-placed |
| partial-remainder | partial fill → remainder cancelled before protection |
| partial-unconfirmed | the remainder cancel cannot be confirmed → no protection attached to a growing qty |
| panic-none | protection failure with no fill → entry cancelled, no orphan algo |
| legacy-intents | pre-per-agent rows still reconcile |
| restart-reuse | open algos are reused after a restart by `clientAlgoId` |
| entry-missing | no entry on the exchange → no protection is created |
| shutdown-drains | `shutdown_background_tasks` cancels and awaits every watcher |

## Command
```bash
python -m pytest tests/test_protection_chaos.py -q
```

## Execution flow
1. The `chaos_db` fixture creates a temp DB with a mid-flight plan (entry + optional algo ids).
2. `monkeypatch` replaces `executor.signed_request`, `open_futures_algo_orders`,
   `futures_algo_order_history`, `has_open_futures_position`, `spot_pending_state`, …
3. The recovery/reconcile entry point runs (`ensure_futures_recovery`,
   `reconcile_futures_plan_protection`, `_watch_*`, `handle_*_event`).
4. Assertions verify the DB row (`intent_status`, filled flags, algo ids) **and** that no
   unexpected DELETE/POST was issued to the wrong plan.
