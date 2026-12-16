"""The owner's pre-placement gates (A1–A4, C1, C3) and the reviewer veto (C2).

Specs: `specifications/UD/tp_sl_guard.md` (A1–A4), `specifications/UD/capital_invariant.md`
(B/E gates, the 7 % SL budget vs the 8 % notional requirement), `specifications/UD/
capital_needs.md` (`required = C × max(1, L × 9 %)`), `specifications/UD/futures_flow.md`
(C1/C3), `specifications/UD/margin_topup.md` (`margin_target == required`) and
`specifications/Testing/test_plan_gates.md` (this file's contract).

Every case here is PURE: the frames are built in memory, so nothing reaches Binance
(`tests/conftest.py::_no_live_daily_frame` already stubs the one extra 1D read).
"""

import pytest

from core import analyze
from execution import executor
from trading import plan_gates


# ─── frame builders ──────────────────────────────────────────────────────────────────────
def _flat_frame(close=100.0, atr_pct=1.0, rows=30, **extra):
    """A 4H/1H frame with flat candles, a readable `atr_14` and EMAs = close (nothing fires)."""
    import pandas as pd

    atr = close * atr_pct / 100.0 if atr_pct is not None else None
    data = {
        "open": [close] * rows,
        "high": [close + (atr or 0) / 2] * rows,
        "low": [close - (atr or 0) / 2] * rows,
        "close": [close] * rows,
        "ema_20": [close] * rows,
        "ema_50": [close] * rows,
    }
    if atr is not None:
        data["atr_14"] = [atr] * rows
    data.update(extra)
    return pd.DataFrame(data)


def _uptrend_zigzag(close=140.0, rows=30):
    """A 4H frame with a strictly rising HH/HL swing structure (see `pivot_points`).

    Swing highs land on the indices ≡ 2 (mod 5) and swing lows on those ≡ 0 (mod 5), each
    higher than the previous one → `swing_structure` = `"HH_HL"`.
    """
    import pandas as pd

    high, low, closes = [], [], []
    for index in range(rows):
        mid = 100.0 + 2.0 * index
        high.append(mid + (6.0 if index % 5 == 2 else 0.0))
        low.append(mid - (6.0 if index % 5 == 0 else 0.0))
        closes.append(mid)
    return pd.DataFrame({
        "open": closes, "high": high, "low": low, "close": closes,
        # A quiet ATR on purpose: the buffer must reach the 3 % floor here so the C1 cases are
        # decided by the TREND and not by an A1 skip (which would run first).
        "atr_14": [0.5] * rows,
        # close > EMA50 on purpose: that is half of the C1 SHORT block.
        "ema_20": [c * 0.98 for c in closes],
        "ema_50": [c * 0.99 for c in closes],
    })


def _candles(bullish: int, bearish: int, price=100.0, rows_extra=1):
    """A 1H frame of `bullish` green candles then `bearish` red ones (+1 still-running candle)."""
    import pandas as pd

    opens, closes = [], []
    for _ in range(bullish):
        opens.append(price)
        closes.append(price + 1.0)
    for _ in range(bearish):
        opens.append(price)
        closes.append(price - 1.0)
    opens.append(price)
    closes.append(price)            # the running candle: `closed_frame` drops it
    return pd.DataFrame({
        "open": opens, "high": [max(o, c) for o, c in zip(opens, closes)],
        "low": [min(o, c) for o, c in zip(opens, closes)], "close": closes,
        "ema_20": [price] * len(opens),
    })


def _plan(direction="LONG", entry=(100.0, 100.0), sl=97.0, tp1=105.0, tp2=110.0):
    return {"quyet_dinh": direction, "entry_thap": entry[0], "entry_cao": entry[1],
            "sl": sl, "tp1": tp1, "tp2": tp2}


def _gate(direction="LONG", plan=None, frame_4h=None, frame_1h=None, frame_1d=None,
          buffer=True):
    frames = {"4H": frame_4h if frame_4h is not None else _flat_frame(),
              "1H": frame_1h if frame_1h is not None else _flat_frame(rows=12)}
    prev = plan_gates.SL_BUFFER_ENABLED
    plan_gates.SL_BUFFER_ENABLED = buffer
    try:
        return plan_gates.evaluate_futures_plan(
            direction, plan if plan is not None else _plan(direction), frames,
            symbol="TESTUSDT", frame_1d=frame_1d)
    finally:
        plan_gates.SL_BUFFER_ENABLED = prev


