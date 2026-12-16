# UD — TP/SL guard: the ATR SL buffer and the SL budget (A1–A4), with the SPOT variant (S1–S2)

**INVARIANT spec**: [capital_invariant](capital_invariant.md) — the gate table A1–A4 / B1–B4 /
C1–C3 / D1 and the money invariant (`reserved + need ≡ required`).
**UD refs**: [capital_needs](capital_needs.md) (`required = C × max(1, L × 5 %)`),
[futures_flow](futures_flow.md) (where the gates sit in the scan),
[margin_topup](margin_topup.md) (`margin_target == required`).
**AD refs**: [analyze_protection](../AD/analyze_protection.md), [analyze_config](../AD/analyze_config.md),
[analyze_llm](../AD/analyze_llm.md), [trading_protection](../AD/trading_protection.md),
[execution_executor](../AD/execution_executor.md), [scheduler_miniapp_telegram](../AD/scheduler_miniapp_telegram.md).
**Code**: `trading/plan_gates.py` (the ONE place the maths lives),
`core/analyze_protection.py` (the "widen only" primitive), `core/analyze.py`
(the scan call site), `scripts/replay_gates.py` (offline replay).

> **TEMPORARY (owner, 2026-12): the buffer is DISABLED.** `trading/plan_gates.SL_BUFFER_ENABLED`
> is `False`, so every placement path (futures gate, spot gate, manual/chat analysis) sends the
> **model's own SL** and `sl` equals `sl_original`. The buffer maths below is untouched — flip the
> flag back to `True` to restore `SL_final = model_SL ∓ buffer`. The gate tests force the flag on
> (`_gate(..., buffer=True)`) so the maths stays covered; one test asserts the disabled default.

---

## 0. What changed and why (owner's fix package)

The old buffer was a **step function of the entry→TP2 distance**: `< 1.2 % → +3 %`,
`>= 1.2 % → +6 %` (`FUTURES_SL_BUFFER_PCT` / `FUTURES_SL_BUFFER_FAR_PCT` /
`FUTURES_SL_TP2_DISTANCE_PCT`, **deleted** from `core/analyze_config.py`). It measured the
*target*, not the *risk*: a plan with a far TP2 got a wide stop (or, on a short distance, a stop
3 % of price away in a market whose 4H range was already 3 %), and a high-volatility plan could
be placed with a stop the exchange would liquidate before.

The stop is now **volatility-scaled and capped** (the whole buffer is temporarily OFF — see the
callout above):

| id | rule | action |
|---|---|---|
| **A1** | **REMOVED** — `buffer = clamp(ATR7(4H)%, 3 %, 6 %)` is computed only for A2; no volatility veto | never skips |
| **A2** | `SL_final = model_SL ∓ buffer` — **only ever wider**, never tighter (no-op while `SL_BUFFER_ENABLED=False`) | applies when the switch is on |
| **A3** | **REMOVED** — `SL_total%` is telemetry only | never skips |
| **A4** | `ATR7(4H)` unreadable | `buffer = 4 %` fallback (logged once) |

`ATR7(4H)% = atr_7 / close × 100` of the last **closed** 4H candle (`plan_gates.atr_pct_of`),
read from the frames the scan already loaded (`FUTURES_TIMEFRAMES`, no extra REST call).

C1 (trend) and C3 (entry chase) were also removed by the owner: **no gate refuses a plan for
volatility, trend or chase** — only a malformed plan (`code="plan"`) is refused.

