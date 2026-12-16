"""Market packet / feature-engineering builders (extracted from analyze.py).

Moved verbatim from analyze.py. Helpers that still live in analyze.py are imported
lazily inside the function bodies, so ``analyze.<name>`` monkeypatching keeps working.
"""

import pandas as pd


def _safe_float(v, default: float | None = None) -> float | None:
    try:
        if v is None or pd.isna(v):
            return default
        return float(v)
    except Exception:
        return default


def _last_close_from_data(timeframe_data: dict[str, pd.DataFrame | None]) -> float | None:
    for df in timeframe_data.values():
        if df is not None and not df.empty:
            return _safe_float(df.iloc[-1]["close"])
    return None


def _analysis_row(df: pd.DataFrame | None):
    """
    Use the most recently closed candle to read indicators/volume.

    Binance usually also returns the currently running candle; its volume is very low right after
    the candle opens, which can make the model mistakenly read it as weak liquidity and choose NO TRADE.
    So indicator/regime/snapshot logic uses candle -2 whenever there's enough data.
    """
    if df is None or df.empty or len(df) < 2:
        return None
    return df.iloc[-2]


def _taker_buy_ratio(row) -> float | None:
    if row is None:
        return None
    volume = _safe_float(row.get("volume"))
    taker = _safe_float(row.get("taker_buy_volume"))
    if volume is None or taker is None or volume <= 0:
        return None
    return taker / volume * 100.0


def _candle_delta(row) -> float:
    """Net taker aggression for one candle: taker buy volume minus taker sell volume.
    Missing data contributes 0 so a running CVD sum doesn't break on a gap."""
    volume = _safe_float(row.get("volume"))
    taker_buy = _safe_float(row.get("taker_buy_volume"))
    if volume is None or taker_buy is None:
        return 0.0
    return 2 * taker_buy - volume


def _live_candle_progress(row) -> float | None:
    if row is None:
        return None
    start = row.get("timestamp")
    end = row.get("close_time")
    try:
        start_ts = pd.Timestamp(start)
        end_ts = pd.Timestamp(end)
        if start_ts.tzinfo is None:
            start_ts = start_ts.tz_localize("UTC")
        if end_ts.tzinfo is None:
            end_ts = end_ts.tz_localize("UTC")
        now_ts = pd.Timestamp.now(tz="UTC")
        duration = max((end_ts - start_ts).total_seconds(), 1.0)
        return max(0.0, min(1.0, (now_ts - start_ts).total_seconds() / duration))
    except Exception:
        # Genuinely unknown, not "just opened" — a fabricated 0.0% would look like a real computed
        # value once formatted, when what actually happened is the timestamp couldn't be read at all.
        return None


def build_market_snapshot(
    timeframe_data: dict[str, pd.DataFrame | None],
    current_price_str: str,
) -> str:
    from core.analyze import fmt, macd_momentum_text
    lines = [current_price_str]
    for label, df in timeframe_data.items():
        if df is None or df.empty:
            lines.append(f"{label}: no data")
            continue

        last = _analysis_row(df)
        if last is None:
            lines.append(f"{label}: no data")
            continue
        e7  = _safe_float(last.get("ema_7"))
        e25 = _safe_float(last.get("ema_25"))
        e50 = _safe_float(last.get("ema_50"))

        lines.append(
            f"{label}: close={fmt(_safe_float(last.get('close')))}, "
            f"EMA(7={fmt(e7)},25={fmt(e25)},50={fmt(e50)}), "
            f"RSI6={fmt(_safe_float(last.get('rsi_6')),1)}/RSI12={fmt(_safe_float(last.get('rsi_12')),1)}/RSI24={fmt(_safe_float(last.get('rsi_24')),1)}, "
            f"{macd_momentum_text(_safe_float(last.get('macd_hist')))}, "
            f"vol={fmt(_safe_float(last.get('vol_ratio')), 2)}x"
        )

    return " | ".join(lines)


def _missing_critical_timeframes(
    timeframe_data: dict, mode: str, roles: tuple[str, str, str] | None = None,
) -> list[str]:
    """No timeframe is presumed less important than another, so all three are required to have been
    fetched at all — if any is missing, the model must not be trusted to notice a "no data"
    text line and quietly work around it; Python forces NO_TRADE instead of letting a partial
    packet reach the planner.

    This is about a real fetch failure only (network/API error -> load_timeframe_data_futures returns None).
    It is deliberately NOT triggered by an empty-but-not-None DataFrame: that shape means the fetch
    itself succeeded but this coin doesn't have enough closed history yet for any indicator to
    produce a real value at this interval (e.g. daily candles for a newly listed coin, or 1H for a coin
    listed a few hours ago) — add_indicators' own dropna() already produces that empty frame
    naturally. That case is handled separately, downstream, by omitting just that one timeframe's
    section from the packet instead of failing the whole analysis.
    """
    from core.analyze import _mode_frame_roles
    critical = list(roles or _mode_frame_roles(mode))
    return [label for label in critical if timeframe_data.get(label) is None]


# ─── Frame order: LARGE → SMALL, the Futures reading direction ────────────────

# Frame ladder by timeframe duration, ascending (used as the sort key only).
FRAME_DURATION_ORDER = ("15m", "1H", "4H", "1D", "1W", "1M")

# (facts key prefix, column) mirrored for every SPOT frame — the same key naming the FUTURES packet
# uses (`atr14_1h`, `ema50_4h`, …), suffixed with the frame label so all three SPOT frame sets work.
_SPOT_FRAME_FACT_COLS = (
    ("atr14", "atr_14"), ("ema20", "ema_20"), ("ema50", "ema_50"), ("ema200", "ema_200"),
    ("rsi14", "rsi_14"), ("adx14", "adx_14"),
)


def frames_large_to_small(labels) -> list[str]:
    """Order frame labels DESCENDING by timeframe duration (1M > 1W > 1D > 4H > 1H > 15m).

    This is the direction Futures reads in (`FUTURES_FRAME_ORDER` iterates 4H → 1H → 15m), so the
    SPOT packet lists its frames the same way: short 4H → 1H → 15m, default 1D → 4H → 1H,
    predict-long 1M → 1W → 1D. `sorted` is stable, so a label outside the ladder keeps its relative
    order at the end (it sorts after every known frame).
    """
    index = {label: i for i, label in enumerate(FRAME_DURATION_ORDER)}
    return sorted(labels, key=lambda label: index.get(label, -1), reverse=True)


# Role → (closed-candle window, EMA column) a REGIME_CONTEXT row measures its frame over.
# Same allocation both markets use: context 6 candles on ema_50, structure 12 / trigger 24 on ema_20.
_REGIME_ROLE_WINDOW = {"context": (6, "ema_50"), "structure": (12, "ema_20"), "trigger": (24, "ema_20")}

# Futures role set (trigger, structure, context) — the frames `build_futures_packet` analyses.
FUTURES_REGIME_ROLES = ("15m", "1H", "4H")