# ─── A1 / A2 / A4 — the buffer ──────────────────────────────────────────────────────────
def test_buffer_is_the_clamped_atr_not_a_multiple_of_it():
    """The owner's formula: `buffer = clamp(ATR7, 3 %, 6 %)` — the ATR itself, no multiplier."""
    # Below the floor → 3 %.
    assert plan_gates.sl_buffer_pct(0.5) == pytest.approx(0.03)
    assert plan_gates.sl_buffer_pct(2.00) == pytest.approx(0.03)
    # Inside the band → the ATR value verbatim.
    assert plan_gates.sl_buffer_pct(3.50) == pytest.approx(0.035)
    assert plan_gates.sl_buffer_pct(4.50) == pytest.approx(0.045)
    # Above the cap → 6 %.
    assert plan_gates.sl_buffer_pct(6.00) == pytest.approx(0.06)
    assert plan_gates.sl_buffer_pct(7.00) == pytest.approx(0.06)
    assert plan_gates.sl_buffer_pct(15.60) == pytest.approx(0.06)
    assert plan_gates.SL_ATR_PERIOD == 7
    assert not hasattr(plan_gates, "ATR_BUFFER_MULTIPLIER")


def test_atr14_pct_is_atr_over_close_of_the_last_closed_candle():
    """The last ROW of the frame is the still-running candle: it must not be read."""
    import pandas as pd

    frame = pd.DataFrame({"close": [100.0, 100.0, 100.0], "atr_14": [1.0, 2.0, 99.0]})
    assert plan_gates.atr_pct_of(frame, 14) == pytest.approx(2.0)


def test_atr7_is_derived_from_the_candles_own_high_low_close():
    """The 7-candle ATR is computed here (no `atr_7` column exists upstream)."""
    import pandas as pd

    rows = []
    for i in range(10):
        rows.append({"high": 101.0, "low": 99.0, "close": 100.0})
    frame = pd.DataFrame(rows)
    # TR = 2.0 every candle → Wilder ATR converges to 2.0, /close(100) → 2 %.
    assert plan_gates.atr_pct_of(frame, 7) == pytest.approx(2.0)


def test_atr_unreadable_falls_back_to_four_pct():
    """A4 — no `atr_14` column / NaN / 0 / a non-frame → the 4 % fallback, never a crash."""
    assert plan_gates.atr14_pct(_flat_frame(atr_pct=None)) is None
    assert plan_gates.atr14_pct(None) is None
    assert plan_gates.atr14_pct("not a frame") is None
    assert plan_gates.sl_buffer_pct(None) == pytest.approx(0.04)
    assert plan_gates.sl_buffer_pct(float("nan")) == pytest.approx(0.04)
    assert plan_gates.sl_buffer_pct(0.0) == pytest.approx(0.04)
    assert plan_gates.sl_buffer_pct(-1.5) == pytest.approx(0.04)


def test_widen_sl_only_ever_widens():
    """A2 — a zero/negative buffer or an unknown direction can never tighten the stop."""
    assert plan_gates.widen_sl(97.0, "LONG", 0.03) == pytest.approx(94.09)
    assert plan_gates.widen_sl(103.0, "SHORT", 0.03) == pytest.approx(106.09)
    assert plan_gates.widen_sl(97.0, "LONG", 0.0) == 97.0
    assert plan_gates.widen_sl(97.0, "LONG", -0.5) == 97.0
    assert plan_gates.widen_sl(97.0, "NO_TRADE", 0.03) == 97.0
    assert plan_gates.widen_sl(None, "LONG", 0.03) is None


def test_sl_total_is_the_distance_from_the_entry_midpoint():
    """A3 input — `|entry − SL_final| / entry`, with the midpoint of the entry range."""
    assert plan_gates.entry_midpoint({"entry_thap": 99.0, "entry_cao": 101.0}) == pytest.approx(100.0)
    assert plan_gates.entry_midpoint({"entry_thap": 99.0}) == pytest.approx(99.0)
    assert plan_gates.entry_midpoint({"entry_cao": 101.0}) == pytest.approx(101.0)
    assert plan_gates.sl_total_pct(100.0, 93.0) == pytest.approx(0.07)
    assert plan_gates.sl_total_pct(100.0, None) is None
    assert plan_gates.sl_total_pct(0.0, 93.0) is None


