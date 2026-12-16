"""Owner-approved pre-placement gates for FUTURES plans (A2, A4, C1) and the SPOT variant.

Everything in this module is pure math over frames the scan pipeline has ALREADY loaded
(4H / 1H from `FUTURES_TIMEFRAMES`, 1D read once per hour and cached) so the gates can never
add a REST round-trip to a scan cycle and can be replayed offline (`scripts/replay_gates.py`)
against historical klines.

The rules, verbatim from the owner's fix package:

A1. **REMOVED by the owner.** There is no volatility veto any more: a plan is never skipped for
    having a wide ATR buffer. `buffer = clamp(ATR7, 3 %, 6 %)` is still computed, but only so A2
    can widen the stop with it.
A2. `SL_final = model_SL ∓ buffer` — only ever WIDER, never tighter. TP1/TP2 untouched,
    `sl_original` keeps the model value.
A3. **REMOVED by the owner.** `SL_total% = |entry − SL_final| / entry` is measured and returned
    as telemetry only; it never skips a plan.
A4. ATR unreadable → `buffer = 4 %` fallback (logged once) and continue.

C1. **REMOVED by the owner.** The trend filter (`SHORT` against a 4H HH/HL with close > EMA50(4H);
    `LONG` against a 1D DOWN) no longer refuses a plan. The planner reads the same structure from
    the packet and may fade it — a counter-trend entry at a broken level is a legitimate setup.
    `trend_conflict` stays for replay/tests; `structure_4h` is still returned as telemetry.
C3. **REMOVED by the owner.** `|entry − EMA20(1H)| / entry > 2 %` no longer refuses a plan.
    The planner targets the structure the packet shows (a retest of a broken level); in a vertical
    move that level is inevitably far from the 1H EMA, so the guard fired on exactly the setups the
    planner was asked to produce. Measured against the real exit geometry (TP1 +0.91 %, SL −2.87 %)
    it was break-even (EV ≈ +0.01 % per trade), i.e. it cost slots and bought nothing.
    `impulse_candles` / `entry_chase_conflict` stay for telemetry, replay and tests.

There is deliberately NO min-R:R rule (the owner removed it).

The reviewer's hard rule (trend conflict) lives in `core/analyze_llm.py`. Its former ATR veto —
`ATR14(4H)% > 2.2 % → REJECT` — was removed together with A1, so the stack has **no volatility
veto at all**: nothing refuses a plan for being too volatile.

SPOT VARIANT (S1/S2 — the same maths, minus the liquidation rules)
`evaluate_spot_plan` runs the SAME buffer (S1: `3 × ATR14(4H)%`, floor **3 %**, unreadable ATR →
4 % fallback) and the SAME C1 trend filter / C3 entry-chase guard, with exactly two differences
that come from spot having **no liquidation**:

  * there is **no buffer-based veto** any more: the former 20 % ceiling was retired together with
    the futures A1 skip, so a spot plan is never refused for volatility;
  * **A3 does not exist**: `SL_total` is still measured and returned for telemetry, but it never
    skips a spot plan (`sl_total_gated = False` on every verdict).
"""

import math
import time

# ─── A1/A4 — the dynamic SL buffer ────────────────────────────────────────────────────────
# THE OWNER'S FORMULA (2026-12): `buffer = clamp(ATR7, floor, cap)` — the buffer IS the
# short-horizon ATR, not a multiple of it. 7 candles of the frame's own interval:
#   futures / spot "short" → ATR7(4H) = 28 h,  clamp [3 %, 6 %]
#   spot "long"            → ATR7(1D) = 7 days, clamp [10 %, 20 %]
# Clamping is what keeps the stop inside A3's 7 % budget while still adapting to volatility.
SL_ATR_PERIOD = 7
# Floor: never narrower than 3 % (noise on a 4H frame is never smaller).
SL_BUFFER_FLOOR_PCT = 0.03
# Cap: a buffer wider than this is meaningless — A3 (7 %) would refuse every plan anyway, so
# clamping keeps a stop placeable instead of silently losing the slot.
SL_BUFFER_CAP_PCT = 0.06
# A1 NO LONGER SKIPS A SLOT — the owner removed every volatility veto. Kept as a reference
# constant; no code path reads it.
SL_BUFFER_SKIP_PCT = 0.06
# A4: ATR unreadable → this fallback, then the normal A3 check still applies.
SL_BUFFER_ATR_FALLBACK_PCT = 0.04