A SKIP is **silent for the user** and never a resize (D1, see §5): the plan is not placed, one
`[SCAN_SKIP] … ` line is printed, the reason goes to `auto_scan_logs`, no Telegram message is
sent, and no size is reduced ("70 % of the plan" is not the owner's plan).

---

## Signatures
```python
# trading/plan_gates.py — the maths
atr14_pct(frame) -> float | None
sl_buffer_pct(atr_pct: float | None,
              fallback_pct: float = SL_BUFFER_ATR_FALLBACK_PCT) -> float
spot_sl_buffer_pct(atr_pct: float | None, mode: str | None = None) -> float
widen_sl(sl: float, direction: str, buffer_pct: float) -> float
sl_total_pct(entry: float | None, sl_final: float | None) -> float | None
entry_midpoint(plan: dict) -> float | None
evaluate_futures_plan(direction, plan, frames=None, symbol="",
                      frame_1d=None) -> dict
evaluate_spot_plan(direction, plan, frames=None, symbol="",
                   frame_1d=None, mode=None) -> dict

# core/analyze_protection.py — the "widen only" primitives
_futures_sl_buffer_pct(atr_pct: float | None = None) -> float
_futures_atr14_pct(timeframe_data: dict | None) -> float | None
_apply_futures_sl_buffer(plan: dict | None, atr_pct: float | None = None) -> dict
_spot_sl_buffer_pct(atr_pct: float | None = None, mode: str | None = None) -> float
_apply_spot_sl_buffer(plan: dict | None, atr_pct: float | None = None, mode: str | None = None) -> dict
```

Constants (`trading/plan_gates.py`):
`SL_ATR_PERIOD = 7`, `SL_BUFFER_FLOOR_PCT = 0.03`, `SL_BUFFER_CAP_PCT = 0.06`,
`SL_BUFFER_ATR_FALLBACK_PCT = 0.04`, `SPOT_LONG_ATR_PERIOD = 7`,
`SPOT_LONG_SL_FLOOR_PCT = 0.10`, `SPOT_LONG_SL_CAP_PCT = 0.20`,
`SPOT_LONG_SL_FALLBACK_PCT = 0.10`, `SPOT_SL_BUFFER_ATR_FALLBACK_PCT = 0.04`.

**NO GATE REFUSES A PLAN FOR VOLATILITY, TREND OR CHASE — A1, A3, C1 AND C3 WERE ALL REMOVED.**
The only skip reason left is a malformed plan (`code="plan"`). The buffer itself is temporarily
disabled (`SL_BUFFER_ENABLED = False`), so `sl == sl_original` in production; the maths below is
kept for tests/replay and for flipping the switch back on.

**THE BUFFER IS THE CLAMPED ATR, NOT A MULTIPLE OF IT:**

| Market / «Chế độ» | ATR | Clamp | Unreadable |
|---|---|---|---|
| **Futures** | `ATR7(4H)%` = 28 h | **3 % – 6 %** | 4 % |
| **Spot «Ngắn hạn»** (`short`) | `ATR7(4H)%` = 28 h | **3 % – 6 %** (identical to futures) | 4 % |
| **Spot «Dài hạn»** (`long`) | `ATR7(1D)%` = 7 days | **10 % – 20 %** | 10 % |

A 2 % ATR widens the stop by the 3 % floor, a 7 % ATR by the 6 % cap — never more.

`SL_total% = |entry − SL_final| / entry` is still computed and returned on every verdict for
telemetry (the replay script, `auto_scan_logs`), but **no limit is compared against it**
(`SL_TOTAL_MAX_PCT` no longer exists).

The old `3 × ATR14(4H)%` form was retired with A1: on a 5.45 % ATR it produced a 16.3 % buffer,
and the 7 % A3 budget then refused every such plan (19 of 49 scans on 2026-12-05 died that way).
`core/analyze_config.SPOT_SL_BUFFER_CEILING_PCT = 0.20` is the old `SPOT_SL_BUFFER_PCT` renamed:
the 20 % is the **ceiling**, not the buffer (`SPOT_SL_BUFFER_PCT` stays as a deprecated alias).

---

## Exact formula (Futures)

```
entry_mid = (entry_thap + entry_cao) / 2                 # single edge when only one exists
atr_pct   = ATR7(4H)%                                    # Wilder, last CLOSED candle
buffer    = min(0.06, max(0.03, atr_pct / 100))          # clamp [3 %, 6 %]
            0.04                                         # A4 — atr_pct unreadable
SL_final  = round(model_SL × (1 − buffer), 8)            # LONG  (only widened)
          = round(model_SL × (1 + buffer), 8)            # SHORT (only widened)
sl_total  = |entry_mid − SL_final| / entry_mid           # TELEMETRY — never gated
```

Worked numbers (entry 100, LONG):

| ATR7(4H)% | buffer | model SL | `SL_final` | `SL_total` | outcome |
|---|---|---|---|---|---|
| 0.50 % | **3.00 %** (floor) | 97 | 94.09 | 5.91 % | placed |
| 2.00 % | **3.00 %** (floor) | 98 | 95.06 | 4.94 % | placed |
| 4.50 % | 4.50 % | 97 | 92.64 | 7.36 % | placed (SL_total is telemetry) |
| 6.00 % | 6.00 % | 97 | 91.18 | 8.82 % | placed |
| 7.00 % | **6.00 %** (cap) | 99.5 | 93.53 | 6.47 % | placed |
| 15.60 % | **6.00 %** (cap) | 95 | 89.30 | 10.70 % | placed |
| unreadable | **4.00 %** (A4) | 97 | 93.12 | 6.88 % | placed |

`plan["sl_original"]` always keeps the model's value; `plan["sl"]` carries `SL_final`, so the
executor, the ledger and the Mini App all show the stop that will really be used.

---

## The 5 % notional requirement and the 4.5 % pre-placement SL guard

A stop wider than the liquidation distance is decoration: the exchange closes the position before
the SL triggers, so the loss is a liquidation with no explainable PnL row.

* The wallet requirement is `required = C × max(1, L × 5 %)` = **5 % of the notional**
  (`execution/executor.required_balance_usdt`, `FUTURES_BALANCE_RISK_PCT = 0.05`), and the
  isolated-margin top-up pumps the position to `required`
  (`margin_target == required`, [margin_topup](margin_topup.md)).
* Funding a `C × L` notional with `notional × 5 %` of margin is an **effective leverage of
  20×** at every entry leverage ≥ 20 (`notional / required = 1 / 0.05`), i.e. the position is
  liquidated once price moves ≈ `5 %` against it — **≈ 4.5–4.6 % of entry price** once the
  maintenance-margin requirement (≈0.4–0.5 % on majors) is taken off.
* Model decides first, Python filters afterwards: neither prompt mentions leverage (`20x`) or the
  `4.5 %` cap. After the LLM outputs a Futures plan, `_auto_scan_futures` (`core/analyze.py`) checks
  `|entry_price − sl| / entry_price > 4.5 %` (`FUTURES_MAX_SL_DISTANCE_PCT = 0.045`) and **silently
  skips** the slot (`stage="sl_distance"`, `status="skipped"`, `send=False`), while
  `_auto_execute_plan` (`core/analyze_scan.py`) and `place_futures_plan` (`execution/orders.py`)
  enforce the same `4.5 %` guard before any exchange order as defense-in-depth.
* Up to `L = 20` (`L × 5 % ≤ 1`) `required = C`: e.g. `100 @ x20 → 100`.
* Inside `plan_gates.py`, `SL_total` remains telemetry and the reviewer's hard rules include no ATR
  volatility veto (`ATR14(4H)% > 2.2 % → REJECT` was removed with A1).

---

## Exact formula (Spot) — mode-aware buffer, no veto, no liquidation rule

The spot buffer follows the agent's «Chế độ» (and is a no-op while `SL_BUFFER_ENABLED=False`):

```
spot "short" (or unset) : atr_pct = ATR7(4H)%              # last closed 4H candle
                          buffer  = clamp(atr_pct/100, 3 %, 6 %)
                          unreadable -> 4 %
spot "long"             : atr_pct = ATR7(1D)%              # 7-day average
                          buffer  = clamp(atr_pct/100, 10 %, 20 %)
                          unreadable -> 10 %
SL_final = round(model_SL × (1 − buffer), 8)              # BUY only (spot never SHORTs)
sl_total = |entry_mid − SL_final| / entry_mid              # telemetry only, never gated
```

* **No buffer veto** (the old 20 % ceiling was retired) and **no A3** (`sl_total_gated=False`).
* **C1 and C3 are removed** on spot exactly like futures.
* The frame read matches the mode: short reads 4H from `timeframe_data`, long reads 1D from
  `timeframe_data["1D"]` when present, else the cached `load_daily_frame` (≤1 read/symbol/hour).

---

## Pre/postconditions
* Pre: `plan` may be `None` → returns `{}`/`plan` unchanged; direction is normalised
  (`BUY`/`LONG`, spaces/dashes → `_`).
* Pre: `atr_pct` is the mode-relevant ATR% as a **percentage number** (`1.27` means 1.27 %).
  `None`, `NaN`, `<= 0` or a non-frame → A4 / mode fallback.
* Post (placed): `sl_original` present whenever `sl` was a number; when the buffer switch is ON
  `sl` is finite and strictly wider than `sl_original` in the losing direction; with the switch
  OFF `sl == sl_original`. TP1/TP2 and every other key are untouched (the dict is copied).
* Post (skipped): nothing is placed, no size is reduced, `auto_scan_signals` gets no row; the
  reason lands in `auto_scan_logs` and one `[SCAN_SKIP] … ` line is printed (D1).
* Direction `NO_TRADE` / missing, a missing SL or an unreadable entry → the plan is refused
  (`code="plan"`), never placed with an invented level.

---

## Invariants (money)
1. When enabled, the buffered SL is **always** further from the entry than the model's SL —
   never closer (`widen_sl` clamps to the model value). With `SL_BUFFER_ENABLED=False`, the
   order carries the model's own SL unchanged (`sl == sl_original`).
2. The wallet requirement is `required = C × max(1, L × 5 %)` (Futures) / `C` (Spot). Before order
   placement on Futures, `_auto_execute_plan` and `place_futures_plan` abort any order with
   `|entry_price − sl| / entry_price > 4.5 %` (`FUTURES_MAX_SL_DISTANCE_PCT = 0.045`).
3. No buffer veto exists on either market; the shared floor/cap only shape the buffer when the
   switch is ON (`3–6 %` short/futures, `10–20 %` spot long).
4. The executor, the ledger (`auto_scan_signals.sl`) and the Telegram message all carry the
   **placed** SL; `sl_original` is kept for reporting.
5. Rounding is 8 decimals — no float drift that could flip a STOP_MARKET trigger side.
6. A gate never adds a REST call to a scan cycle: 4H/1H come from `timeframe_data`, the 1D frame
   for spot "long" is cached for 1 h (`plan_gates.load_daily_frame`).
7. Spot `SL_total` is printed/logged, never compared with a limit (`sl_total_gated = False` on
   every spot verdict).

---

## Error behaviour
* ATR unreadable (missing column, `NaN`, `0`, a stub frame) → **4 % fallback** (spot short) /
  **10 % fallback** (spot long), one `[SL_BUFFER] …` log line; no gate skips the plan.
* `_num` refuses non-numeric/`NaN`/`inf` → `None` → the plan is refused (`code="plan"`) rather
  than placed with an invented level.
* No exception escapes: the gates run **before** any exchange interaction, so a bad plan is
  caught in Python rather than at order placement.

---

## Where it runs
| path | call site |
|---|---|
| Auto Scan (futures) | `core/analyze.py` `_evaluate_futures_plan_gates` → `_auto_scan_futures` (before the money gates and placement) |
| Auto Scan (spot) | `core/analyze.py` `_evaluate_spot_plan_gates` → `auto_scan_symbol_for_user` (`plan_gates.evaluate_spot_plan`) |
| Manual analysis (futures) | `core/analyze_analysis.py` `_analyze_symbol_futures` → `_apply_futures_sl_buffer(plan, atr_pct=_futures_atr14_pct(timeframe_data))` |
| Manual Spot & Predictions tab (`analyze_symbol("spot")` / `predict_chat_analysis`) | **not buffered** — whatever SL/Entry/TP the LLM returns goes straight to the user after SL/Entry/TP geometry validation (`validate_plan` / `validate_chat_plan`) |
| Offline replay | `scripts/replay_gates.py` (replays closed **futures** plans offline) |

Note the manual paths are **not** gated (no slot to skip, nothing is placed) — exactly like the
futures manual path, they only apply the buffered SL.

---

## Tests
* `tests/test_plan_gates.py` — the clamped-ATR buffer maths (ATR7 3 %–6 %, 4 % fallback),
  `widen_sl` never tightening, the temporarily-disabled default (`SL_BUFFER_ENABLED is False`
  → `sl == sl_original`), A1/A3/C1/C3 never skipping, B1 `0.05` requirement + `0.045` SL cap.
* `tests/test_plan_gates.py` — the **spot** variant (S1/S2): short = futures formula, long =
  `clamp(ATR7(1D)%, 10 %, 20 %)` with 10 % fallback, no buffer veto, no trend/chase gate, and
  `SL_total` **never** gating a spot plan, plus the wiring assertions on
  `analyze.auto_scan_symbol_for_user`.
* `tests/test_futures.py` — `::test_futures_sl_buffer_changes_only_sl`,
  `::test_sl_buffer_rounds_float_residue`, `::test_futures_sl_buffer_scales_with_atr`,
  `::test_futures_sl_buffer_never_tightens`, `::test_futures_sl_buffer_tp1_and_tp2_are_untouched`,
  `::test_spot_sl_buffer_changes_only_sl`.
* `tests/test_it_autoscan_order.py` — the full pipeline on `_gate_frames()` so a plan can reach
  placement through the gates.
* Spec for the test file: [Testing/test_plan_gates](../Testing/test_plan_gates.md).
