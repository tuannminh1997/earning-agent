# AD — `trading/engine_indicators.py` (pure technical indicator transforms)

## Purpose
Stateless `pandas`/`numpy` indicator calculations over OHLCV candle DataFrames, free of network, DB
or config state.

## Public API / entry points
| Symbol | Role |
|---|---|
| `add_indicators_futures(df)` | primary production indicator pipeline used for **both** Futures and Spot (`ema_20`, `ema_50`, `ema_200`, `rsi_14`, `atr_14`, `adx_14`, `vwap`, `vol_ma20`, `vol_ratio`, `rng_atr`, `close_loc`) |
| `add_indicators(df)` | legacy indicator set (`ema_7/20/25/50`, `rsi_6/12/24`, `macd_*`, `adx_14`, `vol_ratio`), retained for older test fixtures |
| `calculate_ema(data, period)` | exponential moving average (`min_periods=period`) |
| `calculate_rsi(data, period)` | Wilder RSI (`0..100`, flat series → `50`) |
| `calculate_macd(data, fast=12, slow=26, signal=9)` | `(macd_line, signal_line, histogram)` |
| `calculate_adx(df, period=14)` | Wilder ADX trend-strength series |
| `calculate_atr(df, period=14)` | Wilder ATR series |
| `calculate_daily_vwap(df)` | UTC-day cumulative VWAP |

## Inputs / outputs
Input: `pd.DataFrame | None` with `open`, `high`, `low`, `close`, `volume` (and `timestamp` for
VWAP). Output: enriched `pd.DataFrame | None` with `±inf` sanitised instead of leaking into prompts.

## Data / state it owns
None (pure functions).

## Dependencies
* **Depends on**: `numpy`, `pandas`.
* **Depended on by**: `trading/market_data.py` (`load_timeframe_data_futures`),
  `trading/plan_gates.py` (`load_daily_frame`), `core/analyze.py` (re-export).

## Failure modes
* `None` input returns `None`; short history naturally yields NaNs / trimmed warm-up rows rather
  than raising, leaving completeness gating to `_missing_critical_timeframes`.