# ─── A1 (removed) / A3 — the SKIP rules ─────────────────────────────────────────────────
def test_the_sl_buffer_is_temporarily_disabled_so_orders_use_the_model_sl():
    """Owner request (2026-12): place the order at the MODEL's SL, not the widened stop.

    The buffer maths stays (its tests force `SL_BUFFER_ENABLED = True`); the DEFAULT is off.
    """
    assert plan_gates.SL_BUFFER_ENABLED is False
    fut = _gate("LONG", frame_4h=_flat_frame(atr_pct=4.0),
                plan=_plan("LONG", sl=97.0), buffer=False)
    assert fut["sl_final"] == pytest.approx(97.0)
    assert fut["plan"]["sl"] == pytest.approx(97.0)
    assert fut["plan"]["sl_original"] == pytest.approx(97.0)
    assert "buffer TẮT" in fut["reason"], fut["reason"]

    sp = _spot_gate("BUY", plan=_plan("BUY", sl=98.0),
                    frame_4h=_flat_frame(atr_pct=4.0), buffer=False)
    assert sp["sl_final"] == pytest.approx(98.0)
    assert sp["plan"]["sl"] == pytest.approx(98.0)


def test_a_wide_atr_buffer_never_skips_the_slot_any_more():
    """A1 was REMOVED: a wide ATR must never veto a plan.

    The buffer is now `clamp(ATR7, 3 %, 6 %)`, so an extreme ATR still yields a 6 % buffer — and
    that plan reaches A2/A3 instead of being dropped. Previously the bot could be out of the
    market for 5.8 consecutive days because ATR14(4H) is a 56-hour mean.
    """
    verdict = _gate("LONG", frame_4h=_flat_frame(atr_pct=9.0), plan=_plan("LONG", sl=99.5))
    assert verdict["code"] == "ok", verdict["reason"]
    assert verdict["buffer_pct"] == pytest.approx(0.06), "clamped to the 6 % cap"
    assert verdict["sl_final"] == pytest.approx(99.5 * (1 - 0.06))
    # SL_total is telemetry now — measured, but never compared with a budget.
    assert verdict["sl_total_pct"] == pytest.approx(1 - 99.5 * 0.94 / 100.0)


def test_a_buffer_below_the_floor_is_lifted_to_three_pct():
    """A calm ATR (0.5 %) still widens the stop by the 3 % floor — never less."""
    verdict = _gate("LONG", frame_4h=_flat_frame(atr_pct=0.5), plan=_plan("LONG", sl=99.0))
    assert verdict["code"] == "ok", verdict["reason"]
    assert verdict["buffer_pct"] == pytest.approx(0.03)


def test_a3_is_gone_so_a_wide_stop_no_longer_refuses_a_futures_plan():
    """A3 was REMOVED: a stop far past 7 % still places, and `SL_total` is only telemetry."""
    verdict = _gate("LONG", frame_4h=_flat_frame(atr_pct=1.0), plan=_plan("LONG", sl=95.0))
    assert verdict["code"] == "ok", verdict["reason"]
    # 5 % model distance + 3 % floor = ~7.85 % — over the old 7 % budget, accepted now.
    assert verdict["sl_total_pct"] == pytest.approx(1 - 95.0 * 0.97 / 100.0)
    assert verdict["sl_total_pct"] > 0.07
    assert verdict["plan"]["sl"] == pytest.approx(95.0 * 0.97)


def test_no_atr_value_can_ever_skip_a_futures_plan_any_more():
    """A1 and A3 are both gone: NO ATR value and NO stop distance can refuse a plan."""
    for atr in (0.5, 1.0, 1.8, 2.0, 2.5, 3.5, 5.0, 9.0, 20.0):
        verdict = _gate("LONG", frame_4h=_flat_frame(atr_pct=atr), plan=_plan("LONG", sl=99.5))
        assert verdict["code"] == "ok", (atr, verdict["reason"])
    # An absurdly wide stop still places too.
    absurd = _gate("LONG", frame_4h=_flat_frame(atr_pct=9.0), plan=_plan("LONG", sl=60.0))
    assert absurd["code"] == "ok", absurd["reason"]
    assert absurd["sl_total_pct"] > 0.35


def test_sl_total_is_measured_but_never_gates():
    """`SL_total` stays in the verdict for telemetry (replay/logs) with no limit attached."""
    assert not hasattr(plan_gates, "SL_TOTAL_MAX_PCT"), "the 7 % budget was removed"
    wide = _gate("LONG", frame_4h=_flat_frame(atr_pct=0.5), plan=_plan("LONG", sl=95.0))
    assert wide["ok"] is True
    assert wide["sl_total_pct"] == pytest.approx(1 - 95.0 * 0.97 / 100.0)


