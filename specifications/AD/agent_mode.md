# AD — `core/agent_mode.py` (Spot scan modes & Predictions horizons)

## Purpose
Single source of truth for the two Spot-based timeframe vocabularies:
1. **Spot agent scan mode** (`short` / `long`, configured per Spot agent card under «Chế độ»), and
2. **Predictions tab horizon** (`short` / `long`, selected in «Dự đoán»).

## Public API / entry points
| Symbol | Role |
|---|---|
| `SPOT_MODE_SHORT`, `SPOT_MODE_LONG`, `SPOT_SCAN_MODES`, `SPOT_MODE_DEFAULT` | Spot agent scan mode constants (`"short"`, `"long"`, default `"long"`) |
| `SPOT_SCAN_INTERVAL_SECONDS` | `"short"` → `900` s (15m grid); `"long"` → `3600` s (hourly grid) |
| `normalize_spot_mode(value)` | normalises unknown/blank/`None` values to `"long"` |
| `spot_scan_interval_seconds(mode=None)` | slot interval for a Spot mode |
| `spot_analysis_frames(mode=None)` | `"short"` → `FUTURES_TIMEFRAMES` (`4H/1H/15m` by reference); `"long"` → `None` (uses `SPOT_TIMEFRAMES` `1D/4H/1H`) |
| `spot_analysis_roles(mode=None)` | `"short"` → `("15m", "1H", "4H")`; `"long"` → `None` (uses default Spot roles `("1H", "4H", "1D")`) |
| `PREDICT_HORIZON_SHORT`, `PREDICT_HORIZON_LONG`, `PREDICT_HORIZONS`, `PREDICT_HORIZON_DEFAULT` | Predictions tab horizon constants (`"short"`, `"long"`, default `"short"`) |
| `normalize_predict_horizon(value)` | normalises unknown/blank/`None` values to `"short"` |
| `predict_analysis_frames(horizon=None)` | `"short"` → `spot_analysis_frames("short")` (`4H/1H/15m`); `"long"` → `PREDICT_LONG_TIMEFRAMES` (`1D/1W/1M`) |
| `predict_analysis_roles(horizon=None)` | `"short"` → `("15m", "1H", "4H")`; `"long"` → `SPOT_LONG_ROLES` (`("1D", "1W", "1M")`) |

## Inputs / outputs
Inputs: raw mode/horizon string or `None`. Outputs: canonical `"short"`/`"long"` strings, interval
seconds (`int`), frame-config dicts, or `(trigger, structure, context)` role tuples.

## Data / state it owns
Stateless pure functions and constants.

## Dependencies
* **Depends on**: `core.analyze_config` (`FUTURES_TIMEFRAMES`, `PREDICT_LONG_TIMEFRAMES`,
  `SPOT_LONG_ROLES`), `core.analyze_prompts` (`_mode_frame_roles`).
* **Depended on by**: `trading/autoscan.py`, `core/analyze.py`, `core/analyze_analysis.py`,
  `api/server.py`, `api/readers.py`.

## Failure modes
* Unknown, missing or non-string values never raise: `normalize_spot_mode` defaults to `"long"`
  (preserving legacy hourly Spot agent behaviour) and `normalize_predict_horizon` defaults to
  `"short"`.