def _role_ema_col(trigger: str, structure: str, context: str) -> dict[str, str]:
    """Map each frame label to the EMA column the packet prints for it, by ROLE (context → ema_50,
    structure/trigger → ema_20) — the same mapping `FUTURES_FRAME_EMA` encodes for 4H/1H/15m."""
    return {
        context: _REGIME_ROLE_WINDOW["context"][1],
        structure: _REGIME_ROLE_WINDOW["structure"][1],
        trigger: _REGIME_ROLE_WINDOW["trigger"][1],
    }


def build_feature_engineering_block(
    timeframe_data: dict[str, pd.DataFrame | None],
    mode: str,
    current_price: float | None,
    roles: tuple[str, str, str] | None = None,
    symbol: str = "",
    facts: dict | None = None,
    reference_block: str | None = None,
    extras_block: str | None = None,
) -> str:
    """Build the objective packet used by both Manual and Auto Scan planner.

    All three timeframes receive the same indicator treatment. For SPOT they are listed LARGE →
    SMALL by timeframe duration (4H → 1H → 15m, 1D → 4H → 1H or 1M → 1W → 1D) — the direction the
    FUTURES packet reads in — and the header mirrors the FUTURES header. Each SPOT frame prints the
    SAME per-candle column blocks the FUTURES packet prints (`_futures_candle_block`, one shared
    renderer) followed by the frame's indicator line, the trailing indicator series and the live
    candle line, so the SPOT packet is the FUTURES packet shape over Spot candles. The system prompt
    tells the model how to use the roles, while Python still avoids deciding trend or entry. Only
    standard formula-defined indicators appear; no tunable Python pattern detector is added.

    When ``facts`` is passed, every printed number — per-candle `o_/h_/l_/c_/vr_/tb_/rng_/cl_`, the
    frame indicators and the `regime_*` rows — is mirrored into it under the same key naming the
    FUTURES packet uses (`atr14_1h`, `c_4h_t0`, `regime_4h_width_pct`, …). `build_spot_packet` is
    the caller that owns that dict for SPOT.

    ``reference_block`` is the already rendered `== MỨC THAM CHIẾU ==` text (see
    `reference_levels_block`); when passed it is inserted exactly where the FUTURES packet prints
    it — after the frames, before `REGIME_CONTEXT`.
    """
    from core.analyze import (
        FUTURES_DISPLAY, SPOT_DISPLAY, VN_TZ, _mode_frame_roles, _v50_indicator_series, _v50_live_line, fmt, utc_now,
    )
    facts = facts if facts is not None else {}
    trigger, structure, context = roles or _mode_frame_roles(mode)
    labels = list(roles or _mode_frame_roles(mode))
    if mode == "spot":
        # Descending by duration — the same direction FUTURES_FRAME_ORDER reads in.
        labels = frames_large_to_small(labels)
    ema_by_label = _role_ema_col(trigger, structure, context)
    role_default_display = {context: 18, structure: 30, trigger: 48}
    created = utc_now().astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M")
    lines = [
        "OBJECTIVE_MARKET_PACKET",
        f"Symbol {symbol} | {'FUTURES' if mode == 'futures' else 'SPOT'} | tạo lúc {created} | giờ VN (UTC+7)",
        "Dữ liệu trong packet là số liệu thị trường; bạn tự phân tích và tự quyết định hướng cùng kế hoạch.",
        "Mọi giá của mỗi timestamp trong packet: giờ Việt Nam (UTC+7), hậu tố VN.",
        "Packet xếp bản đồ tổng quan (REGIME_CONTEXT, MỨC THAM CHIẾU, CẤU TRÚC SWING) lên đầu để đọc bối cảnh trước khi xem bảng nến.",
    ]
    atr_ref = None
    if mode == "spot":
        # The distance column of `== MỨC THAM CHIẾU ==` is measured in the STRUCTURE frame's ATR14
        # (Futures uses its 1H, which is its structure frame too) — same note line as Futures.
        structure_row = _analysis_row(timeframe_data.get(structure))
        atr_ref = _safe_float(structure_row.get("atr_14")) if structure_row is not None else None
        if atr_ref:
            facts[f"atr14_{structure.lower()}"] = atr_ref
            lines.append(
                f"Khoảng cách trong [ ]: (mức − giá)/giá theo %, và theo ATR {structure} "
                f"(atr14_{structure.lower()}). Dấu + = mức nằm trên giá."
            )
        else:
            lines.append("Khoảng cách trong [ ]: (mức − giá)/giá theo %. Dấu + = mức nằm trên giá.")
        # Macro overview FIRST (matches prompt Step 0 -> Step 1..3 causal reading order).
        lines += ["", *regime_context(timeframe_data, current_price, facts, roles=(trigger, structure, context))]
    if reference_block:
        lines.append(reference_block)
    if extras_block:
        lines += ["", extras_block]
    for label in labels:
        df = timeframe_data.get(label)
        row = _analysis_row(df)
        if row is None:
            continue
        if mode == "spot":
            display_n = (
                SPOT_DISPLAY.get(label)
                if roles is None and label in SPOT_DISPLAY
                else role_default_display.get(label, 48)
            )
            candle_block = _futures_candle_block(
                label, df, display_n, current_price, atr_ref, facts,
                show_vwap=(label == "15m"), ema_col=ema_by_label[label],
            )
            if candle_block:
                lines += ["", candle_block]
        # Same indicator set as Futures: EMA20/50/200, RSI14, ADX, ATR, vol_ratio, rng, cl%.
        lines.append(
            f"{label} chỉ báo trên nến đóng t0: "
            f"EMA20={fmt(_safe_float(row.get('ema_20')))}, EMA50={fmt(_safe_float(row.get('ema_50')))}, "
            f"EMA200={fmt(_safe_float(row.get('ema_200')))}, "
            f"RSI14={fmt(_safe_float(row.get('rsi_14')),1)}, "
            f"ADX14={fmt(_safe_float(row.get('adx_14')),1)}, ATR14={fmt(_safe_float(row.get('atr_14')))}, "
            f"vol_ratio={fmt(_safe_float(row.get('vol_ratio')),2)}x, "
            f"rng={fmt(_safe_float(row.get('rng')),2)}, cl%={fmt(_safe_float(row.get('cl_pct')),1)}."
        )
        indicator_series = _v50_indicator_series(label, df)
        if indicator_series:
            lines.append(indicator_series)
        # Mirror every printed indicator into `facts` under the FUTURES key naming for that frame.
        for name, col in _SPOT_FRAME_FACT_COLS:
            value = _safe_float(row.get(col))
            if value is not None:
                facts[f"{name}_{label.lower()}"] = value
        if label == "15m":
            vwap = _safe_float(row.get("vwap"))
            if vwap is not None:
                facts["vwap_15m"] = vwap
        if mode == "spot":
            live = _v50_live_line(label, df)
            if live:
                lines.append(live)
    return "\n".join(lines)