# TEMPORARY SWITCH (owner, 2026-12): place every order at the MODEL's own SL instead of the
# post-hoc ATR-widened stop. The whole buffer implementation below stays intact — set this back
# to `True` to re-enable `SL_final = model_SL ∓ buffer` for futures, spot and the manual paths.
# While `False`, `sl` (what the order uses) equals `sl_original` (the model's value).
SL_BUFFER_ENABLED = False

# ─── S1 — the SPOT variant ────────────────────────────────────────────────────────────────
# Spot "short" reuses the futures formula verbatim (ATR7 of its 4H frame, clamp 3–6 %).
# Spot "long" analyses the 1D frame, so its ATR7 is a 7-DAY average and the stop must be far
# wider: clamp [10 %, 20 %]. Same shape, different numbers — no separate code path.
SPOT_LONG_ATR_PERIOD = 7
SPOT_LONG_SL_FLOOR_PCT = 0.10
SPOT_LONG_SL_CAP_PCT = 0.20
# Unreadable ATR on a spot 1D frame → 10 % (the floor: never tighter than the long-mode floor).
SPOT_LONG_SL_FALLBACK_PCT = 0.10
# ATR unreadable on spot "short" → the same 4 % fallback futures uses.
SPOT_SL_BUFFER_ATR_FALLBACK_PCT = 0.04
# Reference only — no buffer-based veto exists any more (see A1 above).
SPOT_SL_BUFFER_CEILING_PCT = 0.20

# ─── A3 — REMOVED ────────────────────────────────────────────────────────────────────────
# The former `SL_total <= 7 %` budget was dropped by the owner: it was the last gate that could
# refuse a plan because of volatility (a wide ATR buffer pushed SL_total past 7 %). `SL_total`
# is still measured and returned as telemetry; nothing reads a limit any more.

# ─── C1 — trend filter ────────────────────────────────────────────────────────────────────
# Swing structure of the 4H frame: pivots are `wing` candles either side, over `window`
# closed candles. Two consecutive rising swing highs AND lows = HH/HL.
STRUCTURE_WINDOW = 24
STRUCTURE_WING = 2

# ─── C3 — entry-chase guard ───────────────────────────────────────────────────────────────
ENTRY_CHASE_EMA20_MAX_PCT = 0.02
IMPULSE_MAX_CANDLES = 5

# The 1D frame is not part of `FUTURES_TIMEFRAMES` (the packet does not print it), so the C1
# LONG block reads it separately: ONE public klines call per symbol per hour, cached here.
DAILY_FRAME_INTERVAL = "1d"
DAILY_FRAME_LIMIT = 300
DAILY_FRAME_TTL_SECONDS = 3600.0
_DAILY_FRAME_CACHE: dict[tuple[str, str], tuple[float, object]] = {}

# One-shot log guard for the A4 fallback (a scan cycle runs every candle close).
_LOGGED: set[tuple] = set()