def test_a_plan_inside_the_budget_keeps_its_widened_sl():
    """A1–A3 pass → the returned plan carries `SL_final` and `sl_original`, TP1/TP2 untouched."""
    verdict = _gate("LONG", frame_4h=_flat_frame(atr_pct=1.0))
    assert verdict["ok"] is True and verdict["code"] == "ok"
    assert verdict["buffer_pct"] == pytest.approx(0.03)
    assert verdict["sl_original"] == 97.0
    assert verdict["sl_final"] == pytest.approx(94.09)
    assert verdict["sl_total_pct"] == pytest.approx(0.0591)
    assert verdict["plan"]["sl"] == pytest.approx(94.09)
    assert verdict["plan"]["sl_original"] == 97.0
    assert verdict["plan"]["tp1"] == 105.0 and verdict["plan"]["tp2"] == 110.0


def test_atr_fallback_uses_four_pct_and_is_never_gated():
    """A4 — `ATR` unreadable → buffer 4 %; nothing refuses the resulting stop any more."""
    passed = _gate("LONG", plan=_plan("LONG", sl=97.0), frame_4h=_flat_frame(atr_pct=None))
    assert passed["atr_fallback"] is True
    assert passed["buffer_pct"] == pytest.approx(0.04)
    assert passed["sl_final"] == pytest.approx(97.0 * 0.96)
    assert passed["ok"] is True

    # A wide model SL with the same fallback still places (A3 removed): SL_total is telemetry.
    wide = _gate("LONG", plan=_plan("LONG", sl=95.0), frame_4h=_flat_frame(atr_pct=None))
    assert wide["code"] == "ok", wide["reason"]
    assert wide["sl_total_pct"] > 0.07


def test_a_plan_without_a_usable_sl_or_direction_is_refused():
    """A malformed plan is SKIPPED (`code="plan"`), never placed with an invented level."""
    no_sl = _plan("LONG")
    no_sl["sl"] = None
    assert _gate("LONG", plan=no_sl)["code"] == "plan"
    assert _gate("BUY", plan=_plan("LONG"))["code"] == "plan"


# ─── C1 — REMOVED: the trend filter no longer refuses a plan ───────────────────────────
def test_short_against_a_rising_4h_structure_is_no_longer_blocked():
    """C1 is gone: a counter-trend SHORT places; the structure is still reported as telemetry."""
    frame = _uptrend_zigzag()
    assert plan_gates.swing_structure(frame) == "HH_HL"
    verdict = _gate("SHORT", plan=_plan("SHORT", sl=101.5), frame_4h=frame)
    assert verdict["code"] == "ok", verdict["reason"]
    assert verdict["structure_4h"] == "HH_HL"
    assert verdict["trend_line"] is None


def test_long_against_a_daily_downtrend_is_no_longer_blocked():
    """C1 is gone on the 1D half as well."""
    import pandas as pd

    down = pd.DataFrame({"close": [90.0] * 3, "ema_50": [88.0] * 3, "ema_200": [95.0] * 3})
    assert _gate("LONG", frame_1d=down)["code"] == "ok"


def test_trend_conflict_helper_still_reports_the_condition():
    """The helper survives for replay/tests even though the gate no longer calls it."""
    import pandas as pd

    down = pd.DataFrame({"close": [90.0] * 3, "ema_50": [88.0] * 3, "ema_200": [95.0] * 3})
    assert plan_gates.trend_conflict("LONG", _flat_frame(), down) is not None
    assert plan_gates.trend_conflict("LONG", _flat_frame(), None) is None
    assert plan_gates.trend_conflict("SHORT", None, None) is None



# ─── C3 — REMOVED: the entry-chase guard no longer refuses a plan ───────────────────────
def test_a_far_entry_is_no_longer_blocked():
    """C3 is gone: an entry 5 % away from EMA20(1H) now places instead of being skipped.

    The planner is asked to enter at the structure the packet shows (a retest of a broken level);
    in a vertical move that level is far from the 1H EMA by construction. The guard refused
    exactly those setups while being break-even on the real exit geometry.
    """
    import pandas as pd

    far = pd.DataFrame({"open": [100.0] * 12, "high": [100.0] * 12, "low": [100.0] * 12,
                        "close": [100.0] * 12, "ema_20": [95.0] * 12})
    assert _gate("LONG", frame_1h=far)["code"] == "ok"
    assert _gate("LONG", frame_1h=_candles(bullish=6, bearish=0))["code"] == "ok"


def test_an_impulse_longer_than_five_candles_is_no_longer_blocked():
    """The impulse guard is gone too, but the helper still reports the run (telemetry)."""
    assert plan_gates.impulse_candles(_candles(bullish=5, bearish=0), "LONG") == 5
    assert plan_gates.impulse_candles(_candles(bullish=6, bearish=0), "LONG") == 6
    # The run ends at the FIRST candle against the direction (newest closed = the last one).
    assert plan_gates.impulse_candles(_candles(bullish=8, bearish=1), "LONG") == 0
    assert plan_gates.impulse_candles(_candles(bullish=0, bearish=7), "SHORT") == 7
    assert _gate("LONG", frame_1h=_candles(bullish=7, bearish=0))["code"] == "ok"


