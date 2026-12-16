# UD — PnL calculation

**AD refs**: [trading_pnl](../AD/trading_pnl.md), [api_readers](../AD/api_readers.md),
[fe_performance](../AD/fe_performance.md)

## Futures — realized (per closing order)
```
gross       = Σ fill.realizedPnl
commission  = Σ fill.commission            (USDT / margin asset)
            + Σ fill.commission * fill.price  when commissionAsset == base asset
net         = gross − commission           # _record_futures_realized_pnl, trading/pnl.py
realized_pnl      += net                   # per plan, idempotent via pnl_order_ids
realized_commission += commission
```
Fees in any other asset abort the record with `fee_asset_unconverted:XXX` (retried, never dropped).

## Futures — entry commission
Entry fills carry no `realizedPnl`, so the fee is stored separately
(`entry_commission`, `_record_futures_entry_commission` `trading/pnl.py`) using `fee_order_ids`
for idempotency.

## Futures — funding
Funding is account income without an order id, so it is attached to the **session**
(`auto_scan_session_income`, unique `(session_id, income_type, tran_id)`,
`_record_futures_funding_for_session`).

## Spot — inventory replay
Spot has no exchange `realizedPnl`. `_record_spot_realized_pnl` replays `myTrades` from
the plan start:
```
buy : qty_held += qty − fee (if fee in base); cost_held += quoteQty + fee (if fee in quote)
sell: avg_cost = cost_held / qty_held
      proceeds = quoteQty − fee (quote) − fee*price (base)
      if orderId == exit_order_id: target_net += proceeds − avg_cost * consumed
      qty_held −= consumed; cost_held −= avg_cost * consumed
```
Missing older inventory → `incomplete_spot_inventory` (never a fabricated cost basis).

## Flat close classification (`resolve_futures_flat_close` / `resolve_spot_flat_close`)
When the exchange says the position is already flat (no open qty / no coins), the close reason
and PnL are derived from the exchange instead of writing a blank `RECOVERY_POSITION_FLAT`:

| closing source | futures `reason` | spot `reason` |
|---|---|---|
| this plan's TP leg filled | `TP1` / `TP2` | `TP1` / `TP2` |
| this plan's SL leg filled | `SL` | `SL` |
| a FINISHED algo / OCO of ANOTHER (old/deleted/other) plan closed it | `ORPHAN_TP` / `ORPHAN_SL` | `ORPHAN_TP` / `ORPHAN_SL` |
| an order outside the bot (Binance app manual sell/close) | `MANUAL` | `MANUAL` |

* **Futures**: `futures_algo_order_history` FINISHED/FILLED `actualOrderId` → own plan vs another
  `futu-…` plan; otherwise opposite-side `futures_user_trades` after the entry fill (skipping the
  entry order) are the closing orders and are matched to `finished_by_order` by `actualOrderId`.
* **Spot**: `spot_user_trades` SELL fills after the entry fill are mapped through
  `spot_order_state_by_id(...).client_order_id`: own `spot-…-tp|-tp2|-sl|-sl2` → own TP/SL,
  another `spot-…` plan → orphan, anything else → manual.
* PnL is recorded per closing orderId (idempotent via `pnl_order_ids`), `close_price` is the
  weighted average closing price, and own TP/SL closes also set the `*_filled` ledger flags.
  When no closing fill can be attributed the helper returns `reason=None` and the caller keeps
  its fallback label (no fabricated reason/PnL).

## What the UI shows
| Surface | Formula | Code |
|---|---|---|
| Card live PnL (futures) | `realized_pnl − entry_commission + unRealizedProfit` | `api/readers.py` |
| Card PnL (spot) | `realized_pnl` (fees already folded into cost) | `api/readers.py` |
| Daily/intraday point | `realized_pnl − entry_commission` per closed plan | `api/readers.py` |
| Lifetime | `Σ(realized_pnl − entry_commission) + funding` (futures) | `api/readers.py` |
| Performance metrics | `pnl`, `win_rate = wins/trades*100`, `drawdown_pct`, `return_pct` on `base = balance − lifetime` | `api/readers.py` |

Every Mini App total excludes plans with `intent_status='user_controlled'`.

## Invariants (money)
1. A plan's `realized_pnl` only ever increases by amounts confirmed by exchange fills.
2. Idempotency: the same `orderId` can be seen by the websocket and by REST, and by the repair
   loop — `pnl_order_ids` / `fee_order_ids` guarantee a single count.
3. `net = gross − commission`; commission is never negative, so `net <= gross`.
4. The base balance used for `return_pct`/`drawdown_pct` is `balance − lifetime` and is only used
   when positive; otherwise the percentages are `null` rather than infinite.
5. `reconcile` only rewrites a row when a computed value differs by more than `1e-9`
   (`refresh_auto_scan_futures_pnl`).

## Error behaviour
* `no_fills_yet` / `user_trades_error` are retried up to 5× with 1 s spacing.
* A missing `actualOrderId` → `{"recorded": False, "reason": "missing_actual_order_id"}`.
* The repair loop is read-only and never closes a plan; position/protection state belongs to
  `trading/protection.py`.
* A flat close with no attributable closing order leaves `reason=None`/`recorded=False` (caller
  keeps `RECOVERY_POSITION_FLAT`); no PnL is invented.
* Any exception inside a plan's repair counts as `unresolved` and is logged
  `[PNL_RECONCILE] user=… plan=…`.

## Tests
`tests/test_flat_close_classification.py` (manual/orphan/TP futures + spot classification, real
PnL, stale futures/spot cleanup),
`tests/test_pnl_enrichment_resilience.py`, `tests/test_autoscan_sessions_pnl.py`,
`tests/test_spot_order_flow.py` (fee-asset matrix).
