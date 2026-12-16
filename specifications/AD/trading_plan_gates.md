# AD — `trading/plan_gates.py` (pre-placement gates & ATR SL buffer math)

## Purpose
Pure pre-placement plan evaluation and ATR SL-buffer math shared by Auto Scan Futures and Auto Scan
Spot, plus offline gate replay (`scripts/replay_gates.py`). All volatility, trend and entry-chase
vetoes (`A1`, `A3`, `C1`, `C3`) are retired to telemetry only, and `SL_BUFFER_ENABLED` is currently
`False` so orders use the model's own SL (`sl == sl_original`) unless the switch is turned back on.

## Public API / entry points
| Symbol | Role |
|---|---|
| `SL_BUFFER_ENABLED` | master switch (`False` by default: `sl == sl_original`) |
| `evaluate_futures_plan(direction, plan, frames=None, symbol="", frame_1d=None)` | Futures pre-placement gate evaluation (`ok`, `code`, `plan`, `sl_total_pct`, telemetry fields) |
| `evaluate_spot_plan(direction, plan, frames=None, symbol="", frame_1d=None, mode=None)` | Spot pre-placement gate evaluation (`short` uses 4H ATR7 `[3%, 6%]`; `long` uses 1D ATR7 `[10%, 20%]`) |
| `atr_pct_of(frame, period=14)` / `atr14_pct(frame)` | closed-candle Wilder ATR as `%` of close |
| `sl_buffer_pct(atr_pct, fallback_pct=...)` | Futures / Spot-short clamped ATR7 buffer (`[3%, 6%]`, fallback `4%`) |
| `spot_sl_buffer_pct(atr_pct, mode=None)` | mode-aware Spot buffer (`short` `[3%, 6%]` fallback `4%`; `long` `[10%, 20%]` fallback `10%`) |
| `widen_sl(sl, direction, buffer_pct)` / `apply_sl_buffer(...)` | widen-only SL helper (never tightens) |
| `entry_midpoint(plan)` / `sl_total_pct(entry, sl_final)` | entry midpoint and `|entry - SL| / entry` telemetry |
| `swing_structure` / `trend_conflict` / `impulse_candles` / `entry_chase_conflict` | structural telemetry helpers kept for offline replay and tests |
| `load_daily_frame(symbol, market="futures")` / `reset_caches()` | 1-hour cached `1d` klines reader and test cache reset |

## Inputs / outputs
Inputs: direction string, parsed `plan` dict, timeframe DataFrames (`4H`, `1H`, optional `1D`),
optional Spot `mode`. Outputs: verdict dict `{ok, code, reason, plan, buffer_pct, atr_fallback,
sl_original, sl_final, sl_total_pct, sl_total_gated, structure_4h, trend_line, entry_chase}`.

## Data / state it owns
`_DAILY_FRAME_CACHE` (1 h TTL per `(symbol, market)`) and `_LOGGED` one-shot fallback log set. No DB.

## Dependencies
* **Depends on**: `math`, `time`; lazily `trading.market_data` / `trading.engine_indicators` inside
  `load_daily_frame`.
* **Depended on by**: `core/analyze.py`, `core/analyze_protection.py`, `scripts/replay_gates.py`,
  `tests/conftest.py`, `tests/test_plan_gates.py`.

## Failure modes
* Unreadable/missing ATR never skips a plan: falls back to `4%` (`futures` / Spot `short`) or `10%`
  (Spot `long`).
* Only structurally malformed plans (`NO_TRADE`, invalid direction, missing/non-positive Entry or SL)
  return `ok=False, code="plan"`.