# ─── S1 / S2 — the SPOT variant (same maths, no liquidation rule) ──────────────────────
def _spot_gate(direction="BUY", plan=None, frame_4h=None, frame_1h=None, frame_1d=None,
               spot_mode=None, buffer=True):
    frames = {"4H": frame_4h if frame_4h is not None else _flat_frame(),
              "1H": frame_1h if frame_1h is not None else _flat_frame(rows=12)}
    if frame_1d is not None:
        frames["1D"] = frame_1d
    prev = plan_gates.SL_BUFFER_ENABLED
    plan_gates.SL_BUFFER_ENABLED = buffer
    try:
        return plan_gates.evaluate_spot_plan(
            direction, plan if plan is not None else _plan("BUY"), frames,
            symbol="TESTUSDT", frame_1d=frame_1d, spot_mode=spot_mode)
    finally:
        plan_gates.SL_BUFFER_ENABLED = prev


def test_spot_short_buffer_matches_the_futures_formula():
    """S1 «Ngắn hạn» — `clamp(ATR7(4H)%, 3 %, 6 %)`, byte-identical to futures."""
    assert plan_gates.spot_sl_buffer_pct(1.0, "short") == pytest.approx(0.03)    # floor
    assert plan_gates.spot_sl_buffer_pct(3.0, "short") == pytest.approx(0.03)
    assert plan_gates.spot_sl_buffer_pct(4.5, "short") == pytest.approx(0.045)
    assert plan_gates.spot_sl_buffer_pct(6.0, "short") == pytest.approx(0.06)
    assert plan_gates.spot_sl_buffer_pct(9.0, "short") == pytest.approx(0.06)    # cap
    # Unreadable ATR → the 4 % fallback futures uses.
    assert plan_gates.spot_sl_buffer_pct(None, "short") == pytest.approx(0.04)
    assert plan_gates.spot_sl_buffer_pct(float("nan"), "short") == pytest.approx(0.04)
    # Same formula as futures at every value.
    for atr in (0.5, 2.0, 4.5, 9.0):
        assert plan_gates.spot_sl_buffer_pct(atr, "short") == pytest.approx(
            plan_gates.sl_buffer_pct(atr))


def test_spot_long_buffer_uses_the_daily_frame_clamped_ten_to_twenty_pct():
    """S1 «Dài hạn» — `clamp(ATR7(1D)%, 10 %, 20 %)`: a 7-DAY range, far wider than 4H."""
    assert plan_gates.spot_sl_buffer_pct(3.0, "long") == pytest.approx(0.10)     # floor
    assert plan_gates.spot_sl_buffer_pct(9.9, "long") == pytest.approx(0.10)
    assert plan_gates.spot_sl_buffer_pct(14.0, "long") == pytest.approx(0.14)
    assert plan_gates.spot_sl_buffer_pct(20.0, "long") == pytest.approx(0.20)
    assert plan_gates.spot_sl_buffer_pct(35.0, "long") == pytest.approx(0.20)    # cap
    # Unreadable daily ATR → the 10 % floor, never tighter.
    assert plan_gates.spot_sl_buffer_pct(None, "long") == pytest.approx(0.10)
    assert plan_gates.spot_sl_buffer_pct(float("nan"), "long") == pytest.approx(0.10)
    assert plan_gates.SPOT_LONG_ATR_PERIOD == 7


def test_spot_long_gate_reads_the_1d_frame_and_short_reads_the_4h_frame():
    """The mode picks the FRAME, not just the clamp: 1D for long, 4H for short."""
    import pandas as pd

    def flat_frame(atr_14, n=20):
        return pd.DataFrame({
            "high": [101.0] * n, "low": [99.0] * n, "close": [100.0] * n,
            "atr_14": [atr_14] * n,
        })

    # 1D frame: TR=2 on close=100 -> ATR7 ~= 2 %  -> long clamp lifts it to 10 %.
    long_verdict = _spot_gate("BUY", plan=_plan("BUY", sl=100.0), spot_mode="long",
                              frame_1d=flat_frame(2.0))
    assert long_verdict["buffer_pct"] == pytest.approx(0.10)

    # 4H frame: same numbers, short clamp keeps it at the 3 % floor.
    short_verdict = _spot_gate("BUY", plan=_plan("BUY", sl=100.0), spot_mode="short",
                              frame_4h=flat_frame(2.0))
    assert short_verdict["buffer_pct"] == pytest.approx(0.03)


