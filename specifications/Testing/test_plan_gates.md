# Testing — the owner's pre-placement gates (buffer, B1/B3, removed C1/C3, spot S1/S2)

**Validates**: [UD tp_sl_guard](../UD/tp_sl_guard.md) (the buffer maths and the spot variant S1–S2),
[UD capital_invariant](../UD/capital_invariant.md) (§1b gate table, the 5 % relation),
[UD capital_needs](../UD/capital_needs.md) (`required = C × max(1, L × 5 %)`),
[UD futures_flow](../UD/futures_flow.md) (C1/C3 removal),
[UD spot_flow](../UD/spot_flow.md) (the spot gates + reviewer columns),
[UD margin_topup](../UD/margin_topup.md) (`margin_target == required`),
[AD analyze_llm](../AD/analyze_llm.md) (C2 veto),
[AD analyze_protection](../AD/analyze_protection.md),
[AD scheduler_miniapp_telegram](../AD/scheduler_miniapp_telegram.md) (D1).

## Covered
The clamped-ATR buffer (temporarily disabled by default), A2 widen-only, the removal of
A1/A3/C1/C3, the reviewer PASS/REJECT veto, and the money relation that makes the package
coherent (`required = C × max(1, L × 5 %)` / pump target + 4.5 % pre-placement SL guard). Every case is pure: frames are built
in memory, so **no test reaches Binance** — the daily frame read is stubbed by
`tests/conftest.py::_no_live_daily_frame`, which also calls `plan_gates.reset_caches()` between
tests.

## `tests/test_plan_gates.py`
| id | given → when → then |
|---|---|
| buffer-formula | `sl_buffer_pct` = `clamp(ATR7%, 3 %, 6 %)` (1 % → floor 3 %, 4.5 % → 4.5 %, 9 % → cap 6 %); `None`/`NaN`/`0` → **4 %** fallback |
| buffer-disabled-default | `plan_gates.SL_BUFFER_ENABLED is False`; every placement path uses the model's own SL (`sl == sl_original`) and the gate reason carries `[buffer TẮT — dùng SL gốc]` |
| widen-only (A2) | with the switch forced ON, a zero/negative buffer or unknown direction never tightens the SL (`97 → 94.09` LONG, `103 → 106.09` SHORT, `NO_TRADE` unchanged) |
| entry-and-total | `entry_midpoint` = `(entry_thap + entry_cao) / 2`; `sl_total_pct` = `|entry − SL_final| / entry` (telemetry only) |
| no-volatility-veto | a wide ATR never returns `code="sl_buffer"`/`sl_total`; A1 and A3 are removed |
| malformed-plan | missing SL, `BUY` on futures, or `NO_TRADE` → `code="plan"`, nothing placed |
| C1-removed | a counter-trend SHORT and a LONG against a 1D DOWN both return `code="ok"`; `structure_4h` reported, `trend_line` is `None`; `trend_conflict` survives for telemetry/tests |
| C3-removed | an entry far from EMA20(1H) and a 6-candle impulse return `code="ok"`; helpers survive for telemetry |
| C2-reject / pass / missing / reduce | reviewer REJECT refuses even a 50/50 score; PASS follows the score; missing verdict is not an error; REDUCE is treated as REJECT (never resize) |
| C2-ledger-columns / db-reason | `_review_verdict_fields` and `_review_rejection_reason` payloads |
| B1-required | `required_balance_usdt(C=100, L)` = `C × max(1, L × 0.05)`; `FUTURES_BALANCE_RISK_PCT == 0.05`; effective requirement / notional = 5 % (20×) for `L ≥ 20` |
| margin_target == required | for `L ≥ 20`: `required == notional × 5 %`, `notional / required == 20×`; the pump target equals `required`; `FUTURES_MAX_SL_DISTANCE_PCT == 0.045` |
| B3-drop-not-resize | `_futures_plan_preflight` with insufficient wallet → a `[SCAN_SKIP] … (B3)` reason that says `KHÔNG giảm khối lượng` (e.g. available 120 < required 180); exact cover → `None`; no cached read → `None` |

## The SPOT variant (S1–S2) — the same file
Every case goes through `trading.plan_gates.evaluate_spot_plan` (helper `_spot_gate`), i.e. the
**same** function the spot scan calls through `core/analyze._evaluate_spot_plan_gates`.

