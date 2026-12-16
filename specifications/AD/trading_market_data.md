# AD — `trading/market_data.py`

## Purpose
Symbol resolution and public market-data acquisition for the analysis pipeline: Binance symbol sets,
klines + indicator enrichment, live prices, order-book depth and Futures long/short ratios.

## Public API / entry points
| Symbol | Role |
|---|---|
| `resolve_binance_symbol(raw, market="futures")` | `"btc"` → `"BTCUSDT"`, plus market-aware `1000*` alias mapping (`SHIB` → `1000SHIBUSDT` on Futures, `SHIBUSDT` on Spot) |
| `get_binance_symbols(market, refresh=False)` | 5-minute cached symbol `frozenset` (`None` when unreachable) |
| `check_binance_symbol(raw, market)` | `(ok, symbol)` against live `exchangeInfo` |
| `_binance_get_with_retry(...)` | public GET with retry/backoff |
| `get_current_price_raw` / `get_current_price_str` | latest ticker price |
| `get_binance_klines(symbol, interval, limit, market)` / `get_binance_klines_since(...)` / `_interval_to_timedelta` | UTC candle `DataFrame` fetchers |
| `fetch_orderbook_snapshot` / `summarize_orderbook` | public order-book snapshot and compact prompt summary |
| `get_long_short_ratio_context(symbol)` | Futures top-trader position ratio (`topLongShortPositionRatio`) and global account ratio (`globalLongShortAccountRatio`) |
| `load_timeframe_data_futures` / `collect_timeframe_data(binance_symbol, mode, roles=None, frames=None)` | parallel multi-timeframe loader running `add_indicators_futures` for both Futures and Spot |

## Inputs / outputs
Inputs: raw symbol string, `market` (`futures` | `spot`), interval string, candle limit, optional
explicit `frames` override (used by Spot `short` mode and Predictions). Outputs: `str`,
`float | None`, `DataFrame | None`, or dicts.

## Data / state it owns
In-process symbol-set cache (`_BINANCE_SYMBOLS_CACHE`, 5 min TTL). No DB access.

## Dependencies
* **Depends on**: `asyncio`, `pandas`, `requests`, `trading.engine_indicators`
  (`add_indicators_futures`), `core.analyze_config` (hosts, timeframe maps, orderbook settings).
* **Depended on by**: `core/analyze_config.py`, `core/analyze_analysis.py`, `core/analyze_scan.py`,
  `core/analyze.py`, `trading/packet.py`, `trading/plan_gates.py`, `api/server.py`,
  `api/readers.py`.

## Failure modes
* Network/HTTP failures return `None` (or `(False, symbol)`) so callers abort cleanly rather than
  analysing empty markets.
* Unavailable symbol cache reports "cannot verify right now" instead of falsely claiming a coin
  does not exist.