def test_spot_has_no_buffer_veto():
    """Nothing refuses a spot plan for volatility, at any ATR and in either mode."""
    for atr in (1.0, 6.7, 20.0, 50.0):
        v = _spot_gate("BUY", frame_4h=_flat_frame(atr_pct=atr))
        assert v["code"] != "sl_buffer", (atr, v["reason"])
        assert v["sl_final"] is not None
        assert v["code"] != "sl_buffer", (atr, v["reason"])


def test_spot_trend_filter_is_gone_too():
    """C1 was removed on spot as well: a counter-trend SHORT and a 1D-DOWN BUY both place."""
    import pandas as pd

    frame = _uptrend_zigzag()
    assert plan_gates.swing_structure(frame) == "HH_HL"
    verdict = _spot_gate("SHORT", plan=_plan("SHORT", sl=101.5), frame_4h=frame)
    assert verdict["code"] == "ok", verdict["reason"]
    assert verdict["structure_4h"] == "HH_HL"

    down = pd.DataFrame({"close": [90.0] * 3, "ema_50": [88.0] * 3, "ema_200": [95.0] * 3})
    assert _spot_gate("BUY", frame_1d=down)["code"] == "ok"


def test_spot_entry_chase_is_gone_too():
    """C3 was removed on spot as well: a far entry and a 6-candle impulse both place now."""
    import pandas as pd

    far = pd.DataFrame({"open": [100.0] * 12, "high": [100.0] * 12, "low": [100.0] * 12,
                        "close": [100.0] * 12, "ema_20": [95.0] * 12})
    assert _spot_gate("BUY", frame_1h=far)["code"] == "ok"
    assert _spot_gate("BUY", frame_1h=_candles(bullish=6, bearish=0))["code"] == "ok"


def test_spot_sl_total_is_measured_but_never_gated():
    """Neither market gates on `SL_total` any more (A3 removed): the number is telemetry."""
    plan = _plan("BUY", sl=95.0)                      # 5 % model SL + the 3 % floor = 7.85 %
    spot = _spot_gate("BUY", plan=plan, frame_4h=_flat_frame(atr_pct=0.5))
    assert spot["ok"] is True and spot["code"] == "ok"
    assert spot["sl_total_pct"] == pytest.approx(1 - 95.0 * 0.97 / 100.0)
    assert spot["sl_total_pct"] > 0.07
    assert spot["sl_total_gated"] is False

    # The very same plan now passes the FUTURES gate too — A3 no longer exists there either.
    futures = _gate("LONG", plan=_plan("LONG", sl=95.0), frame_4h=_flat_frame(atr_pct=0.5))
    assert futures["code"] == "ok", futures["reason"]
    assert futures["sl_total_pct"] == pytest.approx(spot["sl_total_pct"])
    # A catastrophically wide SL_total can never skip a spot plan either.
    absurd = _spot_gate("BUY", plan=_plan("BUY", sl=50.0), frame_4h=_flat_frame(atr_pct=6.0))
    assert absurd["code"] == "ok" and absurd["sl_total_pct"] > 0.5


def test_spot_gate_returns_the_widened_sl_and_leaves_the_tps_alone():
    """S1/A2 — `SL_final = model_SL × (1 − buffer)`; `sl_original` kept, TP1/TP2 untouched."""
    plan = _plan("BUY", entry=(99.5, 100.5), sl=98.0, tp1=105.0, tp2=110.0)
    verdict = _spot_gate("BUY", plan=plan, frame_4h=_flat_frame(atr_pct=4.0))
    assert verdict["ok"] is True
    assert verdict["buffer_pct"] == pytest.approx(0.04), "the ATR itself, clamped"
    assert verdict["sl_original"] == 98.0
    assert verdict["sl_final"] == pytest.approx(98.0 * 0.96)
    assert verdict["plan"]["sl"] == pytest.approx(98.0 * 0.96)
    assert verdict["plan"]["sl_original"] == 98.0
    assert verdict["plan"]["tp1"] == 105.0 and verdict["plan"]["tp2"] == 110.0
    assert "[PLAN_GATE]" in verdict["reason"] and "SPOT" in verdict["reason"]


def test_a_spot_plan_without_a_usable_sl_or_direction_is_refused():
    """S2 — a malformed spot plan is SKIPPED (`code="plan"`), never placed with an invented level."""
    no_sl = _plan("BUY")
    no_sl["sl"] = None
    assert _spot_gate("BUY", plan=no_sl)["code"] == "plan"
    assert _spot_gate("NO_TRADE")["code"] == "plan"


