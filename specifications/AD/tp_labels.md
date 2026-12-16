# AD — `core/tp_labels.py`

## Purpose
Single implementation of the exit-leg selection and `"Không áp dụng"` rule: every new plan closes
**100 % of the position at one model-chosen TP** (`muc_tieu_chot`), while any unused take-profit leg
is labelled `"Không áp dụng"` rather than `"Chưa khớp"`.

## Public API / entry points
| Symbol | Role |
|---|---|
| `NA_LABEL` | `"Không áp dụng"` — exact label rendered for an unused TP leg |
| `plan_tp1_share(plan)` | maps `plan["muc_tieu_chot"]` + `plan["tp2"]` onto stored `tp1_share` (`1.0` for TP1, `0.0` for TP2) |
| `chosen_tp_price(tp1, tp2, tp1_share)` | single exit price (`tp2` when `tp2 > 0` and `tp1_share <= 0`, else `tp1`) |
| `chosen_tp_from_plan(plan)` | convenience wrapper: `chosen_tp_price` driven by `plan_tp1_share(plan)` |
| `tp_legs_not_applicable(has_tp2, tp1_share)` | `(tp1_na, tp2_na)` booleans for API leg-status compatibility |

## `plan_tp1_share(plan)` — the model chooses the exit leg
| plan | `plan_tp1_share` | meaning |
|---|---|---|
| `muc_tieu_chot = "TP1"` | `1.0` | whole position exits at TP1 (`TP2` is `Không áp dụng`) |
| `muc_tieu_chot = "TP2"` with `tp2 > 0` | `0.0` | whole position exits at TP2 (`TP1` is `Không áp dụng`) |
| `tp2` missing / `null` / `<= 0` | `1.0` | no valid TP2 → exits at TP1 (`chosen_tp_price` likewise falls back to `tp1`) |
| choice missing or unknown | `1.0` | safe fallback to TP1 |

## User-facing display: ONE TP
* Telegram (`scheduler/miniapp_telegram.py::_tp_lines`), `render_plan_text` and
  `render_chat_plan_text` all display a single `TP:` line via `chosen_tp_price` /
  `chosen_tp_from_plan`.
* The Mini App `AgentCard` renders one `TP` cell for the chosen leg (`tpRatio === 0` with finite
  `tp2` → TP2, else TP1).
* `tp_legs_not_applicable` remains on `/api/market` and `/api/agent-status` (`tp1_status` /
  `tp2_status`) for backward compatibility:

| stored ratio (`tp1_share`) | TP1 | TP2 |
|---|---|---|
| `0` (all at TP2) | **Không áp dụng** | as stored |
| `1` (all at TP1) | as stored | **Không áp dụng** |
| `0 < share < 1` (legacy split) | as stored | as stored |
| unknown (`None`) | as stored | `Không áp dụng` only when `has_tp2` is false |
| `has_tp2` false | as stored | **Không áp dụng** |

## Dependencies
* **Depends on**: nothing (leaf module).
* **Depended on by**: `api/readers.py`, `scheduler/miniapp_telegram.py`, `core/analyze_prompts.py`,
  `core/analyze_scan.py`, `core/analyze.py`.

## Failure modes
None — pure total functions with no I/O.