def _num(value) -> float | None:
    """Finite float or ``None`` — the ONE numeric reader of this module."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def closed_frame(frame):
    """The frame without its still-running candle (same rule as `_v50_closed_df`)."""
    if frame is None or getattr(frame, "empty", True):
        return None
    try:
        if len(frame) < 2:
            return frame.iloc[0:0].copy()
        return frame.iloc[:-1].copy()
    except Exception:  # noqa: BLE001 - a non-DataFrame stub counts as "no closed candle"
        return None


def _last_row(frame):
    closed = closed_frame(frame)
    if closed is None or getattr(closed, "empty", True):
        return None
    try:
        return closed.iloc[-1]
    except Exception:  # noqa: BLE001
        return None


def atr_pct_of(frame, period: int = 14) -> float | None:
    """`ATR{period}%` of the last CLOSED candle: `atr / close × 100` (a percentage number).

    `atr_14` is precomputed on the frame; any OTHER period is derived here from the candle's
    own `high`/`low`/`close` columns with Wilder smoothing, so a 7-candle ATR needs no extra
    indicator pass upstream. Falls back to `atr_14` when the frame lacks OHLC.
    """
    row = _last_row(frame)
    if row is None:
        return None
    try:
        close = _num(row.get("close"))
    except Exception:  # noqa: BLE001 - a replay fixture may lack the column
        return None
    if close is None or close <= 0:
        return None
    if period == 14:
        atr = _num(row.get("atr_14"))
    else:
        atr = _wilder_atr(frame, period)
    if atr is None or atr <= 0:
        return None
    return atr / close * 100.0


def _wilder_atr(frame, period: int) -> float | None:
    """Wilder ATR over the last CLOSED candles — same maths as `engine_indicators.calculate_atr`."""
    closed = closed_frame(frame)
    if closed is None or getattr(closed, "empty", True):
        return None
    try:
        highs = [float(v) for v in closed["high"].tolist()]
        lows = [float(v) for v in closed["low"].tolist()]
        closes = [float(v) for v in closed["close"].tolist()]
    except Exception:  # noqa: BLE001 - a frame without OHLC cannot answer
        return None
    if len(highs) < 2:
        return None
    alpha, atr, prev_close = 1.0 / period, None, None
    for high, low, close in zip(highs, lows, closes):
        tr = (high - low) if prev_close is None else max(
            high - low, abs(high - prev_close), abs(low - prev_close))
        atr = tr if atr is None else alpha * tr + (1 - alpha) * atr
        prev_close = close
    return atr


def atr14_pct(frame) -> float | None:
    """`ATR14%` of the last CLOSED candle (kept for the telemetry/replay callers)."""
    return atr_pct_of(frame, SL_ATR_PERIOD)


def sl_buffer_pct(atr_pct: float | None,
                  fallback_pct: float = SL_BUFFER_ATR_FALLBACK_PCT) -> float:
    """A1/A4 — `clamp(ATR{SL_ATR_PERIOD}%, floor 3 %, cap 6 %)`; unreadable ATR → ``fallback_pct``.

    The owner's formula: the buffer IS the short-horizon ATR, not a multiple of it, and it is
    clamped so the stop stays inside A3's 7 % budget. A 2 % ATR widens by the 3 % floor; a 7 %
    ATR widens by the 6 % cap.
    """
    if atr_pct is None:
        return fallback_pct
    try:
        value = float(atr_pct)
    except (TypeError, ValueError):
        return fallback_pct
    if not math.isfinite(value) or value <= 0:
        return fallback_pct
    return min(SL_BUFFER_CAP_PCT, max(SL_BUFFER_FLOOR_PCT, value / 100.0))


def spot_sl_buffer_pct(atr_pct: float | None, mode: str | None = None) -> float:
    """S1 — the SPOT buffer, per "Chế độ":

    * ``short`` (or unset) — the futures formula verbatim: `clamp(ATR7(4H)%, 3 %, 6 %)`,
      unreadable → 4 %;
    * ``long``  — the 1D frame's ATR7, `clamp(ATR7(1D)%, 10 %, 20 %)`, unreadable → 10 %.

    The frame the caller passes must match the mode (`4H` for short, `1D` for long); this helper
    only applies the clamp.
    """
    if _is_long_spot_mode(mode):
        if atr_pct is None:
            return SPOT_LONG_SL_FALLBACK_PCT
        try:
            value = float(atr_pct)
        except (TypeError, ValueError):
            return SPOT_LONG_SL_FALLBACK_PCT
        if not math.isfinite(value) or value <= 0:
            return SPOT_LONG_SL_FALLBACK_PCT
        return min(SPOT_LONG_SL_CAP_PCT, max(SPOT_LONG_SL_FLOOR_PCT, value / 100.0))
    return sl_buffer_pct(atr_pct, fallback_pct=SPOT_SL_BUFFER_ATR_FALLBACK_PCT)


def _is_long_spot_mode(mode) -> bool:
    """``True`` when the Spot agent's «Chế độ» is "Dài hạn" (1D frame) rather than "Ngắn hạn"."""
    return str(mode or "").strip().lower() == "long"