def test_spot_gate_is_wired_into_the_spot_scan_path(monkeypatch):
    """S2/S3 — the scan calls the spot gate and persists the reviewer verdict like futures does."""
    # These assertions cover the buffer MATHS, temporarily disabled in production.
    monkeypatch.setattr(plan_gates, "SL_BUFFER_ENABLED", True)
    import inspect

    source = inspect.getsource(analyze.auto_scan_symbol_for_user)
    assert "_evaluate_spot_plan_gates" in source, "the spot scan must run the spot gate"
    assert "reviewer_verdict" in source and "reviewer_reason" in source, \
        "S3 — spot must persist the reviewer verdict/reason on the ledger row"
    assert "_apply_spot_sl_buffer(" not in source, "the gate owns the SL now, not the primitive"

    # The wrapper feeds `plan_gates.evaluate_spot_plan` the frames the scan already loaded.
    ok = analyze._evaluate_spot_plan_gates(
        "LONG", _plan("BUY", sl=97.0),
        timeframe_data={"4H": _flat_frame(atr_pct=1.0), "1H": _flat_frame(rows=12)},
        symbol="TESTUSDT", mode="spot")
    assert ok["ok"] is True and ok["plan"]["sl"] == pytest.approx(97.0 * 0.97)
    assert ok["sl_total_gated"] is False
    # A 20 % ATR still places (no volatility veto anywhere) — the buffer is clamped to the 6 % cap.
    wide = analyze._evaluate_spot_plan_gates(
        "LONG", _plan("BUY", sl=97.0),
        timeframe_data={"4H": _flat_frame(atr_pct=20.0), "1H": _flat_frame(rows=12)},
        symbol="TESTUSDT", mode="spot")
    assert wide["ok"] is True and wide["code"] != "sl_buffer"
    assert wide["buffer_pct"] == pytest.approx(0.06)
    assert wide["plan"]["sl"] == pytest.approx(97.0 * 0.94)


# ─── C2 — the reviewer's hard-rule veto (never REDUCE) ─────────────────────────────────
def _with_verdict(monkeypatch, scores, verdict_block):
    """The canned answer plus a `verdict` entry under `answers` (the C2 veto)."""
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            payload = {"model": analyze.PLAN_REVIEWER_MODEL,
                       "answers": {key: {"type": "score", "score": score}
                                   for key, score in zip(analyze._PLAN_REVIEW_QUESTIONS, scores)}}
            if verdict_block is not None:
                payload["answers"]["verdict"] = verdict_block
            return payload

    real_post = analyze.requests.post

    def _post(url, *args, **kwargs):
        if "openrouter.ai" in str(url):
            return Response()
        return real_post(url, *args, **kwargs)

    monkeypatch.setattr(analyze.requests, "post", _post)
    monkeypatch.setattr(analyze, "OPENROUTER_API_KEY", "test-key")


def test_reviewer_reject_veto_refuses_a_plan_that_scores_enough(monkeypatch):
    """C2 — a REJECT hard-rule veto wins over a passing score (50/50 is still refused)."""
    _with_verdict(monkeypatch, [10, 10, 10, 10, 10],
                  {"type": "choice", "choice": "REJECT",
                   "reason": "trend 4H: cấu trúc HH/HL, close > EMA50(4H)"})
    result = analyze._openrouter_review_plan("futures", "BTCUSDT", "packet", {"quyet_dinh": "LONG"})

    assert result["total"] == 50
    assert result["passed"] is False, "a veto can only LOWER the outcome"
    assert result["verdict"] == "REJECT"
    assert result["veto"] == "REJECT"
    assert "trend 4H" in result["reason"]


def test_reviewer_pass_verdict_keeps_the_score_decision(monkeypatch):
    _with_verdict(monkeypatch, [10, 10, 10, 10, 10], {"type": "choice", "choice": "PASS"})
    result = analyze._openrouter_review_plan("futures", "BTCUSDT", "packet", {"quyet_dinh": "LONG"})
    assert result["passed"] is True and result["verdict"] == "PASS"


def test_a_missing_verdict_field_is_not_an_error(monkeypatch):
    """The Python gates enforce the same two rules deterministically, so no verdict is fine."""
    _with_verdict(monkeypatch, [10, 10, 10, 10, 10], None)
    result = analyze._openrouter_review_plan("futures", "BTCUSDT", "packet", {"quyet_dinh": "LONG"})
    assert result["passed"] is True and result["veto"] is None
    assert result["reason"].startswith("total=50/")


def test_reduce_is_never_honoured(monkeypatch):
    """The owner's rule: a plan is placed as approved or skipped — the bot never resizes one."""
    _with_verdict(monkeypatch, [10, 10, 10, 10, 10], {"type": "choice", "choice": "REDUCE"})
    result = analyze._openrouter_review_plan("futures", "BTCUSDT", "packet", {"quyet_dinh": "LONG"})
    assert result["passed"] is False and result["verdict"] == "REJECT"
    assert "REDUCE" in result["reason"]


