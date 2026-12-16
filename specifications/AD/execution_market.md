# AD — `execution/market.py`

## Purpose
HTTP transport, signing, server-time sync, exchange-filter maths, and pure account/order/fill
**readers** extracted from `execution/executor.py`. Shared constants and `ExecutorError` are
resolved lazily through `execution.executor` so monkeypatching `execution.executor` in tests keeps
working. (Public market klines, symbol discovery, orderbook and sentiment readers live in
`trading/market_data.py`.)

## Public API / entry points
| Symbol | Role |
|---|---|
| `signed_request(base, api_key, secret, method, path, params)` | HMAC-SHA256 signed request, `recvWindow=5000`, one `-1021` clock-resync retry |
| `public_get(base, path, params=None)` | unsigned GET returning parsed JSON dict/list |
| `_sync_server_time(base, path)` / `_time_path(path)` | measures per-host `serverTime - localTime` in `_TIME_OFFSET_MS` |
| `_market_filters(base, api_key, secret, symbol, spot)` | `tick`, `step`, `min_notional`, `min_qty`, `base_asset`, `margin_asset`, `max_order_lists` (cached in `_FILTER_CACHE`) |
| `min_order_usdt(base, symbol, spot, leverage=1, price=None)` | ceil-by-step minimum USDT notional and filter details |
| `get_futures_margin_type(keys, symbol)` | `"isolated"` or `"cross"` (`"cross"` fallback when no row exists) |
| `futures_user_trades(keys, symbol, ...)` / `futures_income(keys, symbol, ...)` / `spot_user_trades(keys, symbol, ...)` | signed fill and funding-income readers |
| `spot_protection_state(base, keys, symbol, ...)` / `spot_order_state(base, keys, symbol, ...)` | Spot OCO and entry-order state readers (`spot_protection_state` also returns `filled_leg`, `filled_order_id`, `filled_price` and `filled_details` across TP and SL legs) |
| `futures_entry_state(base, keys, symbol, order_id)` / `has_open_futures_position(keys, symbol)` | Futures entry order state and position-existence check (`None` when unreadable) |
| `open_futures_algo_orders(keys, symbol)` / `futures_algo_order_history(keys, symbol)` | Futures conditional algo readers (`None` when unreadable) |

## Inputs / outputs
Inputs: `keys = (api_key, secret)` or raw `api_key/secret`, and exchange `symbol` (`BTCUSDT`, `ETHUSDT`, `1000SHIBUSDT`). Readers return dicts/lists, or `None` when exchange state cannot
be determined.

## Data / state it owns
`_FILTER_CACHE` (per `(base, symbol, spot)`) and `_TIME_OFFSET_MS` (per host). No DB access.

## Dependencies
* **Depends on**: `hashlib`, `hmac`, `math`, `time`, `urllib.parse`, `requests`; lazily
  `execution.executor` (`ExecutorError`, base URLs, `_safe_log`, `spot_fill_fees`).
* **Depended on by**: `execution/executor.py` (re-export), `execution/orders.py`,
  `trading/protection.py`, `trading/recovery.py`, `trading/pnl.py`.

## Failure modes
* Network errors wrap `requests.RequestException` into `ExecutorError(-1000)`.
* Non-JSON HTTP responses raise `ExecutorError(status, "response không phải JSON: ...")`.
* `open_futures_algo_orders`, `futures_algo_order_history` and `has_open_futures_position` return
  `None` (never `[]` or `False`) on unreadable responses so callers never mistake an outage for
  flat/unprotected state.