def build_feature_snapshot(
    timeframe_data: dict[str, pd.DataFrame | None],
    mode: str,
    current_price: float | None,
    roles: tuple[str, str, str] | None = None,
) -> str:
    """Compact packet stored to `predictions.feature_snapshot` for later inspection — never sent to
    the model. Left over from the removed Prefilter stage this used to feed; kept only as a DB record
    of standard-indicator values + recent closed candles at analysis time, same data shape as the
    Planner packet but smaller.
    """
    from core.analyze import _mode_frame_roles, _v50_closed_df, _v50_time_value, fmt
    trigger, trend, big = roles or _mode_frame_roles(mode)
    lines = [
        f"Mode={'FUTURES' if mode == 'futures' else 'SPOT'}; price={fmt(current_price)}",
    ]
    # Same frame order as the planner packet: SPOT lists frames LARGE → SMALL by duration.
    labels = frames_large_to_small((trigger, trend, big)) if mode == "spot" else (trigger, trend, big)
    # timing 12, trend 16, macro 6. SPOT uses the same allocation, mapped to the corresponding roles.
    recent_counts = {trigger: 12, trend: 16, big: 6}
    for label in labels:
        df = timeframe_data.get(label)
        closed = _v50_closed_df(df)
        row = _analysis_row(df) if df is not None and not df.empty else None
        if row is None:
            lines.append(f"{label}: N/A")
            continue
        lines.append(
            f"{label} latest: O={fmt(_safe_float(row.get('open')))},H={fmt(_safe_float(row.get('high')))},"
            f"L={fmt(_safe_float(row.get('low')))},C={fmt(_safe_float(row.get('close')))},"
            f"EMA20/50/200={fmt(_safe_float(row.get('ema_20')))}/{fmt(_safe_float(row.get('ema_50')))}/{fmt(_safe_float(row.get('ema_200')))},"
            f"RSI14={fmt(_safe_float(row.get('rsi_14')),1)},"
            f"ATR14={fmt(_safe_float(row.get('atr_14')))},"
            f"vol_ratio={fmt(_safe_float(row.get('vol_ratio')),2)}x,"
            f"adx14={fmt(_safe_float(row.get('adx_14')),1)},"
            f"rng={fmt(_safe_float(row.get('rng')),2)},"
            f"cl%={fmt(_safe_float(row.get('cl_pct')),1)},"
            f"takerBuy={fmt(_taker_buy_ratio(row),1)}%"
        )
        if closed is not None and not closed.empty:
            compact=[]
            cvd = 0.0
            for _, candle in closed.tail(recent_counts[label]).iterrows():
                taker = _taker_buy_ratio(candle)
                cvd += _candle_delta(candle)
                compact.append(
                    f"{_v50_time_value(candle)} O={fmt(_safe_float(candle.get('open')))} "
                    f"H={fmt(_safe_float(candle.get('high')))} L={fmt(_safe_float(candle.get('low')))} "
                    f"C={fmt(_safe_float(candle.get('close')))} "
                    f"vol={fmt(_safe_float(candle.get('vol_ratio')),2)}x "
                    f"tb={fmt(taker,1) if taker is not None else 'N/A'}% "
                    f"cvd={fmt(cvd,0)}"
                )
            lines.append(f"{label} recent closed ({len(compact)}): " + " || ".join(compact))
    return "\n".join(lines)


def _futures_time_label(row) -> str:
    from core.analyze import _v50_timestamp_value
    ts = _v50_timestamp_value(row)
    if ts is None or pd.isna(ts):
        return "-- --:--"
    try:
        return ts.tz_convert("Asia/Ho_Chi_Minh").strftime("%m-%d %H:%M")
    except Exception:
        return "-- --:--"


def _futures_dist_text(level: float | None, price: float | None, atr_ref: float | None) -> str:
    if level is None or price is None or not price:
        return ""
    pct = (level - price) / abs(price) * 100.0
    if atr_ref:
        return f"[{pct:+.2f}% | {(level - price) / atr_ref:+.1f}atr]"
    return f"[{pct:+.2f}%]"


def _futures_candle_block(
    label: str,
    df: pd.DataFrame | None,
    display_n: int,
    price: float | None,
    atr_ref: float | None,
    facts: dict,
    show_vwap: bool = False,
    ema_col: str | None = None,
) -> str:
    """Per-candle column block — the ONE renderer, used by the Futures AND the Spot packet.

    `ema_col` is the EMA column printed for this frame (`FUTURES_FRAME_EMA[label]` when not given,
    i.e. ema_50 for the 4H context frame and ema_20 for 1H/15m). The Spot packet passes it by role
    so its 1D/1W/1M frames print the same column, and its 4H/1H/15m frames print exactly what the
    Futures packet prints. Everything else — tag numbering (t0/t-1), the trimmed old segment, the
    full-column newest segment, the `o_/h_/l_/c_/vr_/tb_/rng_/cl_` facts keys — is shared.
    """
    from core.analyze import FUTURES_FRAME_EMA, FUTURES_FULL_COLS_N, _v50_closed_df, fmt
    closed = _v50_closed_df(df)
    if closed is None or closed.empty:
        return ""
    rows = closed.tail(display_n)
    frame_key = label.lower()
    ema_col = ema_col or FUTURES_FRAME_EMA[label]
    total = len(rows)
    full_n = min(max(1, FUTURES_FULL_COLS_N), total)
    # Two segments: the older one (trimmed columns) then the newest one (full columns); if the total <= N there is only one full-column segment.
    has_old_segment = total > full_n
    old_count = total - full_n if has_old_segment else 0
    new_count = full_n if has_old_segment else total

    def _base_parts(tag: str, row) -> list[str]:
        parts = [
            tag,
            _futures_time_label(row),
            f"{fmt(_safe_float(row.get('open')))} {fmt(_safe_float(row.get('high')))} "
            f"{fmt(_safe_float(row.get('low')))} {fmt(_safe_float(row.get('close')))}",
            fmt(_safe_float(row.get(ema_col))),
        ]
        if show_vwap:
            parts.append(fmt(_safe_float(row.get("vwap"))))
        return parts

    def _register(row, tag: str, full_cols: bool) -> None:
        facts[f"o_{frame_key}_{tag}"] = _safe_float(row.get("open"))
        facts[f"h_{frame_key}_{tag}"] = _safe_float(row.get("high"))
        facts[f"l_{frame_key}_{tag}"] = _safe_float(row.get("low"))
        facts[f"c_{frame_key}_{tag}"] = _safe_float(row.get("close"))
        if not full_cols:
            return
        vr = _safe_float(row.get("vol_ratio"))
        tb = _taker_buy_ratio(row)
        rng = _safe_float(row.get("rng"))
        cl = _safe_float(row.get("cl_pct"))
        if vr is not None:
            facts[f"vr_{frame_key}_{tag}"] = vr
        if tb is not None:
            facts[f"tb_{frame_key}_{tag}"] = tb
        if rng is not None:
            facts[f"rng_{frame_key}_{tag}"] = rng
        if cl is not None:
            facts[f"cl_{frame_key}_{tag}"] = cl

    out: list[str] = []
    if has_old_segment:
        vwap_col = " | vwap" if show_vwap else ""
        out.append(f"== {label}: đoạn cũ, {old_count} nến == cột: n | thời gian | O H L C | ema{vwap_col}")
        for i, (_, row) in enumerate(rows.iloc[:old_count].iterrows()):
            k = total - 1 - i
            tag = "t0" if k == 0 else f"t-{k}"
            out.append(" | ".join(_base_parts(tag, row)))
            _register(row, tag, full_cols=False)
    vwap_col = " | vwap" if show_vwap else ""
    out.append(
        f"== {label}: đoạn gần nhất, {new_count} nến (đủ cột) == cột: n | thời gian | O H L C | ema{vwap_col}"
        " | vr | tb% | rng | cl%"
    )
    start = old_count
    for i, (_, row) in enumerate(rows.iloc[start:].iterrows(), start=start):
        k = total - 1 - i
        tag = "t0" if k == 0 else f"t-{k}"
        parts = _base_parts(tag, row)
        vr = _safe_float(row.get("vol_ratio"))
        tb = _taker_buy_ratio(row)
        rng = _safe_float(row.get("rng"))
        cl = _safe_float(row.get("cl_pct"))
        parts += [
            f"{fmt(vr, 2)}x" if vr is not None else "N/A",
            f"{fmt(tb, 1)}%" if tb is not None else "N/A",
            fmt(rng, 2) if rng is not None else "N/A",
            f"{fmt(cl, 0)}" if cl is not None else "N/A",
        ]
        out.append(" | ".join(parts))
        _register(row, tag, full_cols=True)
    return "\n".join(out)