def entry_midpoint(plan: dict) -> float | None:
    """`(entry_thap + entry_cao) / 2`, falling back to whichever edge exists."""
    plan = plan or {}
    low = _num(plan.get("entry_thap"))
    high = _num(plan.get("entry_cao"))
    if low is not None and high is not None:
        return (low + high) / 2.0
    return low if low is not None else high


def widen_sl(sl: float, direction: str, buffer_pct: float) -> float:
    """A2 — `model_SL ∓ buffer`, ONLY widening (the old distance-based buffer tightened)."""
    value = _num(sl)
    if value is None:
        return sl
    buffer = max(0.0, _num(buffer_pct) or 0.0)
    direction = str(direction or "").upper()
    if direction in ("LONG", "BUY"):
        candidate = round(value * (1.0 - buffer), 8)
        return candidate if candidate < value else value
    if direction in ("SHORT", "SELL"):
        candidate = round(value * (1.0 + buffer), 8)
        return candidate if candidate > value else value
    return value


def apply_sl_buffer(sl: float, direction: str, buffer_pct: float) -> float:
    """The SL an ORDER should use: the widened stop while the buffer is enabled, else the model's.

    Every placement path (futures gate, spot gate, manual/chat analysis) goes through this so the
    temporary `SL_BUFFER_ENABLED = False` switch turns the buffer off in ONE place without deleting
    the maths. `widen_sl` stays a pure function for the tests/replay.
    """
    if not SL_BUFFER_ENABLED:
        return sl
    return widen_sl(sl, direction, buffer_pct)


def sl_total_pct(entry: float | None, sl_final: float | None) -> float | None:
    """A3 — `|entry − SL_final| / entry` as a fraction (0.07 = 7 %)."""
    entry = _num(entry)
    sl_final = _num(sl_final)
    if entry is None or sl_final is None or entry <= 0:
        return None
    return abs(entry - sl_final) / entry


def pivot_points(frame, window: int = STRUCTURE_WINDOW, wing: int = STRUCTURE_WING):
    """`([swing highs], [swing lows])` in chronological order over the last `window` closes."""
    closed = closed_frame(frame)
    if closed is None or getattr(closed, "empty", True):
        return [], []
    try:
        recent = closed.tail(max(1, window))
        highs = [float(v) for v in recent["high"].tolist()]
        lows = [float(v) for v in recent["low"].tolist()]
    except Exception:  # noqa: BLE001 - a frame without high/low has no structure
        return [], []
    if len(highs) < (2 * wing + 3):
        return [], []
    swing_highs: list[float] = []
    swing_lows: list[float] = []
    for index in range(wing, len(highs) - wing):
        left = highs[index - wing:index]
        right = highs[index + 1:index + wing + 1]
        if highs[index] > max(left) and highs[index] > max(right):
            swing_highs.append(highs[index])
        left_low = lows[index - wing:index]
        right_low = lows[index + 1:index + wing + 1]
        if lows[index] < min(left_low) and lows[index] < min(right_low):
            swing_lows.append(lows[index])
    return swing_highs, swing_lows


def swing_structure(frame, window: int = STRUCTURE_WINDOW, wing: int = STRUCTURE_WING) -> str | None:
    """`"HH_HL"` / `"LH_LL"` / `"MIXED"`; ``None`` when there are not enough pivots to tell."""
    swing_highs, swing_lows = pivot_points(frame, window=window, wing=wing)
    if len(swing_highs) < 2 or len(swing_lows) < 2:
        return None
    higher_high = swing_highs[-1] > swing_highs[-2]
    higher_low = swing_lows[-1] > swing_lows[-2]
    if higher_high and higher_low:
        return "HH_HL"
    if not higher_high and not higher_low:
        return "LH_LL"
    return "MIXED"


