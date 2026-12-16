# AD — `trading/plan_validator.py`

## Purpose
Hard geometric validation of a parsed plan before any order can be placed or saved. Pure function,
no I/O — stops malformed or inverted plans immediately.

## Public API / entry points
* `validate_plan(plan, facts)` → `list[str]` of human-readable errors (`[]` when valid). `facts` is
  accepted for caller parity across Futures and Spot.
* `_num(value)` — tolerant finite-float parser (strips thousands separators, rejects booleans,
  `NaN`, `inf`).

## Inputs / outputs
Input plan keys: `quyet_dinh` (`LONG` / `SHORT` / `BUY` / `NO_TRADE`, case/space/dash tolerant),
`entry_thap`, `entry_cao`, `sl`, `tp1`, `tp2`, `muc_tieu_chot` (`"TP1"` / `"TP2"`). Output: ordered
`list[str]` of errors.

## Rules enforced
1. Decision must be one of `LONG`, `SHORT`, `BUY`, `NO_TRADE`.
2. `NO_TRADE` short-circuits to `[]`.
3. `entry_thap`, `entry_cao`, `sl`, `tp1` must parse as finite numbers.
4. All present prices `> 0`.
5. `entry_thap <= entry_cao`.
6. `LONG` / `BUY`: `sl < entry_thap`, `entry_cao < tp1`, and `tp2 > tp1` when `tp2` is present.
7. `SHORT`: `sl > entry_cao`, `entry_thap > tp1`, and `tp2 < tp1` when `tp2` is present.
8. `muc_tieu_chot`:
   * missing/blank → accepted for backward compatibility (`plan_tp1_share` falls back to `TP1`);
   * any explicit value other than `TP1` / `TP2` → error;
   * `"TP2"` with `tp2` missing/`null` → error `"muc_tieu_chot là TP2 nhưng tp2 đang trống."`.

## Data / state it owns
None — stateless.

## Dependencies
* **Depends on**: `math` only.
* **Depended on by**: `core/analyze.py` (Spot & Futures Auto Scan), `core/analyze_analysis.py`
  (`analyze_symbol` & `_analyze_symbol_futures`), alongside its Predictions sibling
  `trading/engine_plan.py::validate_chat_plan`.

## Failure modes
* Never raises: malformed inputs become error strings.
* Failed plans are logged via `log_hidden_rejection` (`[TEOPARD_TECHNICAL_REJECT]`) / `auto_scan_logs`
  (or converted to `NO_TRADE` on manual paths) and are **never** stored as trade rows or sent to the
  exchange.