def _futures_singles_block(label: str, df: pd.DataFrame | None, price: float | None, atr_ref: float | None, facts: dict) -> str:
    from core.analyze import fmt
    row = _analysis_row(df)
    if row is None:
        return ""
    frame_key = label.lower()
    bits = []
    spec = [
        (f"ema20_{frame_key}", "ema_20"),
        (f"ema50_{frame_key}", "ema_50"),
        (f"ema200_{frame_key}", "ema_200"),
        (f"atr14_{frame_key}", "atr_14"),
        (f"rsi14_{frame_key}", "rsi_14"),
        (f"adx14_{frame_key}", "adx_14"),
    ]
    if label == "15m":
        spec.append(("vwap_15m", "vwap"))
    for key, col in spec:
        v = _safe_float(row.get(col))
        if v is None:
            continue
        facts[key] = v
        if col == "atr_14":
            bits.append(f"{key}={fmt(v)}")
        elif col in ("rsi_14", "adx_14"):
            bits.append(f"{key}={fmt(v, 1)}")
        else:
            bits.append(f"{key}={fmt(v)} {_futures_dist_text(v, price, atr_ref)}")
    return " | ".join(bits)


def _futures_hh_ll(df: pd.DataFrame | None, n: int) -> tuple[float | None, float | None]:
    from core.analyze import _v50_closed_df
    closed = _v50_closed_df(df)
    if closed is None or closed.empty:
        return None, None
    window = closed.tail(max(1, n))
    try:
        return float(window["high"].max()), float(window["low"].min())
    except Exception:
        return None, None


# ─── Reference levels (prev_day_* / today_* / prev_week_*, hh_/ll_*) ───────────

# ONE renderer for both markets: the FUTURES packet and the SPOT packet print the exact same
# MỨC THAM CHIẾU block, so the SPOT prompt can document it with the FUTURES wording verbatim.

REFERENCE_LEVEL_KEYS = (
    "prev_day_high", "prev_day_low", "prev_day_close",
    "today_open", "today_high", "today_low",
    "prev_week_high", "prev_week_low",
)

REFERENCE_LEVELS_HEADER = "== MỨC THAM CHIẾU == key=giá [%, atr]"

# (key, frame label, N closed candles) — BOTH markets share this spec. The 3–6 hour rolling
# extremes (`hh_15m_12/24`, `ll_15m_12/24`) were REMOVED on purpose: they are the nearest numbers
# on screen, so a model anchors on them for TP/SL even though a 3-hour extreme is not a
# support/resistance level. The trigger frame keeps only its 12-hour boundary, and the structure /
# context frames get wide boundaries that actually bound a trade held for hours.
FUTURES_HH_LL_SPEC = (
    ("hh_15m_48", "15m", 48), ("ll_15m_48", "15m", 48),
    ("hh_1h_24", "1H", 24), ("ll_1h_24", "1H", 24),
    ("hh_1h_48", "1H", 48), ("ll_1h_48", "1H", 48),
    ("hh_4h_18", "4H", 18), ("ll_4h_18", "4H", 18),
)


STRUCTURE_SWING_HEADER = (
    "== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ == "
    "(chỉ nến đã đóng; [%, atr] tính tới giá hiện tại; 'đã bị phá' = có nến đóng vượt qua)"
)

# A pivot needs `wing` lower highs on each side (or higher lows) to count as a swing point.
SWING_PIVOT_WING = 2
# How many confirmed swings print per frame, and how far back the "historical boundary" search
# reads (the frames hold 300 closed candles, so this never needs another REST call).
SWING_PRINT_N = 4


def _swing_pivots(df: pd.DataFrame | None, wing: int = SWING_PIVOT_WING) -> list[dict]:
    """Confirmed fractal swings of one frame, chronological: ``{kind, price, index, broken}``.

    ``broken`` means a LATER closed candle closed beyond the level, i.e. it is no longer an
    unmitigated boundary. Only closed candles are read (`_v50_closed_df`), so a live candle can
    never move a printed swing.
    """
    from core.analyze import _v50_closed_df
    closed = _v50_closed_df(df)
    if closed is None or closed.empty:
        return []
    try:
        highs = pd.to_numeric(closed["high"], errors="coerce").tolist()
        lows = pd.to_numeric(closed["low"], errors="coerce").tolist()
        closes = pd.to_numeric(closed["close"], errors="coerce").tolist()
    except Exception:  # noqa: BLE001 — a frame without OHLC has no structure
        return []
    if len(highs) < (2 * wing + 3):
        return []
    out: list[dict] = []
    for i in range(wing, len(highs) - wing):
        hi = highs[i]
        lo = lows[i]
        if hi is None or lo is None or pd.isna(hi) or pd.isna(lo):
            continue
        try:
            ts = _futures_time_label(closed.iloc[i])
        except Exception:  # noqa: BLE001 — a frame without a timestamp column still prints price
            ts = "-- --:--"
        left_hi = highs[i - wing:i]
        right_hi = highs[i + 1:i + wing + 1]
        left_lo = lows[i - wing:i]
        right_lo = lows[i + 1:i + wing + 1]
        if all(v is not None and not pd.isna(v) and hi > v for v in left_hi + right_hi):
            later = [c for c in closes[i + 1:] if c is not None and not pd.isna(c)]
            broken = any(c > hi for c in later)
            out.append({"kind": "high", "price": float(hi), "index": i, "broken": broken, "ts": ts})
        if all(v is not None and not pd.isna(v) and lo < v for v in left_lo + right_lo):
            later = [c for c in closes[i + 1:] if c is not None and not pd.isna(c)]
            broken = any(c < lo for c in later)
            out.append({"kind": "low", "price": float(lo), "index": i, "broken": broken, "ts": ts})
    return out


