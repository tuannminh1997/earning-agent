# AD — `trading/pnl.py`

## Purpose
The Auto Scan P/L ledger: record realized P/L + commissions per plan, funding income per session,
replay Spot inventory for a cash-based result, classify/record flat closes (own TP/SL vs. orphan
bot order vs. manual exchange close), and repair the ledger from Binance fills on a 60 s timer.

## Public API / entry points
| Symbol | Role |
|---|---|
| `_record_futures_realized_pnl(user_id, signal_id, symbol, actual_order_id, keys)` / `_record_futures_realized_pnl_retry(...)` | attaches `realizedPnl` minus commission of one exit order (converting third-currency fees such as `BNB` via `_convert_fee_to_quote`, with retry for lagging fills) |
| `resolve_futures_flat_close(user_id, signal_id, symbol, direction, keys, entry_order_id=None, plan_id="", algo_ids=())` | classifies how a flat Futures position closed (`TP1`/`TP2`/`SL`, `ORPHAN_TP`/`ORPHAN_SL`, `MANUAL`) and records real PnL + `close_price` |
| `_record_futures_entry_commission(...)` | records entry fees once per order id (`fee_order_ids`, including `BNB` → `USDT` conversion) |
| `refresh_auto_scan_futures_pnl(user_id=None)` | non-blocking read-only repair loop (`{plans, updated, unresolved}`) |
| `_record_futures_funding_for_session(...)` | records funding income into `auto_scan_session_income` |
| `_record_spot_realized_pnl(...)` / `_record_spot_realized_pnl_retry(...)` | Spot weighted-average inventory replay to the exit fill (converting `BNB` fees via `_convert_fee_to_quote` and retrying full trade history when pre-plan coins were held) |
| `_record_plan_pnl_value(...)` | idempotent accumulator (`pnl_order_ids`) |
| `resolve_spot_flat_close(user_id, signal_id, symbol, keys, entry_order_id=None, plan_id="", qty=None)` | Spot flat-close classifier via `spot_user_trades` + `spot_order_state_by_id` |

## Flat-close classification
* **Futures**: checks FINISHED plan algos (`-tp`/`-tp2`/`-sl`/`-sl2` with `actualOrderId`), else
  scans opposite-side `futures_user_trades` after the entry fill and matches closing orders against
  algo history (`futu-…` own vs another plan → `ORPHAN_TP`/`ORPHAN_SL`, none → `MANUAL`).
* **Spot**: inspects `spot_user_trades` SELL fills after entry and maps `client_order_id` (`spot-…`
  own leg → `TP1`/`TP2`/`SL`, another `spot-…` plan → `ORPHAN_TP`/`ORPHAN_SL`, else `MANUAL`).
* Returns `{reason, close_price, order_ids, recorded}`; `reason=None` when unattributable (never
  invents PnL).

## Data / state it owns
`auto_scan_signals` (`realized_pnl`, `realized_commission`, `entry_commission`, `pnl_order_ids`,
`fee_order_ids`, `closed_at`, `close_price`, `tp1_filled`/`tp2_filled`/`sl_filled`/`sl1_filled`)
and `auto_scan_session_income` (unique `(session_id, income_type, tran_id)`).

## Dependencies
* **Depends on**: `execution.executor` (`futures_user_trades`, `spot_user_trades`,
  `futures_income`, `futures_algo_order_history`, `open_futures_algo_orders`,
  `spot_order_state_by_id`), `core.analyze_store`, `credentials.key_store`.
* **Depended on by**: `trading/protection.py`, `trading/recovery.py`, `core/analyze.py`,
  `core/analyze_protection.py`, `scheduler/symbol_control.py` (`job_refresh_futures_pnl`).

## Tests
`tests/test_flat_close_classification.py`, `tests/test_pnl_enrichment_resilience.py`,
`tests/test_autoscan_sessions_pnl.py`, `tests/test_spot_order_flow.py`.