def _last_value(frame, column: str) -> float | None:
    row = _last_row(frame)
    if row is None:
        return None
    try:
        return _num(row.get(column))
    except Exception:  # noqa: BLE001
        return None


def trend_conflict(direction: str, frame_4h, frame_1d) -> str | None:
    """C1 — the reason a plan contradicts the higher-timeframe trend, or ``None`` when it does not.

    SHORT + 4H HH/HL + close > EMA50(4H) → the trade is fading a live uptrend.
    LONG + 1D DOWN (close < EMA200 and EMA50 < EMA200) → the trade is fighting the daily trend.
    An unreadable frame never blocks (a missing indicator is not a market signal).
    """
    direction = str(direction or "").upper()
    if direction == "SHORT":
        structure = swing_structure(frame_4h)
        close_4h = _last_value(frame_4h, "close")
        ema50_4h = _last_value(frame_4h, "ema_50")
        if structure == "HH_HL" and close_4h and ema50_4h and close_4h > ema50_4h:
            return (f"trend 4H: cấu trúc HH/HL + close {close_4h:g} > EMA50 {ema50_4h:g} "
                    f"nhưng plan SHORT")
        return None
    if direction in ("LONG", "BUY"):
        close_1d = _last_value(frame_1d, "close")
        ema50_1d = _last_value(frame_1d, "ema_50")
        ema200_1d = _last_value(frame_1d, "ema_200")
        if (close_1d and ema50_1d and ema200_1d
                and close_1d < ema200_1d and ema50_1d < ema200_1d):
            return (f"trend 1D DOWN: close {close_1d:g} < EMA200 {ema200_1d:g} và "
                    f"EMA50 {ema50_1d:g} < EMA200 nhưng plan LONG")
        return None
    return None


def impulse_candles(frame_1h, direction: str) -> int:
    """How many consecutive closed 1H candles (newest first) close in the trade direction."""
    closed = closed_frame(frame_1h)
    if closed is None or getattr(closed, "empty", True):
        return 0
    try:
        rows = closed.tail(IMPULSE_MAX_CANDLES + 6)
        candles = [(float(r["open"]), float(r["close"])) for _, r in rows.iterrows()]
    except Exception:  # noqa: BLE001 - no OHLC → no impulse to measure
        return 0
    direction = str(direction or "").upper()
    count = 0
    for open_price, close_price in reversed(candles):
        if direction in ("SHORT", "SELL"):
            same_direction = close_price < open_price
        else:
            same_direction = close_price > open_price
        if not same_direction:
            break
        count += 1
    return count


def entry_chase_conflict(direction: str, entry: float | None, frame_1h) -> str | None:
    """C3 — too far from EMA20(1H) or a >5-candle impulse into the entry, else ``None``."""
    entry = _num(entry)
    ema20 = _last_value(frame_1h, "ema_20")
    if entry and entry > 0 and ema20 and ema20 > 0:
        distance = abs(entry - ema20) / entry
        if distance > ENTRY_CHASE_EMA20_MAX_PCT:
            return (f"entry chase: |entry {entry:g} − EMA20(1H) {ema20:g}| / entry = "
                    f"{distance * 100:.2f}% > {ENTRY_CHASE_EMA20_MAX_PCT * 100:.0f}%")
    impulse = impulse_candles(frame_1h, direction)
    if impulse > IMPULSE_MAX_CANDLES:
        return (f"entry chase: {impulse} nến 1H liên tiếp cùng hướng "
                f"> {IMPULSE_MAX_CANDLES} trước entry")
    return None


def _skip(code: str, log_line: str, **extra) -> dict:
    result = {"ok": False, "code": code, "reason": log_line, "log_line": log_line}
    result.update(extra)
    return result