def structure_swing_block(
    timeframe_data: dict[str, pd.DataFrame | None],
    current_price: float | None,
    atr_ref: float | None,
    facts: dict,
    roles: tuple[str, str, str] | None = None,
) -> str:
    """Objective swing structure + nearest unmitigated boundaries above/below price.

    The packet used to expose only rolling extremes, so a model could not tell a real swing
    from the lowest low of the last three hours, and had no sight of boundaries older than the
    printed window (a symptom when price dumps/pumps straight through it). This block prints
    confirmed fractal swings per structure/context frame plus the nearest unbroken pivots on each
    side of price. It states measurements only — never a recommendation to put SL/TP anywhere.
    """
    from core.analyze import FUTURES_REGIME_ROLES, fmt
    if current_price is None or float(current_price) <= 0:
        return ""
    trigger, structure, context = roles or FUTURES_REGIME_ROLES
    lines: list[str] = []
    pivots_by_frame: dict[str, list[dict]] = {}
    for label in dict.fromkeys((context, structure)):
        pivots = [
            {**p, "frame": label}
            for p in _swing_pivots(timeframe_data.get(label))
        ]
        pivots_by_frame[label] = pivots
        if not pivots:
            continue
        highs = [p for p in pivots if p["kind"] == "high"][-SWING_PRINT_N:]
        lows = [p for p in pivots if p["kind"] == "low"][-SWING_PRINT_N:]
        for kind, items, key_prefix in (("high", list(reversed(highs)), "swing_high"),
                                        ("low", list(reversed(lows)), "swing_low")):
            if not items:
                continue
            bits = []
            for n, p in enumerate(items, 1):
                facts[f"{key_prefix}_{label.lower()}_{n}"] = p["price"]
                state = "đã bị phá" if p["broken"] else "chưa bị đóng vượt"
                bits.append(
                    f"{p['ts']} {fmt(p['price'])} "
                    f"{_futures_dist_text(p['price'], current_price, atr_ref)} ({state})"
                )
            title = "swing highs" if kind == "high" else "swing lows"
            lines.append(f"{label} {title} (gần nhất→cũ): " + " | ".join(bits))
    # Nearest UNBROKEN pivots across the context + structure frames (context iterated first so a
    # shared extremum keeps its higher-timeframe tag instead of duplicating across two slots).
    def _dedup_boundaries(candidates: list[dict]) -> list[dict]:
        unique: list[dict] = []
        for item in candidates:
            existing = next(
                (u for u in unique if abs(u["price"] - item["price"]) / max(abs(u["price"]), 1e-12) < 1e-5),
                None,
            )
            if existing is None:
                unique.append(item)
            elif existing.get("frame") != context and item.get("frame") == context:
                existing["frame"] = context
                existing["ts"] = item["ts"]
        return unique

    pool: list[dict] = [p for pts in pivots_by_frame.values() for p in pts if not p["broken"]]
    above = _dedup_boundaries(sorted(
        (p for p in pool if p["kind"] == "high" and p["price"] > float(current_price)),
        key=lambda p: p["price"],
    ))
    below = _dedup_boundaries(sorted(
        (p for p in pool if p["kind"] == "low" and p["price"] < float(current_price)),
        key=lambda p: -p["price"],
    ))
    if above:
        bits = []
        for n, p in enumerate(above[:3], 1):
            facts[f"resistance_above_{n}"] = p["price"]
            bits.append(f"[{p['frame']}] {p['ts']} {fmt(p['price'])} "
                        f"{_futures_dist_text(p['price'], current_price, atr_ref)}")
        lines.append("Kháng cự/cản lịch sử CHƯA bị phá phía TRÊN (gần→xa): " + " | ".join(bits))
    if below:
        bits = []
        for n, p in enumerate(below[:3], 1):
            facts[f"support_below_{n}"] = p["price"]
            bits.append(f"[{p['frame']}] {p['ts']} {fmt(p['price'])} "
                        f"{_futures_dist_text(p['price'], current_price, atr_ref)}")
        lines.append("Hỗ trợ/cản lịch sử CHƯA bị phá phía DƯỚI (gần→xa): " + " | ".join(bits))
    if not lines:
        return ""
    return "\n".join(["", STRUCTURE_SWING_HEADER, *lines])


def reference_levels_block(
    timeframe_data: dict[str, pd.DataFrame | None],
    ref_levels: dict | None,
    current_price: float | None,
    atr_ref: float | None,
    facts: dict,
    hh_ll_spec=FUTURES_HH_LL_SPEC,
    roles: tuple[str, str, str] | None = None,
) -> str:
    """Render the `== MỨC THAM CHIẾU ==` block — shared by the Futures and Spot packets.

    `ref_levels` comes from `_fetch_daily_weekly_levels`; the hh_/ll_ rows come from
    `hh_ll_spec` (closed candles only). Every printed level is mirrored into `facts` with the
    same key. The `== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ ==` block is appended right after it, so
    both markets get confirmed swings and the nearest unbroken boundaries in the same place.
    `roles` is `(trigger, structure, context)`; it defaults to the Futures set.
    """
    from core.analyze import fmt
    ref_lines = []
    for key in REFERENCE_LEVEL_KEYS:
        v = (ref_levels or {}).get(key)
        if v is None:
            continue
        facts[key] = float(v)
        ref_lines.append(f"{key}={fmt(float(v))} {_futures_dist_text(float(v), current_price, atr_ref)}")
    for key, label, n in hh_ll_spec:
        hi, lo = _futures_hh_ll(timeframe_data.get(label), n)
        v = hi if key.startswith("hh_") else lo
        if v is None:
            continue
        facts[key] = float(v)
        ref_lines.append(f"{key}={fmt(float(v))} {_futures_dist_text(float(v), current_price, atr_ref)}")
    structure = structure_swing_block(timeframe_data, current_price, atr_ref, facts, roles)
    if not ref_lines:
        return structure
    return "\n".join(["", REFERENCE_LEVELS_HEADER, " | ".join(ref_lines)]) + structure