def test_review_verdict_fields_cover_off_and_error_and_total():
    """C2 — the two ledger columns: OFF (disabled), ERROR (fail-closed), PASS + its reason."""
    assert analyze._review_verdict_fields({"enabled": False}) == ("OFF", "")
    enabled_pass = analyze._review_verdict_fields({"enabled": True, "passed": True, "total": 25})
    assert enabled_pass == ("PASS", "total=25/50")
    error = analyze._review_verdict_fields(
        {"enabled": True, "passed": False, "verdict": "ERROR", "reason": "TimeoutError: slow"})
    assert error == ("ERROR", "TimeoutError: slow")


def test_rejection_reason_carries_the_verdict(monkeypatch):
    """The DB/log reason of a refusal names the verdict + reason (never shown to the user)."""
    review = {"enabled": True, "passed": False, "verdict": "REJECT",
              "reason": "trend conflict 4H"}
    assert analyze._review_rejection_reason(review) == (
        "Kế hoạch không đạt ngưỡng đánh giá độc lập (reviewer=REJECT: trend conflict 4H).")
    assert "sau khi sửa" in analyze._review_rejection_reason(review, after_repair=True)


# ─── B1 / B3 — `required = C × max(1, L × 5 %)` and `margin_target == required` ────────
@pytest.mark.parametrize("leverage", [1, 5, 10, 20, 21, 30, 50, 125])
def test_required_is_the_5pct_notional_rule(leverage):
    """B1 — `required = C × max(1, L × 5 %)`; up to L = 20 the `max(1, ·)` keeps `C`."""
    capital = 100.0
    required = executor.required_balance_usdt(capital, leverage, "futures")
    assert required == pytest.approx(capital * max(1.0, leverage * 0.05))
    assert executor.FUTURES_BALANCE_RISK_PCT == 0.05
    if leverage * 0.05 >= 1.0:
        assert required / (capital * leverage) == pytest.approx(0.05)


def test_margin_target_is_the_same_requirement_the_capital_layer_checks():
    """The top-up pumps to `margin_target` = `required`; one number, no `/1.4`, no resize.

    After the pump the position carries `required` of margin on `C × L` of notional, i.e. an
    EFFECTIVE leverage of 20x (`1 / 0.05`) at every entry leverage ≥ 20, so the liquidation
    distance is ≈4.5–4.6 % of entry price, paired with `FUTURES_MAX_SL_DISTANCE_PCT = 0.045`.
    """
    for capital in (20.0, 100.0, 250.0):
        for leverage in (20, 30, 50, 125):
            notional = capital * leverage
            required = executor.required_balance_usdt(capital, leverage, "futures")
            assert required == pytest.approx(notional * executor.FUTURES_BALANCE_RISK_PCT)
            assert notional / required == pytest.approx(1 / executor.FUTURES_BALANCE_RISK_PCT)
            # The reserve is 5 % of notional at x20+, i.e. effective leverage 20x.
            assert required / notional == pytest.approx(executor.FUTURES_BALANCE_RISK_PCT)
    assert executor.FUTURES_BALANCE_RISK_PCT == 0.05
    assert executor.FUTURES_MAX_SL_DISTANCE_PCT == 0.045
    assert not hasattr(plan_gates, "SL_TOTAL_MAX_PCT")


def test_a_wallet_shortfall_drops_the_plan_instead_of_resizing_it(monkeypatch):
    """B3 — the post-gate preflight refuses (SKIP) when the wallet cannot cover `required`."""
    key = analyze._preflight_balance_key(9, "futures", "BTCUSDT")
    monkeypatch.setitem(analyze._PREFLIGHT_BALANCE, key,
                        {"available": 120.0, "others_need": 30.0, "required": 160.0})
    reason = analyze._futures_plan_preflight(9, "futures", "BTCUSDT", sl_total_pct=0.0591)
    assert reason and "[SCAN_SKIP]" in reason
    assert "KHÔNG giảm khối lượng" in reason
    assert "SL_total=5.91%" in reason

    monkeypatch.setitem(analyze._PREFLIGHT_BALANCE, key,
                        {"available": 160.0, "others_need": 0.0, "required": 160.0})
    assert analyze._futures_plan_preflight(9, "futures", "BTCUSDT", 0.0591) is None
    assert analyze._futures_plan_preflight(9, "futures", "ETHUSDT", 0.05) is None, "no read → no verdict"