def evaluate_futures_plan(direction: str, plan: dict, frames: dict | None = None,
                          symbol: str = "", frame_1d=None) -> dict:
    """Run A1–A4 + C1 + C3 on ONE futures plan and return the decision + the final SL.

    ``frames`` is the scan's own ``timeframe_data`` (4H/1H are already loaded); ``frame_1d`` is
    the daily frame used by the C1 LONG block (the caller passes the cached read, or ``None``
    when it is unreadable — then the block simply does not fire).

    Returns a dict::

        {ok, code, reason, log_line, plan,          # plan carries the widened SL (A2)
         buffer_pct, atr_pct, atr_fallback,         # A1/A4
         sl_original, sl_final, sl_total_pct,       # A2/A3
         structure_4h, trend_line, chase_line}

    ``code`` is one of ``"ok"``, ``"sl_buffer"``, ``"sl_total"``, ``"trend"``,
    ``"entry_chase"``, ``"plan"`` so a caller can log/replay the reason without parsing text.
    """
    frames = frames or {}
    plan = dict(plan or {})
    direction = str(direction or "").upper().replace(" ", "_").replace("-", "_")
    tag = f"{symbol or '?'} {direction or '?'}"
    frame_4h = frames.get("4H")
    frame_1h = frames.get("1H")

    # ── A1 / A4 — the buffer (A1 no longer skips: the owner removed the volatility veto) ───
    atr_pct = atr_pct_of(frame_4h, SL_ATR_PERIOD)
    atr_fallback = atr_pct is None
    if atr_fallback:
        key = ("atr-fallback", str(symbol or ""), direction)
        if key not in _LOGGED:
            _LOGGED.add(key)
            print(f"[SL_BUFFER] {tag} ATR{SL_ATR_PERIOD}(4H) không đọc được → dùng buffer "
                  f"{SL_BUFFER_ATR_FALLBACK_PCT * 100:.0f}% (A4)", flush=True)
    buffer_pct = sl_buffer_pct(atr_pct)
    atr_text = f"{atr_pct:.2f}%" if atr_pct is not None else "n/a"
    base = dict(buffer_pct=buffer_pct, atr_pct=atr_pct, atr_fallback=atr_fallback,
                sl_original=_num(plan.get("sl")), sl_final=None, sl_total_pct=None)

    # ── A2 — widen the SL (never tighten) ──────────────────────────────────────────────────
    sl_model = _num(plan.get("sl"))
    if sl_model is None:
        return _skip("plan", f"[SCAN_SKIP] {tag} plan thiếu SL → bỏ slot", **base)
    if direction not in ("LONG", "SHORT"):
        return _skip("plan", f"[SCAN_SKIP] {tag} hướng không hợp lệ để tính buffer", **base)
    plan["sl_original"] = sl_model
    sl_final = apply_sl_buffer(sl_model, direction, buffer_pct)
    plan["sl"] = sl_final
    entry = entry_midpoint(plan)
    total_pct = sl_total_pct(entry, sl_final)
    base.update(sl_final=sl_final, sl_total_pct=total_pct)

    # ── A3 — REMOVED by the owner. `SL_total` is measured and returned for telemetry only; it
    # never refuses a plan. (The 7 % budget existed to keep the stop inside the ≈8.5 %
    # liquidation distance; without it a very wide stop can outlive the margin, which is the
    # owner's accepted trade-off in exchange for never losing a slot to a volatility proxy.)

    # ── C1 — REMOVED by the owner. The trend filter no longer refuses a plan: the planner reads
    # the same 4H/1D structure from the packet and is allowed to fade it (a counter-trend entry at
    # a broken level is a legitimate setup, not a contradiction). The structure is still computed
    # and returned for telemetry. `trend_conflict` stays for replay/tests.
    structure = swing_structure(frame_4h)
    base["structure_4h"] = structure
    base["trend_line"] = None

    # ── C3 — REMOVED by the owner. An entry far from EMA20(1H) is no longer refused: the planner
    # targets the structure the packet shows (a retest of a broken level), which in a vertical
    # move is inevitably far from the 1H EMA. Measured against the real exit geometry the guard
    # was break-even, so it only cost slots. The impulse helper stays for telemetry/tests.
    base["entry_chase"] = None

    return {
        "ok": True,
        "code": "ok",
        "reason": (f"[PLAN_GATE] {tag} buffer={buffer_pct * 100:.2f}% ATR14(4H)={atr_text} "
                   f"SL {sl_model:g}→{sl_final:g} SL_total={total_pct * 100:.2f}% "
                   f"structure={structure or 'n/a'}"
                   f"{'' if SL_BUFFER_ENABLED else ' [buffer TẮT — dùng SL gốc]'}"),
        "log_line": "",
        "plan": plan,
        **base,
    }