def build_spot_reference_levels_block(
    timeframe_data: dict[str, pd.DataFrame | None],
    ref_levels: dict | None,
    current_price: float | None,
    roles: tuple[str, str, str] | None = None,
    facts: dict | None = None,
) -> str:
    """Spot daily/weekly reference levels — the same block the Futures packet prints.

    `_fetch_daily_weekly_levels` reads public `1d`/`1w` klines, so it works for Spot unchanged;
    this only renders the levels into the Spot packet (`build_spot_packet`), in the same position
    Futures uses: after the objective packet, before the order-book context. The distance column
    uses the structure frame's ATR14 (Futures uses its 1H) and degrades to a plain % when that ATR
    is unavailable.

    `hh_ll_spec` is `FUTURES_HH_LL_SPEC`, the very spec the Futures packet passes: the keys are
    identical for the frames both markets use (15m, 1H) and a Spot-only frame (4H/1D/1W/1M) prints
    no hh_/ll_ line at all — exactly like Futures with a frame outside the spec. `facts` (optional)
    collects every printed level key for key, like the Futures packet.
    """
    from core.analyze import _mode_frame_roles
    spot_roles = roles or _mode_frame_roles("spot")
    structure = spot_roles[1]
    row = _analysis_row(timeframe_data.get(structure))
    atr_ref = _safe_float(row.get("atr_14")) if row is not None else None
    return reference_levels_block(
        timeframe_data, ref_levels, current_price, atr_ref,
        facts if facts is not None else {}, FUTURES_HH_LL_SPEC, roles=spot_roles,
    )


def _price_change_windows(df_1h: pd.DataFrame | None) -> dict:
    """`price_chg_1h/4h/24h` — % price change over the last 1/4/24 closed-style 1H candles.

    The Futures packet gets the same three keys from `_futures_oi_price_changes` (public 1h
    klines). Spot has no OI/funding endpoint, but the PRICE change is ordinary market data, so
    Spot computes the identical keys from its own 1H frame with the identical formula — same key
    names, same %. Returns {} when there is no 1H frame (the long-term set 1D/1W/1M).
    """
    out: dict = {}
    if df_1h is None or df_1h.empty:
        return out
    closes = [float(v) for v in pd.to_numeric(df_1h["close"], errors="coerce").dropna().tolist()]
    if len(closes) < 2:
        return out
    last = closes[-1]
    for name, back in (("price_chg_1h", 1), ("price_chg_4h", 4), ("price_chg_24h", 24)):
        if len(closes) > back and closes[-1 - back]:
            out[name] = (last - closes[-1 - back]) / abs(closes[-1 - back]) * 100.0
    return out


SPOT_MARKET_EXTRAS_HEADER = (
    "== BIẾN ĐỘNG GIÁ & TAKER == "
    "(price_chg_* là % thay đổi giá 1h/4h/24h; taker_buy_pct_* là % volume mua chủ động trên cửa sổ 1h/4h)"
)

_SPOT_EXTRA_KEYS = ("price_chg_1h", "price_chg_4h", "price_chg_24h",
                    "taker_buy_pct_1h", "taker_buy_pct_4h")


def _spot_market_extras_block(timeframe_data: dict[str, pd.DataFrame | None], facts: dict) -> str:
    """The market-wide measures Spot CAN compute, under the exact Futures key names.

    `price_chg_*` comes from the Spot 1H candles, `taker_buy_pct_*` from the same
    `_futures_taker_windows` helper the Futures packet uses (Spot klines carry
    `takerBuyBaseVolume`). The genuinely Futures-only families — `funding_*`, `oi_chg_*`,
    `long_short_*` — are NEVER produced here: Spot has no source for them.
    """
    values: dict = {}
    values.update(_price_change_windows(timeframe_data.get("1H")))
    values.update(_futures_taker_windows(timeframe_data.get("1H")))
    if not values:
        return ""
    for key in _SPOT_EXTRA_KEYS:
        if values.get(key) is not None:
            facts[key] = float(values[key])
    parts = [
        f"{key}={facts[key]:+.2f}" if key.startswith("price_chg") else f"{key}={facts[key]:.1f}%"
        for key in _SPOT_EXTRA_KEYS if key in facts
    ]
    if not parts:
        return ""
    return "\n".join(["", SPOT_MARKET_EXTRAS_HEADER, " | ".join(parts)])


def build_spot_packet(
    timeframe_data: dict[str, pd.DataFrame | None],
    ref_levels: dict | None,
    current_price: float | None,
    symbol: str = "",
    roles: tuple[str, str, str] | None = None,
) -> tuple[str, dict]:
    """Spot equivalent of `build_futures_packet`: the full planner packet plus its facts dict.

    Same contract and same section order as Futures: the objective packet (header + LARGE → SMALL
    frames with the shared per-candle column blocks + `REGIME_CONTEXT`), the
    `== MỨC THAM CHIẾU ==` block in the Futures position (after the frames, before the regime
    block), then the market-wide measures Spot can compute — `price_chg_*` and `taker_buy_pct_*`.
    Every printed indicator/level/candle/regime number is mirrored into the returned `facts` under
    the Futures key naming (`price` / `current_price` are added by the caller, exactly like
    Futures). The genuinely Futures-only families — funding, OI, long/short ratio — have no Spot
    source and are therefore absent.
    """
    facts: dict = {}
    reference_block = build_spot_reference_levels_block(
        timeframe_data, ref_levels, current_price, roles=roles, facts=facts,
    )
    extras = _spot_market_extras_block(timeframe_data, facts)
    text = build_feature_engineering_block(
        timeframe_data, "spot", current_price, roles=roles, symbol=symbol, facts=facts,
        reference_block=reference_block, extras_block=extras or None,
    )
    return text, facts


def _fetch_daily_weekly_levels(symbol: str) -> dict:
    from core.analyze import get_binance_klines
    ref: dict = {}
    try:
        daily = get_binance_klines(symbol, "1d", 10)
        if daily is not None and len(daily) >= 2:
            prev = daily.iloc[-2]
            live = daily.iloc[-1]
            ref["prev_day_high"] = float(prev["high"])
            ref["prev_day_low"] = float(prev["low"])
            ref["prev_day_close"] = float(prev["close"])
            ref["today_open"] = float(live["open"])
            ref["today_high"] = float(live["high"])
            ref["today_low"] = float(live["low"])
    except Exception:
        pass
    try:
        weekly = get_binance_klines(symbol, "1w", 3)
        if weekly is not None and len(weekly) >= 2:
            prev_w = weekly.iloc[-2]
            ref["prev_week_high"] = float(prev_w["high"])
            ref["prev_week_low"] = float(prev_w["low"])
    except Exception:
        pass
    return ref


def get_funding_rate_history(symbol: str, limit: int = 4) -> dict | None:
    from core.analyze import BINANCE_FUTURES_API_BASE, _binance_get_with_retry
    r = _binance_get_with_retry(
        f"{BINANCE_FUTURES_API_BASE}/fapi/v1/fundingRate",
        {"symbol": symbol, "limit": max(1, limit)},
        max_retries=1, timeout=10,
    )
    if r is None:
        return None
    try:
        data = r.json()
        if not data:
            return None
        rates_pct = [float(x["fundingRate"]) * 100 for x in data]
        return {"latest_pct": rates_pct[-1], "history_pct": rates_pct}
    except Exception:
        return None


