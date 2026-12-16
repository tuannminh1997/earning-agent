# AD — `execution/executor.py`

## Purpose
The only module that talks to Binance account endpoints: signed transport wiring, credentials
validation, balance/capital & taker-fee demand maths, and the Spot OCO helpers. Order placement
lives in `execution/orders.py` and pure transport/readers in `execution/market.py`; both are
re-exported here so call sites keep importing `execution.executor`.

## Public API / entry points
| Symbol | Role |
|---|---|
| `ExecutorError(code, msg)` | single exchange/transport error type (`-1000` = network) |
| `required_balance_usdt(qty_usdt, leverage, market)` | `C × max(1, L × 0.05)` Futures / `C` Spot (`FUTURES_BALANCE_RISK_PCT = 0.05`) |
| `required_with_fee(user, market, symbol, required, keys=None)` | wallet demand `= ceil(need × (1 + taker_fee) / quantum) × quantum` (`R3`, using `taker_fee_rate` and `demand_quantum`) |
| `taker_fee_rate(keys, market, symbol="")` / `demand_quantum(symbol, market)` | 10-minute cached account taker fee (`0.001` fallback) and quote rounding quantum (`MAX_USABLE_STEP = 0.01`) |
| `verify_order_balance(base, keys, symbol, market, required, leverage=1)` | hard free-balance gate before any order |
| `validate_api_credentials(keys, markets)` / `api_key_permissions(keys)` | per-market `{ok, key_valid, error}` and `/sapi/v1/account/apiRestrictions` toggles |
| `futures_position_holdings` / `futures_isolated_wallets` / `futures_position_qty` / `futures_max_leverage` | `isolatedWallet` + `unRealizedProfit` + `has_position`, hedge-aware size and leverage bracket |
| `spot_fill_fees(order, base_asset)` | `(executed, fee_qty, fee_asset, sellable)` |
| `spot_pending_state` / `spot_find_oco` / `spot_cancel_oco` / `spot_order_state_by_id` | Spot exchange-truth helpers (`spot_pending_state` reports `filled_price`; `spot_order_state_by_id` returns `client_order_id`) |
| `open_spot_oco_lists(keys, symbol)` / `spot_base_availability(keys, symbol)` | `GET /api/v3/openOrderList` (`None` if unreadable) and `{free, min_qty, base_asset}` availability |
| `_ensure_oco_room` / `_is_bot_oco` / `cancel_futures_algo_orders` | OCO slot eviction (never evicts `EXECUTING` lists) and idempotent Futures algo cancellation |
| `sleep_overlap_ms(start_ms, end_ms)` | night-window (`00:00–07:00` VN) ms excluded from entry TTLs |
| Constants | `FUTURES_API_BASE` (`https://fapi.binance.com` by default), `SPOT_API_BASE` (`https://api.binance.com` by default), `FUTURES_BALANCE_RISK_PCT=0.05`, `FUTURES_MAX_SL_DISTANCE_PCT=0.045`, `SPOT_FILL_TIMEOUT_SECONDS=30`, `SPOT_OCO_DELAY_SECONDS=3`, `FUTURES_ENTRY_TTL_SECONDS=86400`, `SPOT_ENTRY_TTL_SECONDS=259200` |

## The money contract (B1/B3, R3)
```
Futures: required = C × max(1, L × 0.05)        # FUTURES_BALANCE_RISK_PCT = 0.05
Spot:    required = C                           # no leverage, no liquidation
demand:  ceil(need × (1 + taker_fee) / quantum) × quantum
```
* **5 % of notional**: isolated-margin top-up funds the position to `required` (`margin_target ==
  required`, effective leverage `20×` for `L ≥ 20`, liquidation ≈4.5–4.6 % after maintenance margin;
  at `L ≤ 20`, `required == C`).
* Paired with **`FUTURES_MAX_SL_DISTANCE_PCT = 0.045` (4.5 %)**: before placing a Futures order,
  both `_auto_execute_plan` (`core/analyze_scan.py`) and `place_futures_plan` (`execution/orders.py`)
  abort/reject any plan whose SL sits `> 4.5 %` away from `entry_price`.
* `SL_BUFFER_ENABLED` is `False` by default (`sl == sl_original`), and `SL_total` is telemetry only.
* A plan whose wallet cannot cover `required` is **dropped, never resized** (`B3`), and skipped
  silently (`D1`).

## Data / state it owns
`_FEE_RATE_CACHE` (10 min TTL), `_DEMAND_QUANTUM_CACHE`, `_CAPITAL_LOGGED`, plus re-exported
`_FILTER_CACHE` and `_TIME_OFFSET_MS` from `execution/market.py`. No DB access.

## Dependencies
* **Depends on**: `execution.market`, `execution.orders`, `requests`, env (`FUTURES_API_BASE`,
  `SPOT_API_BASE`).
* **Depended on by**: `core/analyze_capital.py`, `core/analyze_agent.py`, `core/analyze_scan.py`,
  `core/analyze.py`, `trading/*`, `streams/*`, `api/readers.py`, `api/server.py`.

## Failure modes
* Default hosts are production Binance (`https://fapi.binance.com` and `https://api.binance.com`), with module-level timeout/TTL integers safely parsed via `_env_int`.
* `verify_order_balance` raises `-2019` on insufficient funds and `-2010`/`-1000` when the account
  cannot be read.
* `-1021` (clock skew) is retried once after re-syncing server time.
* Spot OCO helpers treat `-2011`/`404` as already gone, while network errors propagate for retry.