# ─── S2 — the SPOT gate (same maths, no liquidation rules) ────────────────────────────────

def evaluate_spot_plan(direction: str, plan: dict, frames: dict | None = None,
                       symbol: str = "", frame_1d=None, spot_mode: str | None = None) -> dict:
    """S1/S2 — run the SPOT gates on ONE spot plan: ATR buffer + C1 trend filter + C3 chase guard.

    The buffer follows the agent's «Chế độ»:

    * ``short`` (or unset, the Shop default) — `clamp(ATR7(4H)%, 3 %, 6 %)`, exactly like futures;
    * ``long`` — the 1D frame's `clamp(ATR7(1D)%, 10 %, 20 %)`, because a 7-day average range on
      a daily frame is an order of magnitude larger than a 28-hour one on 4H.

    Nothing on spot skips a plan for volatility (no A1, no S1 ceiling any more), and the
    `SL_total <= 7 %` rule (A3) does not exist: the distance is measured and returned as
    ``sl_total_pct`` for telemetry only (``sl_total_gated = False``).

    Returns the futures verdict shape::

        {ok, code, reason, log_line, plan,          # plan carries the widened SL
         buffer_pct, atr_pct, atr_fallback,         # S1
         sl_original, sl_final, sl_total_pct,       # measured, never gated (no A3 on spot)
         sl_total_gated,                            # always False — spot has no liquidation
         structure_4h, trend_line, chase_line}

    ``code`` is one of ``"ok"``, ``"sl_buffer"``, ``"trend"``, ``"entry_chase"``, ``"plan"``.
    """
    frames = frames or {}
    plan = dict(plan or {})
    direction = str(direction or "").upper().replace(" ", "_").replace("-", "_")
    tag = f"{symbol or '?'} {direction or '?'} SPOT"
    frame_4h = frames.get("4H")
    frame_1h = frames.get("1H")

    # ── S1 — the buffer: ATR of the frame that MATCHES the agent's «Chế độ» ────────────────
    # "Dài hạn" analyses the 1D frame, so its buffer comes from ATR7(1D) with the 10–20 % clamp;
    # "Ngắn hạn" (and any unset mode, the shop default) uses ATR7(4H) clamped to 3–6 %, exactly
    # like futures.
    long_mode = _is_long_spot_mode(spot_mode)
    atr_frame = frames.get("1D") if long_mode else frame_4h
    atr_period = SPOT_LONG_ATR_PERIOD if long_mode else SL_ATR_PERIOD
    atr_pct = atr_pct_of(atr_frame, atr_period)
    atr_fallback = atr_pct is None
    if atr_fallback:
        key = ("spot-atr-fallback", str(symbol or ""), direction, str(spot_mode or ""))
        if key not in _LOGGED:
            _LOGGED.add(key)
            fallback = SPOT_LONG_SL_FALLBACK_PCT if long_mode else SPOT_SL_BUFFER_ATR_FALLBACK_PCT
            print(f"[SL_BUFFER] {tag} ATR{atr_period}({'1D' if long_mode else '4H'}) "
                  f"không đọc được → dùng buffer {fallback * 100:.0f}% (spot fallback)",
                  flush=True)
    buffer_pct = spot_sl_buffer_pct(atr_pct, spot_mode)
    atr_text = f"{atr_pct:.2f}%" if atr_pct is not None else "n/a"
    base = dict(buffer_pct=buffer_pct, atr_pct=atr_pct, atr_fallback=atr_fallback,
                sl_original=_num(plan.get("sl")), sl_final=None, sl_total_pct=None,
                sl_total_gated=False)

    # ── A2 — widen the SL (never tighten) ───────────────────────────────────────────────────
    sl_model = _num(plan.get("sl"))
    if sl_model is None:
        return _skip("plan", f"[SCAN_SKIP] {tag} plan thiếu SL → bỏ slot", **base)
    if direction not in ("LONG", "SHORT", "BUY"):
        return _skip("plan", f"[SCAN_SKIP] {tag} hướng không hợp lệ để tính buffer", **base)
    plan["sl_original"] = sl_model
    sl_final = apply_sl_buffer(sl_model, direction, buffer_pct)
    plan["sl"] = sl_final
    entry = entry_midpoint(plan)
    # NO A3 on spot: `SL_total` is telemetry only (there is nothing to liquidate).
    total_pct = sl_total_pct(entry, sl_final)
    base.update(sl_final=sl_final, sl_total_pct=total_pct)

    # ── C1 — REMOVED by the owner (same reasoning as the futures gate above) ────────────────
    structure = swing_structure(frame_4h)
    base["structure_4h"] = structure
    base["trend_line"] = None

    # ── C3 — REMOVED by the owner (same reasoning as the futures gate above) ────────────────
    base["entry_chase"] = None

    total_text = f"{total_pct * 100:.2f}%" if total_pct is not None else "n/a"
    return {
        "ok": True,
        "code": "ok",
        "reason": (f"[PLAN_GATE] {tag} buffer={buffer_pct * 100:.2f}% ATR14(4H)={atr_text} "
                   f"SL {sl_model:g}→{sl_final:g} SL_total={total_text} (không chặn — spot không "
                   f"có thanh lý) structure={structure or 'n/a'}"),
        "log_line": "",
        "plan": plan,
        **base,
    }