def _futures_oi_price_changes(symbol: str) -> dict:
    from core.analyze import BINANCE_FUTURES_API_BASE, _binance_get_with_retry, get_binance_klines
    out: dict = {}
    try:
        r = _binance_get_with_retry(
            f"{BINANCE_FUTURES_API_BASE}/futures/data/openInterestHist",
            {"symbol": symbol, "period": "1h", "limit": 25},
            max_retries=1, timeout=10,
        )
        if r is not None:
            data = r.json()
            if isinstance(data, list) and len(data) >= 2:
                vals = [float(x["sumOpenInterest"]) for x in data]
                last = vals[-1]
                for name, back in (("oi_chg_1h", 1), ("oi_chg_4h", 4), ("oi_chg_24h", 24)):
                    if len(vals) > back and vals[-1 - back]:
                        out[name] = (last - vals[-1 - back]) / abs(vals[-1 - back]) * 100.0
    except Exception:
        pass
    try:
        kl = get_binance_klines(symbol, "1h", 26)
        if kl is not None and len(kl) >= 2:
            closes = [float(v) for v in kl["close"].tolist()]
            last = closes[-1]
            for name, back in (("price_chg_1h", 1), ("price_chg_4h", 4), ("price_chg_24h", 24)):
                if len(closes) > back and closes[-1 - back]:
                    out[name] = (last - closes[-1 - back]) / abs(closes[-1 - back]) * 100.0
    except Exception:
        pass
    return out


def _futures_taker_windows(df_1h: pd.DataFrame | None) -> dict:
    from core.analyze import _v50_closed_df
    out: dict = {}
    try:
        closed = _v50_closed_df(df_1h)
        if closed is None or closed.empty:
            return out
        for name, n in (("taker_buy_pct_1h", 1), ("taker_buy_pct_4h", 4)):
            window = closed.tail(n)
            vol = pd.to_numeric(window["volume"], errors="coerce").sum()
            tbv = pd.to_numeric(window["taker_buy_volume"], errors="coerce").sum()
            if vol and vol > 0 and pd.notna(tbv):
                out[name] = float(tbv) / float(vol) * 100.0
    except Exception:
        pass
    return out


