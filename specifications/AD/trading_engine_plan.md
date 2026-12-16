# AD — `trading/engine_plan.py`

## Purpose
Turns raw model output into a structured plan: JSON extraction, numeric normalisation, geometry
helpers (entry range, fill price, realized R multiple), horizon parsing and the Predictions-tab
geometry validator (`validate_chat_plan`).

## Public API / entry points
| Symbol | Role |
|---|---|
| `parse_prediction_from_output(output)` | raw model text → normalised plan dict |
| `_extract_json_object(text)` | extracts first balanced JSON object |
| `_num_or_none(value)` | tolerant finite-float coercion (rejects booleans, `NaN`, `inf`) |
| `_entry_price(direction, entry_low, entry_high, fill_price=None)` | LONG uses upper edge (`entry_cao`), SHORT uses lower edge (`entry_thap`) |
| `_entry_touched(direction, low, high, candle_high, candle_low)` / `_price_in_entry_range(price, low, high)` | entry-zone hit checks |
| `_calc_rr(direction, entry_price, sl, outcome_price, result)` | realized R multiple |
| `_compat_lifecycle_status(result, action=None)` | maps result/action to `PENDING_ENTRY` / `ENTRY_FILLED` / `CLOSED` |
| `parse_predict_horizon(text)` | normalises `"short"` / `"long"` and Vietnamese variants (`"ngắn hạn"`, `"dài hạn"`, …) |
| `validate_chat_plan(plan)` | Predictions-tab Spot BUY geometry check (`0 < sl < entry_thap <= entry_cao < tp1`, `tp2 > tp1` if present, and valid `muc_tieu_chot`) |
| `_range_low_high`, `_extract_legacy_confidence` | range and legacy confidence helpers |

## Inputs / outputs
Input: raw LLM string or parsed dict. Output: dict with `quyet_dinh`, `entry_thap`, `entry_cao`,
`sl`, `tp1`, `tp2`, `confidence`, `ly_do` and compatible lifecycle fields (prices are `float` or
`None`).

## Data / state it owns
None (pure functions).

## Dependencies
* **Depends on**: standard library (`json`, `math`, `re`, `unicodedata`) only.
* **Depended on by**: `trading/lifecycle.py`, `core/analyze_analysis.py`, `core/analyze_scan.py`,
  `core/analyze_llm.py`, `core/analyze.py`, `api/server.py`.

## Failure modes
* Missing/unparseable JSON yields `None` / empty fields caught by `validate_plan` or
  `validate_chat_plan` (converted to `NO_TRADE` or logged via `log_hidden_rejection`, never placed).
* `_calc_rr` returns `None` when direction/entry/SL are unusable so `rr_result` stays `NULL`.
* `validate_chat_plan` never raises: returns the first human-readable geometry error string or
  `None` when valid.
