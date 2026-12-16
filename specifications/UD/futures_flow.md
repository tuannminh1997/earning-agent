# UD — Futures order flow

**AD refs**: [execution_orders](../AD/execution_orders.md), [trading_protection](../AD/trading_protection.md),
[entry_fill_detection](entry_fill_detection.md), [margin_topup](margin_topup.md)

## State machine (`auto_scan_signals.intent_status`, mode = `futures`)
```
preparing ──▶ entry_submitting ──▶ entry_accepted ──fill──▶ placed ──▶ protected ──▶ closing ──▶ closed
     │                │                    │                 │
     │                └─exception─▶ entry_unknown ──recovery──▶ placed / canceled
     └─abort──▶ (no row)                 protection_submitting ──▶ partially_filled
terminal: closed, canceled, expired, failed, manual_canceled, user_controlled
capital-relevant (committed): everything except closing/canceled/user_controlled
```

## Steps
1. **Validation** — `_auto_execute_plan`: agent config present, qty 1…10000 USDT, leverage
   `1..50`, plan has entry zone/TP1/SL, live price still inside `(sl, tp1)`,
   **|entry_price − sl| / entry_price ≤ 4.5 %** (`FUTURES_MAX_SL_DISTANCE_PCT = 0.045` — otherwise
   the order is aborted before placement), qty ≥ exchange minimum. The exit ratio is NOT a user
   setting: `tp1_share = plan_tp1_share(plan)` (1.0 for `muc_tieu_chot="TP1"`, 0.0 for `"TP2"` with
   a real `tp2`). The SL-buffer switch is currently `SL_BUFFER_ENABLED=False`, so the model's own SL
   is used (`sl == sl_original`).
2. **Intent** — plan ids: entry `{plan}-e`, TP `{plan}-tp`, TP2 `{plan}-tp2`, SL `{plan}-sl`,
   SL2 `{plan}-sl2`; the ledger row is written **before** the POST.
3. **Stale algo cleanup + entry** — before placing, `cancel_stale_futures_algos(user, symbol,
   keys, {plan_id})` cancels leftover bot algos of old/deleted plans on the same symbol (live
   plans preserved). `place_futures_plan(..., defer_protection=True)`: LIMIT GTC at the fastest
   edge, `_set_leverage` first (verifying current exchange leverage if the set call errors),
   One-way vs Hedge guard (`-4061` when a reverse net position exists), duplicate coid resolution.
4. **Protection deferral** — conditional orders are independent of a LIMIT entry on Binance, so
   TP/SL are attached **only after** `executedQty > 0` (`place_futures_protection`): for a new
   single-TP plan, ONE TP leg chosen by `muc_tieu_chot` + SL for the whole qty, each `reduceOnly`
   in one-way mode. Legacy split plans (`0 < tp1_share < 1`) still get TP1/TP2 + SL1/SL2 matching
   the two tranches.
5. **Fill handling** — `ensure_futures_recovery` / fast job: cancel the unfilled remainder,
   attach TP/SL for the confirmed quantity, record the entry commission and top up ISOLATED
   margin to `C × max(1, L × 0.05)`.
6. **Exits** — `handle_futures_algo_update` / `reconcile_futures_plan_protection`: a new plan's
   single TP or SL closes the whole plan and cleans its remaining sibling; legacy split plans
   keep TP1/SL1 partial-exit behaviour, TP2/SL2 is terminal; `TRIGGERED` waits for `FINISHED`.
   A flat position found without a matching algo event is classified by
   `resolve_futures_flat_close` (own TP/SL, `ORPHAN_TP`/`ORPHAN_SL`, or `MANUAL`) and its real
   PnL/close price recorded.
7. **Close** — `_mark_signal_closed(id, reason, close_price)`, realized PnL from `userTrades`,
   funding income per session, notification enqueue (single `TP:` line, PnL in USDT only).

## Pre/postconditions
* Pre: `verify_order_balance(FUTURES_API_BASE, …, required_balance_usdt(margin, leverage))`
  passes (`execution/orders.py`).
* Post: a filled entry always ends with one chosen TP leg (or the legacy 1–2 split legs) and a
  matching SL leg, or with the position emergency-closed; never a naked position.
* Stale conditional orders from old/deleted plans on the same symbol are cancelled before a new
  entry; live plans' orders and other symbols are never touched.

## Invariants (money)
1. For a new plan `qty_tp_chosen == qty` (100 % exits at `muc_tieu_chot`) and its SL covers the
   same qty; legacy split plans keep `qty_tp1 + qty_tp2 == qty` with matching SL1/SL2.
2. TP/SL client ids are deterministic, so a retried attach reuses instead of duplicating
   (`_find_open_algo_by_client_id`).
3. When the TP/SL attach fails after a fill, the position is market-closed and the error states
   it explicitly; if the close fails the message is "VÀO GUI ĐÓNG NGAY, vị thế đang trần".
4. Leverage is never left implicit: `leverage=0` aborts instead of inheriting whatever the symbol
   currently has.
5. Only coin-ISOLATED symbols may be enabled, so a top-up can actually move the liquidation price.

## Error behaviour
* `-2010 duplicate` → reuse the existing entry (after verifying it exists).
* `-1000` (network) → soft-cancel by client id, intent `entry_unknown`, "trạng thái KHÔNG XÁC ĐỊNH".
* `-4061` → reverse position in One-way mode; the plan is aborted with instructions.
* Unreadable entry state → fallback to `positionRisk` qty, then fail closed.

## Tests
`tests/test_futures.py`, `tests/test_it_autoscan_order.py`, `tests/test_protection_chaos.py`,
`tests/test_agent_lifecycle_matrix.py`.