| id | given → when → then |
|---|---|
| spot-short-buffer | `spot_sl_buffer_pct(atr, "short")` = futures formula (`1 % → 3 %`, `3 % → 3 %`, `4.5 % → 4.5 %`, `6 % → 6 %`, `9 % → 6 %`, unreadable → 4 %) |
| spot-long-buffer | `spot_sl_buffer_pct(atr, "long")` = `clamp(ATR7(1D)% / 100, 10 %, 20 %)` (`3 % → 10 %`, `14 % → 14 %`, `35 % → 20 %`, unreadable → 10 %) |
| spot-frame-selection | "long" reads the **1D** frame for the buffer, "short" reads the **4H** frame |
| spot-no-buffer-veto | any ATR (including 20 %+) returns `ok=True`; the old S1 ceiling skip is gone |
| spot-trend-gone / chase-gone | C1 and C3 no longer skip (`code="ok"`) |
| spot-no-A3 | `SL_total` is measured; `sl_total_gated is False` on every verdict; even a 50 % stop passes |
| spot-widen-only | with the switch forced ON: ATR 3 % → `98 → 89.18` (`×0.91`), `sl_original = 98`, TP untouched |
| spot-malformed | missing SL / `NO_TRADE` → `code="plan"` |
| spot-wiring | `analyze.auto_scan_symbol_for_user` calls `_evaluate_spot_plan_gates` and carries `reviewer_verdict`/`reviewer_reason`; with `SL_BUFFER_ENABLED=True` the widened SL comes back (`97 × 0.97` at 1 % ATR) |

## Extended in the existing files
| file | what changed |
|---|---|
| `tests/test_futures.py` | `::test_futures_sl_buffer_changes_only_sl`, `::test_sl_buffer_rounds_float_residue`, `::test_futures_sl_buffer_scales_with_atr`, `::test_futures_sl_buffer_never_tightens`, `::test_futures_sl_buffer_tp1_and_tp2_are_untouched`; spot cases `::test_spot_sl_buffer_changes_only_sl`, `::test_sl_buffer_rounds_float_residue` (fallback) |
| `tests/test_it_autoscan_order.py` | `_gate_frames()` gives the pipeline a readable ATR on the 4H frame and flat 1H candles so full-placement tests still reach `place_*`; also pins `test_it_futures_sl_over_4_5_pct_from_entry_aborts_order` (`> 4.5 %` LONG/SHORT aborted, `4.5 %` placed, Spot `> 4.5 %` allowed) |
| `tests/test_plan_reviewer.py` | reviewer `verdict="OFF"` / `reason=""` keys; hard rule set = `invalid_level_geometry` |
| `tests/conftest.py` | `_no_live_daily_frame` — autouse stub for `plan_gates.load_daily_frame` + cache reset per test |
| `tests/test_margin_topup_once.py` | `margin_target` frozen at entry at `C × max(1, L × 5 %)`; partial fill re-freezes the FILLED size; config edit after funding cannot move it |
| `tests/test_tp_choice_and_structure.py` / `tests/test_reviewer_and_tp2_policy.py` | prompt contract (`muc_tieu_chot`, SL outside swing, Room-to-Run, anti-lazy TP2), validator rules, reviewer dynamic roles + hard rule `invalid_level_geometry` |

## Command
```bash
python -m pytest tests/test_plan_gates.py -q
```

## Execution flow
1. `_flat_frame()` / `_uptrend_zigzag()` / `_candles()` build the 4H / 1H / 1D frames in memory
   (`atr_7` / `atr_14`, `ema_*`, OHLC); `_plan()` builds the plan dict the planner returns.
2. `_gate(..., buffer=True)` forces `SL_BUFFER_ENABLED=True` for the maths cases (restores the
   previous default in `finally`); the default test asserts the flag is `False`.
3. `_gate()` calls `trading.plan_gates.evaluate_futures_plan` — the **same** function the scan
   uses (`core/analyze._evaluate_futures_plan_gates` is a thin wrapper). `_spot_gate()` does the
   same for `evaluate_spot_plan`.
4. Assertions inspect the verdict dict (`ok`, `code`, `buffer_pct`, `atr_fallback`, `sl_final`,
   `sl_total_pct`, `reason`) and the returned `plan`.
5. The C2 cases drive `core.analyze._openrouter_review_plan` through a canned Decisions API
   answer; the money cases use `execution.executor.required_balance_usdt` and
   `core.analyze._futures_plan_preflight` with mocked balance.