def regime_context(
    timeframe_data: dict[str, pd.DataFrame | None],
    current_price: float | None,
    facts: dict,
    roles: tuple[str, str, str] | None = None,
) -> list[str]:
    """Objective regime/chop measurements — the ONE block both markets print.

    This is deliberately descriptive data, not a Python trade decision.  The
    Planner must decide whether the measurements represent trend, range, or a
    transition and may choose NO_TRADE.  Keeping the measurements in the
    packet makes that decision auditable instead of asking the model to infer
    regime from a long candle dump alone.

    `roles` is `(trigger, structure, context)`; it defaults to the Futures set, so
    `build_futures_packet` keeps printing exactly what it always printed. The SPOT packet calls
    this with its own frames, which makes its `REGIME_CONTEXT` identical in content, field set,
    labels and format — same `range_width` / `range_atr` / `range_position` / `alternations` /
    `net_move` / `ema_gap` / `ema_slope_4bars` / `adx14` columns, same `regime_<frame>_<field>`
    facts keys — measured over Spot candles.
    """
    from core.analyze import _v50_closed_df
    trigger, structure, context = roles or FUTURES_REGIME_ROLES
    window_by_label = {
        context: _REGIME_ROLE_WINDOW["context"],
        structure: _REGIME_ROLE_WINDOW["structure"],
        trigger: _REGIME_ROLE_WINDOW["trigger"],
    }
    lines = [
        "== REGIME_CONTEXT (phép đo thị trường; không phải tín hiệu mua/bán) ==",
        f"Cửa sổ tối đa nến đóng: {context}=6, {structure}=12, {trigger}=24; nếu lịch sử ngắn hơn thì dùng số nến hiện có. "
        "range_width=(đỉnh cao nhất−đáy thấp nhất)/close cuối; "
        "range_atr=độ rộng biên chia ATR14 cuối; range_position là giá ticker hiện tại trong biên nến đóng "
        "(0%=đáy, 100%=đỉnh; có thể ngoài 0–100). alternations đếm lần dấu đổi giữa các bước close liên tiếp; "
        "net_move là % từ close đầu đến close cuối; ema_gap là % giữa close cuối và EMA; "
        "ema_slope_4bars là % thay đổi EMA từ 4 nến trước đến nến cuối; ADX14 đo sức mạnh, không chỉ hướng.",
    ]
    # LARGE → SMALL: context frame first, exactly the Futures row order (4H, 1H, 15m).
    specs = tuple(
        (label, *window_by_label[label])
        for label in frames_large_to_small((context, structure, trigger))
    )
    regime_rows: dict[str, dict[str, float]] = {}
    for label, n, ema_col in specs:
        closed = _v50_closed_df(timeframe_data.get(label))
        if closed is None or len(closed) < max(4, n // 2):
            continue
        recent = closed.tail(n)
        last = recent.iloc[-1]
        close = _safe_float(last.get("close"))
        ema = _safe_float(last.get(ema_col))
        atr = _safe_float(last.get("atr_14"))
        if close is None or close <= 0:
            continue
        high = pd.to_numeric(recent["high"], errors="coerce").max()
        low = pd.to_numeric(recent["low"], errors="coerce").min()
        width_pct = (float(high) - float(low)) / close * 100.0 if pd.notna(high) and pd.notna(low) else None
        range_atr = width_pct / 100.0 * close / atr if width_pct is not None and atr and atr > 0 else None
        position_pct = ((current_price - float(low)) / (float(high) - float(low)) * 100.0
                        if current_price is not None and pd.notna(high) and pd.notna(low) and float(high) > float(low)
                        else None)
        closes = pd.to_numeric(recent["close"], errors="coerce").dropna()
        signs = closes.diff().dropna().map(lambda x: 1 if x > 0 else -1 if x < 0 else 0).tolist()
        alternations = sum(1 for a, b in zip(signs, signs[1:]) if a and b and a != b)
        net_move_pct = (float(closes.iloc[-1]) - float(closes.iloc[0])) / abs(float(closes.iloc[0])) * 100.0 if len(closes) >= 2 else None
        slope_base = _safe_float(recent.iloc[-5].get(ema_col)) if len(recent) >= 5 else None
        slope_pct = (ema - slope_base) / abs(slope_base) * 100.0 if ema is not None and slope_base else None
        row = {
            "width_pct": width_pct, "width_atr": range_atr, "position_pct": position_pct,
            "alternations": float(alternations), "net_move_pct": net_move_pct,
            "ema_gap_pct": (close - ema) / close * 100.0 if ema is not None else None,
            "ema_slope_pct": slope_pct, "adx": _safe_float(last.get("adx_14")),
        }
        regime_rows[label] = row
        prefix = label.lower().replace("m", "m")
        for key, value in row.items():
            if value is not None:
                facts[f"regime_{prefix}_{key}"] = float(value)
        parts = [f"{label}: range_width={width_pct:.2f}%" if width_pct is not None else f"{label}: range_width=N/A"]
        parts += [f"range_atr={range_atr:.2f}" if range_atr is not None else "range_atr=N/A",
                  f"range_position={position_pct:.1f}%" if position_pct is not None else "range_position=N/A",
                  f"alternations={alternations}",
                  f"net_move={net_move_pct:+.2f}%" if net_move_pct is not None else "net_move=N/A",
                  f"ema_gap={row['ema_gap_pct']:+.2f}%" if row["ema_gap_pct"] is not None else "ema_gap=N/A",
                  f"ema_slope_4bars={slope_pct:+.2f}%" if slope_pct is not None else "ema_slope_4bars=N/A",
                  f"adx14={row['adx']:.1f}" if row["adx"] is not None else "adx14=N/A"]
        lines.append(" | ".join(parts))
    if context in regime_rows and structure in regime_rows:
        lines.append("Không tự gán xu hướng từ khối này: phải đối chiếu ema_gap, ema_slope, net_move, ADX và biên độ với OHLC phía trên.")
    return lines


def _futures_regime_context(
    timeframe_data: dict[str, pd.DataFrame | None],
    current_price: float | None,
    facts: dict,
) -> list[str]:
    """Futures REGIME_CONTEXT — `regime_context` over the Futures frames (4H/1H/15m)."""
    return regime_context(timeframe_data, current_price, facts, FUTURES_REGIME_ROLES)


def _fetch_futures_derivs(symbol: str) -> dict:
    from core.analyze import get_long_short_ratio_context
    out: dict = {}
    funding = get_funding_rate_history(symbol, 4)
    if funding:
        out["funding"] = {"latest_pct": funding["latest_pct"], "history_pct": funding["history_pct"]}
        out["funding_hist"] = list(funding["history_pct"])
    out.update(_futures_oi_price_changes(symbol))
    try:
        ls = get_long_short_ratio_context(symbol)
        if ls:
            out["long_short_top"] = float(ls["top_ratio"])
            out["long_short_crowd"] = float(ls["global_ratio"])
    except Exception:
        pass
    return out


def build_futures_packet(
    timeframe_data: dict[str, pd.DataFrame | None],
    ref_levels: dict | None,
    derivs: dict | None,
    current_price: float | None,
    symbol: str = "",
) -> tuple[str, dict]:
    from core.analyze import FUTURES_DISPLAY, FUTURES_FRAME_ORDER, VN_TZ, _v50_indicator_series, _v50_live_line, fmt, utc_now
    facts: dict = {}
    created = utc_now().astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M")
    lines = [
        "OBJECTIVE_MARKET_PACKET",
        f"Symbol {symbol} | FUTURES | tạo lúc {created} | giờ VN (UTC+7)",
        "Dữ liệu trong packet là số liệu thị trường; bạn tự phân tích và tự quyết định hướng cùng kế hoạch.",
    ]
    df_1h = timeframe_data.get("1H")
    atr_ref = None
    try:
        row_1h = _analysis_row(df_1h)
        atr_ref = _safe_float(row_1h.get("atr_14")) if row_1h is not None else None
    except Exception:
        atr_ref = None
    if atr_ref:
        facts["atr14_1h"] = atr_ref
        lines.append("Khoảng cách trong [ ]: (mức − giá)/giá theo %, và theo ATR 1H (atr14_1h). Dấu + = mức nằm trên giá.")
    else:
        lines.append("Khoảng cách trong [ ]: (mức − giá)/giá theo %. Dấu + = mức nằm trên giá.")
    # 1) Macro overview FIRST so every subsequent candle token attends to regime & S/R levels.
    lines += ["", *_futures_regime_context(timeframe_data, current_price, facts)]
    ref_block = reference_levels_block(
        timeframe_data, ref_levels, current_price, atr_ref, facts, FUTURES_HH_LL_SPEC,
    )
    if ref_block:
        lines.append(ref_block)
    deriv_lines = []
    funding_hist = (derivs or {}).get("funding_hist") or []
    if funding_hist:
        facts["funding_last"] = float(funding_hist[-1])
        for i, v in enumerate(funding_hist, 1):
            facts[f"funding_{i}"] = float(v)
        bits = [f"funding_{i}={float(v):+.4f}" for i, v in enumerate(funding_hist, 1)]
        deriv_lines.append(" | ".join(bits) + f" (cũ→mới; funding_last = funding_{len(funding_hist)})")
    for key in ("oi_chg_1h", "oi_chg_4h", "oi_chg_24h", "price_chg_1h", "price_chg_4h", "price_chg_24h",
                "long_short_top", "long_short_crowd", "taker_buy_pct_1h", "taker_buy_pct_4h"):
        v = (derivs or {}).get(key)
        if v is None:
            continue
        facts[key] = float(v)
    oi_bits = [f"{k}={facts[k]:+.2f}" for k in ("oi_chg_1h", "oi_chg_4h", "oi_chg_24h") if k in facts]
    if oi_bits:
        deriv_lines.append(" | ".join(oi_bits))
    price_bits = [f"{k}={facts[k]:+.2f}" for k in ("price_chg_1h", "price_chg_4h", "price_chg_24h") if k in facts]
    if price_bits:
        deriv_lines.append(" | ".join(price_bits))
    ls_bits = [f"{k}={facts[k]:.2f}" for k in ("long_short_top", "long_short_crowd") if k in facts]
    if ls_bits:
        deriv_lines.append(" | ".join(ls_bits))
    tb_bits = [f"{k}={facts[k]:.1f}%" for k in ("taker_buy_pct_1h", "taker_buy_pct_4h") if k in facts]
    if tb_bits:
        deriv_lines.append(" | ".join(tb_bits))
    if deriv_lines:
        lines += ["", "== PHÁI SINH == (oi/price/funding tính theo %)", *deriv_lines]
    # 2) Per-frame OHLC + full t0 indicators + 8-bar trajectories + live candle, LARGE → SMALL.
    for label in FUTURES_FRAME_ORDER:
        df = timeframe_data.get(label)
        block = _futures_candle_block(label, df, FUTURES_DISPLAY.get(label, 24), current_price, atr_ref, facts, show_vwap=(label == "15m"))
        if not block:
            continue
        lines += ["", block]
        singles = _futures_singles_block(label, df, current_price, atr_ref, facts)
        if singles:
            lines.append(singles)
        indicator_series = _v50_indicator_series(label, df)
        if indicator_series:
            lines.append(indicator_series)
        live = _v50_live_line(label, df)
        if live:
            lines.append(live)
    return "\n".join(lines), facts
