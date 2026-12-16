# AD — `core/analyze_utils.py`

## Purpose
Small pure helpers shared by the whole backend: UTC clock, ISO timestamps, Vietnam-time
formatting, adaptive number formatting and the startup endpoint banner.

## Public API / entry points
| Symbol | Role |
|---|---|
| `utc_now()` | timezone-aware UTC `datetime` |
| `iso(dt)` | UTC ISO-8601 string used for DB timestamps |
| `parse_utc_datetime(value)` | tolerant ISO/timestamp parser (naive → UTC, invalid → `None`) |
| `format_vn_datetime(value)` | `"HH:MM ngày dd/mm/YYYY"` in `VN_TZ` (`"-"` when empty/unparseable) |
| `fmt(v, decimals=None)` | `"N/A"` for `None`/booleans/`NaN`/`inf`/non-numeric input; adaptive price precision (`>=100` → 2dp, `>=1` → 4dp, `<1` → 8dp) or fixed `decimals` |
| `macd_momentum_text(hist, decimals=4)` | plain-language Vietnamese MACD histogram description |
| `_truncate_text(text, limit=600)` | prompt/log string truncation |
| `_log_market_mode_banner()` | prints configured live Binance endpoints once at import time |

## Inputs / outputs
Numbers, strings, `datetime`. Outputs are strings or `datetime | None` — `fmt` returns `"N/A"`,
`format_vn_datetime` returns `"-"`, and `parse_utc_datetime` returns `None` on invalid input.

## Data / state it owns
None. The banner runs once at import and prints `execution.executor.FUTURES_API_BASE` and
`SPOT_API_BASE`.

## Dependencies
* **Depends on**: `math`, `numpy`, `core.analyze_config` (`VN_TZ`, live host constants), lazily
  `execution.executor`.
* **Depended on by**: `core/analyze_*.py`, `trading/*`, `scheduler/miniapp_telegram.py`,
  `storage/evaluation_store.py`.

## Failure modes
* Any failure inside the import-time banner is swallowed so an import error never prevents boot.
* `fmt` safely handles `None`, `bool`, `np.nan`, `np.float32("nan")`, `±inf` and non-numeric strings
  without raising.