# ─── the 1D frame (C1 LONG block) ─────────────────────────────────────────────────────────

def _cache_get(symbol: str, market: str):
    entry = _DAILY_FRAME_CACHE.get((str(symbol).upper(), str(market).lower()))
    if not entry:
        return None
    frame, read_at = entry
    try:
        if time.time() - float(read_at) > DAILY_FRAME_TTL_SECONDS:
            return None
    except Exception:  # noqa: BLE001 - a broken clock must not lose the frame
        return frame
    return frame


def load_daily_frame(symbol: str, market: str = "futures"):
    """The last closed 1D frame for ``symbol`` (cached ~1 h), or ``None`` when unreadable.

    `FUTURES_TIMEFRAMES` is 4H/1H/15m, so the C1 LONG block needs its own daily read. It is
    cached for :data:`DAILY_FRAME_TTL_SECONDS` so a scan cycle costs at most one public
    klines call per symbol per hour, and it NEVER raises: no network / no data → ``None`` and
    the gate simply does not fire (a missing frame is not a market signal).
    """
    market = "spot" if str(market).lower() == "spot" else "futures"
    cached = _cache_get(symbol, market)
    if cached is not None:
        return cached
    try:
        from trading.market_data import get_binance_klines
        from trading.engine_indicators import add_indicators_futures

        frame = add_indicators_futures(
            get_binance_klines(symbol, DAILY_FRAME_INTERVAL, DAILY_FRAME_LIMIT, market=market))
    except Exception as exc:  # noqa: BLE001 - the gate is optional, never fatal
        print(f"[PLAN_GATE] {symbol} không đọc được 1D: {type(exc).__name__}: {exc}",
              flush=True)
        return None
    if frame is None or getattr(frame, "empty", True):
        return None
    _DAILY_FRAME_CACHE[(str(symbol).upper(), market)] = (frame, time.time())
    return frame


def reset_caches() -> None:
    """Drop the daily-frame cache and the one-shot log guards (tests / replay runs)."""
    _DAILY_FRAME_CACHE.clear()
    _LOGGED.clear()
