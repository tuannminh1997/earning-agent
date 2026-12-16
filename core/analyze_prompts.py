"""Prompt assembly, plan rendering and user-facing output sanitising.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import numpy as np
import pandas as pd
import re
from pathlib import Path
from trading.packet import (
    _candle_delta,
    _live_candle_progress,
    _safe_float,
    _taker_buy_ratio,
)
from core.analyze_config import (
    BINANCE_QUOTE_ASSET,
    SPOT_DISPLAY,
    SPOT_FULL_COLS_N,
    SPOT_LONG_ROLES,
    VN_TZ,
)
from core.analyze_utils import (
    fmt,
    utc_now,
)
from core.telegram_icons import COIN, ENTRY, SL, TP1, TP2, direction_icon




# ─── Hybrid AI validator ─────────────────────────────────────────────────────


def _remove_hidden_liquidity_sections(text: str) -> str:
    """Hide liquidity sections/zones from the user-facing output; this data is for internal use only."""
    if not text:
        return text

    # Remove the block starting with the liquidity emoji/heading, up to the next section.
    text = re.sub(
        r"\n?💧\s*(?:Thanh khoản|Vùng thanh khoản|Heatmap|Vùng thanh lý)[\s\S]*?(?=\n\s*(?:🏆|📈|📉|Entry:|Lý do:|📊|⚠️)|\Z)",
        "\n",
        text,
        flags=re.IGNORECASE,
    )

    # Remove liquidity/liquidation zone list lines in case the model still scattered them elsewhere.
    text = re.sub(
        r"^\s*(?:Vùng\s+)?(?:thanh khoản|thanh lý|heatmap|vùng quét)[^\n]*\n?",
        "",
        text,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    text = re.sub(
        r"^\s*Vùng\s+thanh\s+khoản\s+(?:dưới|trên)[^\n]*\n?",
        "",
        text,
        flags=re.IGNORECASE | re.MULTILINE,
    )

    # Clean up extra whitespace after removing the block.
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text




def sanitize_user_output(output: str) -> str:
    """Clean up confusing wording and internal technical labels before sending to the user / saving full_response."""
    replacements = {
        "swing gần": "đỉnh/đáy gần",
        "Spot gần": "Đỉnh/đáy gần",
        "swing lớn": "biên lớn",
        "Spot lớn": "Biên lớn",
        "MARKET_REGIME_DO_PYTHON_PHAN_LOAI": "phân loại thị trường do Python",
        "FEATURE_ENGINEERING_DO_PYTHON_TINH_SAN": "dữ liệu kỹ thuật do Python tính sẵn",
        "REGIME_CHINH": "xu hướng chính",
        "BULL_TREND": "xu hướng tăng",
        "BEAR_TREND": "xu hướng giảm",
        "RANGE_CHOPPY": "đi ngang/nhiễu",
        "MIXED_UNCLEAR": "chưa rõ xu hướng",
        "MIXED_TRANSITION": "trạng thái chuyển pha",
        "TRENDING_UP": "xu hướng tăng rõ",
        "TRENDING_DOWN": "xu hướng giảm rõ",
        "HIGH_VOLATILITY_RISK": "rủi ro biến động mạnh",
        "LOW_LIQUIDITY_RISK": "rủi ro thanh khoản thấp",
        "LOWER_TIMEFRAME_PULLBACK_AGAINST_STRUCTURE": "khung nhỏ đang hồi ngược cấu trúc lớn",
        "HIGH_VOLATILITY": "biến động mạnh",
        "LOW_VOLATILITY": "biến động thấp",
        "NORMAL_VOLATILITY": "biến động bình thường",
        "HIGH_VOLUME": "khối lượng cao",
        "LOW_VOLUME": "khối lượng thấp",
        "NORMAL_VOLUME": "khối lượng bình thường",
        "EMA_TANG": "EMA nghiêng tăng",
        "EMA_GIAM": "EMA nghiêng giảm",
        "EMA_DAN_XEN": "EMA đan xen",
        "modifier": "ghi chú",
    }
    text = output or ""

    # Clean up typos/English labels the model sometimes slips into the user-facing output.
    text = re.sub(r"\bNO[_\s-]?TRADE\b", "NO TRADE", text, flags=re.IGNORECASE)
    text = re.sub(r"\bREJECTED[_\s-]?PLAN\b", "kế hoạch bị từ chối", text, flags=re.IGNORECASE)
    text = re.sub(r"\bsweep\b", "quét thanh khoản", text, flags=re.IGNORECASE)
    text = re.sub(r"\breclaim\b", "lấy lại vùng", text, flags=re.IGNORECASE)
    text = re.sub(r"\brisk\s*/\s*reward\b", "tỷ lệ lời/lỗ", text, flags=re.IGNORECASE)
    text = re.sub(r"\brisk\s*-\s*reward\b", "tỷ lệ lời/lỗ", text, flags=re.IGNORECASE)
    text = re.sub(r"(?<![a-zA-Z\-])\brisk\b(?![\-a-zA-Z])", "rủi ro", text, flags=re.IGNORECASE)
    text = re.sub(r"\breward\b", "lợi nhuận kỳ vọng", text, flags=re.IGNORECASE)
    text = re.sub(r"\bNếuu\b", "Nếu", text, flags=re.IGNORECASE)
    text = re.sub(r"\bNếuuu+\b", "Nếu", text, flags=re.IGNORECASE)
    # Replace longer internal labels first so overlapping terms do not leave fragments.
    for old in sorted(replacements, key=len, reverse=True):
        text = text.replace(old, replacements[old])

    # Clean MACD histogram labels with a dedicated regex so words like "history" aren't accidentally mangled.
    text = re.sub(r"\bMACD[_\s-]*hist(?:ogram)?\b", "động lượng MACD", text, flags=re.IGNORECASE)
    text = re.sub(r"\bhist(?:ogram)?\b", "động lượng MACD", text, flags=re.IGNORECASE)

    # Keep the public output minimal: don't show extra metadata or legacy sections.
    text = re.sub(r"^\s*Xu hướng:[^\n]*\n?", "", text, flags=re.IGNORECASE | re.MULTILINE)
    text = re.sub(r"^\s*Giá:[^\n]*\n?", "", text, flags=re.IGNORECASE | re.MULTILINE)
    # For LONG/SHORT, older explanation blocks may be hidden to keep the public output concise.
    # For NO TRADE, the explanation is the main content that helps the user understand why the planner stayed out;
    # never remove the Reason/Main Scenario block just because there's no Risk section after it.
    is_no_trade_output = bool(
        re.search(
            r"(?:QUYẾT\s+ĐỊNH|Trạng\s+thái)\s*:\s*NO\s+TRADE\b",
            text,
            flags=re.IGNORECASE,
        )
    )
    if not is_no_trade_output:
        text = re.sub(
            r"\n?\s*(?:📊\s*)?(?:Lý\s*do|Kịch\s*bản\s*chính)\s*:[\s\S]*?(?=\n\s*⚠️\s*Rủi\s*ro\s*:|\n\s*\[\[TEOPARD_|\Z)",
            "\n",
            text,
            flags=re.IGNORECASE,
        )
    text = _remove_hidden_liquidity_sections(text)

    return text




def log_hidden_rejection(symbol: str, mode: str, pred: dict, validation_errors: list[str], output: str) -> None:
    """Log only technical parse/format rejection details; no Python market scoring."""
    try:
        print("[TEOPARD_TECHNICAL_REJECT]", flush=True)
        print(f"symbol={symbol} mode={mode} direction={pred.get('direction')}", flush=True)
        print("errors=" + " | ".join(str(e) for e in (validation_errors or [])), flush=True)
        print("output_preview=" + (output or "")[:1500].replace("\n", " "), flush=True)
    except Exception:
        pass




def _load_prompt_file(*filenames: str) -> str:
    """Load a prompt reliably from cwd or beside analyze.py."""
    bases = [
        Path.cwd() / "prompts",
        Path.cwd(),
        Path(__file__).resolve().parent.parent / "prompts",
        Path(__file__).resolve().parent.parent,
    ]
    checked = []
    for base in bases:
        for filename in filenames:
            path = base / filename
            checked.append(str(path))
            if path.exists():
                text = path.read_text(encoding="utf-8").strip()
                if text:
                    return text
    raise FileNotFoundError(f"Không tìm thấy prompt: {', '.join(filenames)}; checked={checked}")




# ─── Spot system prompt: one file, frames filled in per mode ─────────────────
# `prompts/analyze_system_prompt_spot.txt` is a TEMPLATE: it names the frames of the CURRENT role
# set through the placeholders below, and `load_system_prompt` fills them in from `roles`
# (trigger, structure, context) — the same tuple `_mode_frame_roles` returns:
#   default  (1H, 4H, 1D)  → context 1D, structure 4H, trigger 1H
#   short    (15m, 1H, 4H) → context 4H, structure 1H, trigger 15m
#   long     (1D, 1W, 1M)  → context 1M, structure 1W, trigger 1D
# ONLY the frame names change between modes: every other sentence of the prompt is byte-identical,
# so the prompt's logic is the same for all three sets.
SPOT_PROMPT_PLACEHOLDERS = ("context_frame", "structure_frame", "trigger_frame")


def spot_prompt_frame_values(
    roles: tuple[str, str, str] | None = None,
) -> dict[str, str]:
    """The frame names the Spot prompt is rendered with for `roles` (None → the default set).

    `roles` is `(trigger, structure, context)`. Exposed (not private) so a caller can assert or
    log exactly which frames a system prompt was built for without re-deriving the role mapping —
    it is the same source `load_system_prompt` renders from.
    """
    trigger, structure, context = roles or _mode_frame_roles("spot")
    return {"context_frame": context, "structure_frame": structure, "trigger_frame": trigger}


def _render_spot_prompt(text: str, roles: tuple[str, str, str] | None = None) -> str:
    """Fill `{context_frame}` / `{structure_frame}` / `{trigger_frame}` in the Spot prompt.

    Plain token replacement (not `str.format`) on purpose: the prompt's JSON schema block contains
    literal `{}` braces that must survive untouched.
    """
    for name, value in spot_prompt_frame_values(roles).items():
        text = text.replace("{" + name + "}", value)
    return text


def load_system_prompt(mode: str = "spot", roles: tuple[str, str, str] | None = None) -> str:
    if mode == "futures":
        text = _load_prompt_file("analyze_system_prompt_futures.txt")
        return (
            text
        )
    # Spot: one templated file, rendered with the frames of the CURRENT role set.
    return _render_spot_prompt(_load_prompt_file("analyze_system_prompt_spot.txt"), roles)




# ─── Objective market packet ──────────────────────────────────────────────

def _mode_frame_roles(mode: str) -> tuple[str, str, str]:
    """Return frame labels in analysis order: trigger, structure, higher-timeframe context."""
    if mode == "futures":
        return "15m", "1H", "4H"
    return "1H", "4H", "1D"




def _v50_timestamp_value(row) -> pd.Timestamp | None:
    """Get the UTC timestamp for the correct candle for internal use; not the display string, which shouldn't be used for calculations."""
    for key in ("open_time", "timestamp", "time", "datetime"):
        try:
            value = row.get(key)
        except Exception:
            value = None
        if value is not None and str(value) not in {"", "nan", "NaT"}:
            try:
                if isinstance(value, (int, float, np.integer, np.floating)):
                    unit = "ms" if float(value) > 10_000_000_000 else "s"
                    return pd.to_datetime(value, unit=unit, utc=True)
                return pd.to_datetime(value, utc=True)
            except Exception:
                pass
    try:
        return pd.to_datetime(row.name, utc=True)
    except Exception:
        return None




def _v50_time_value(row) -> str:
    """Display the full market-packet timestamp in Vietnam time (UTC+7)."""
    ts = _v50_timestamp_value(row)
    if ts is None or pd.isna(ts):
        return str(getattr(row, "name", "N/A"))
    return ts.tz_convert("Asia/Ho_Chi_Minh").strftime("%Y-%m-%d %H:%M VN")




def _v50_closed_df(df: pd.DataFrame | None) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    # The last Binance row is usually the still-running candle. With only 1 row total, that row
    # IS the still-running candle (e.g. a coin too new to have even one closed candle yet at this
    # interval) — there are zero closed candles, not one, so this must not fall through to
    # returning that single unclosed row as if it were confirmed data.
    if len(df) < 2:
        return df.iloc[0:0].copy()
    return df.iloc[:-1].copy()




def _v50_raw_limit(mode: str, label: str) -> int:
    # This is the DISPLAY window only — how many closed candles get printed row-by-row. It is
    # deliberately much smaller than the FETCH window (see FUTURES_TIMEFRAMES/SPOT_TIMEFRAMES)
    # that add_indicators uses for EMA/RSI/MACD/ADX warm-up: showing hundreds of raw rows doesn't
    # help the model (long, repetitive numeric tables are unreliable to read in full — the earlier
    # single-snapshot + trailing indicator series already carry the "how has this been trending"
    # signal), it just adds noise and cost. Fetching stays wide for indicator accuracy either way.
    # FUTURES: 30/36/32 rows. SPOT display counts follow roles: 48 trigger, 30 structure, 18 context.
    # If a coin doesn't have this many closed candles yet, the
    # caller (_v50_raw_candles' .tail()) just returns however many actually exist — this is an
    # upper bound, never a forced/padded count.
    limits = {
        "futures": {"4H": 30, "1H": 36, "15m": 32},
        "spot": SPOT_DISPLAY,
    }
    return limits.get(mode, {}).get(label, 16)




def _v50_raw_candles(label: str, df: pd.DataFrame | None, mode: str, count: int | None = None) -> str:
    closed = _v50_closed_df(df)
    if closed is None or closed.empty:
        return ""
    rows = closed.tail(count if count is not None else _v50_raw_limit(mode, label))
    # vol_ratio replaces raw volume (raw volume is meaningless without context).
    # takerBuy% shows buy-side pressure per candle, enabling accumulation/distribution reading.
    # CVD is cumulative delta starting from 0 at the first row shown here — only its shape/trend
    # across this window matters (compare against price shape), not the absolute number.
    full_cols_n = min(len(rows), SPOT_FULL_COLS_N) if mode == "spot" else len(rows)
    full_start = max(0, len(rows) - full_cols_n)
    out = [
        f"{label} — {len(rows)} nến đã đóng gần nhất, giờ VN, thứ tự cũ→mới. "
        f"Cột: n | time | O | H | L | C | vol_ratio(x) | takerBuy(%) | CVD_window; "
        f"{full_start} dòng cũ chỉ có time/OHLC; {full_cols_n} dòng mới nhất có đủ cột. "
        "CVD_window là tổng taker-buy trừ taker-sell tính từ 0 ở dòng đầu tiên đủ cột."
    ]
    cvd = 0.0
    for row_idx, (_, row) in enumerate(rows.iterrows()):
        tag = "t0" if row_idx == len(rows) - 1 else f"t-{len(rows) - 1 - row_idx}"
        if row_idx < full_start:
            out.append(
                f"{tag} | {_v50_time_value(row)} | {fmt(_safe_float(row.get('open')))} | "
                f"{fmt(_safe_float(row.get('high')))} | {fmt(_safe_float(row.get('low')))} | "
                f"{fmt(_safe_float(row.get('close')))}"
            )
            continue
        taker = _taker_buy_ratio(row)
        cvd += _candle_delta(row)
        out.append(
            f"{tag} | {_v50_time_value(row)} | "
            f"{fmt(_safe_float(row.get('open')))} | {fmt(_safe_float(row.get('high')))} | "
            f"{fmt(_safe_float(row.get('low')))} | {fmt(_safe_float(row.get('close')))} | "
            f"{fmt(_safe_float(row.get('vol_ratio')), 2)}x | "
            f"{fmt(taker, 1) if taker is not None else 'N/A'}% | "
            f"{fmt(cvd, 0)}"
        )
    return "\n".join(out)






def _v50_live_line(label: str, df: pd.DataFrame | None) -> str:
    # Requires at least one closed candle to exist too (len >= 2), not just the live one — a coin
    # too new to have any closed candle at this interval gets this whole frame omitted, same as
    # everywhere else, instead of showing a live candle with no closed history behind it.
    if df is None or df.empty or len(df) < 2:
        return ""
    row = df.iloc[-1]
    raw_progress = _live_candle_progress(row)
    progress = raw_progress * 100.0 if raw_progress is not None else None
    return (
        f"{label} live ({fmt(progress, 1) if progress is not None else 'N/A'}%): "
        f"time={_v50_time_value(row)}, O={fmt(_safe_float(row.get('open')))}, "
        f"H={fmt(_safe_float(row.get('high')))}, L={fmt(_safe_float(row.get('low')))}, "
        f"C={fmt(_safe_float(row.get('close')))}, V={fmt(_safe_float(row.get('volume')))}. "
        "Đây là nến đang chạy, không phải xác nhận đóng nến."
    )




def _v50_indicator_series(label: str, df: pd.DataFrame | None, count: int = 8) -> str:
    """Trailing EMA20/EMA50/EMA200, RSI14 and cumulative net-taker CVD over the last `count`
    closed candles (`t-{span-1}→t0`, oldest→newest, including `t0`).

    Gives both Futures and Spot the actual slope/trajectory of momentum and active orderflow
    (e.g. RSI recovering 28 → 51 vs rolling over 71 → 51; CVD rising vs diverging) instead of a
    single static `t0` number.
    """
    closed = _v50_closed_df(df)
    if closed is None or len(closed) < 2:
        return ""
    tail = closed.tail(min(max(2, count), len(closed)))
    span = len(tail)
    fields = [
        ("EMA20", "ema_20", 4),
        ("EMA50", "ema_50", 4),
        ("EMA200", "ema_200", 4),
        ("RSI14", "rsi_14", 1),
    ]
    out = []
    for display_name, col, decimals in fields:
        vals = [_safe_float(row.get(col)) for _, row in tail.iterrows()]
        if any(v is None for v in vals):
            continue
        out.append(
            f"{label} {display_name} {span} nến đóng (t-{span - 1}→t0, cũ→mới): "
            + ", ".join(fmt(v, decimals) for v in vals)
        )
    # Cumulative net taker delta over the same `span` closed candles (starts at 0 on t-(span-1)).
    has_taker = all(
        _safe_float(row.get("volume")) is not None and _safe_float(row.get("taker_buy_volume")) is not None
        for _, row in tail.iterrows()
    )
    if has_taker:
        cvd = 0.0
        cvd_vals = []
        for idx, (_, row) in enumerate(tail.iterrows()):
            if idx > 0:
                cvd += _candle_delta(row)
            cvd_vals.append(fmt(cvd, 0))
        out.append(
            f"{label} CVD_{span} (t-{span - 1}→t0, mua chủ động trừ bán chủ động lũy kế từ 0): "
            + ", ".join(cvd_vals)
        )
    return "\n".join(out)




# ─── Futures packet (mode "futures": 4H / 1H / 15m) ────────────────────────────

FUTURES_FRAME_ORDER = ("4H", "1H", "15m")


FUTURES_FRAME_EMA = {"4H": "ema_50", "1H": "ema_20", "15m": "ema_20"}




def build_user_prompt(
    symbol: str,
    mode: str,
    timeframe_data: dict[str, pd.DataFrame | None],
    current_price_str: str,
    feature_block: str | None = None,
    decision_snapshot: str | None = None,
    market_context_block: str | None = None,
    roles: tuple[str, str, str] | None = None,
) -> str:
    """Data-first planner prompt; analytical rules live only in system prompt."""
    mode_label = "FUTURES" if mode == "futures" else "SPOT"
    raw_labels = roles or _mode_frame_roles(mode)
    if mode == "spot":
        # LARGE → SMALL by timeframe duration — the direction the packet and FUTURES read in.
        from trading.packet import frames_large_to_small
        raw_labels = tuple(frames_large_to_small(raw_labels))
    # Candle count printed per ROLE (trigger48 / structure30 / context18) — same allocation as
    # Futures; applied when roles are passed (long-term set 1D/1W/1M), otherwise keep the old SPOT_DISPLAY.
    count_by_label = None
    if roles:
        trigger, structure, context = roles
        count_by_label = {trigger: 48, structure: 30, context: 18}
    raw_sections = [
        section for label in raw_labels
        if (section := _v50_raw_candles(
            label, timeframe_data.get(label), mode,
            count=count_by_label.get(label) if count_by_label else None,
        ))
    ]
    spot = mode == "spot"
    if spot:
        # Single unified packet (no duplicate RAW OHLCV dump — `feature_block` already renders all
        # frames via `_futures_candle_block`, after the top-level macro summary blocks).
        packet_body = feature_block or "OBJECTIVE_MARKET_PACKET: N/A"
        if market_context_block:
            packet_body = packet_body + "\n\n" + market_context_block
        spot_lines = [
            f"PHÂN TÍCH {symbol} — SPOT",
            f"Thời điểm tạo packet: {utc_now().astimezone(VN_TZ).strftime('%Y-%m-%d %H:%M:%S VN')}",
            current_price_str,
            "Packet bên dưới đã chứa toàn bộ dữ liệu Spot của symbol này (bản đồ tổng quan, mức tham chiếu, cấu trúc swing, chỉ báo và bảng nến).",
            "",
            packet_body,
        ]
        if decision_snapshot:
            spot_lines.append(decision_snapshot)
        spot_lines.append("")
        spot_lines.append("Thực hiện thứ tự phân tích trong system prompt. Trả về đúng một JSON hợp lệ theo schema Spot ở system prompt, không thêm chữ hoặc markdown.")
        return "\n".join(spot_lines)
    decision_example = "BUY / NO TRADE" if spot else "LONG / SHORT / NO TRADE"
    side_example = "BUY" if spot else "LONG/SHORT"
    return "\n".join([
        f"PHÂN TÍCH {symbol} — {mode_label}",
        f"Thời điểm tạo packet: {utc_now().astimezone(VN_TZ).strftime('%Y-%m-%d %H:%M:%S VN')}",
        current_price_str,
        "Không có kế hoạch đang mở, Fear & Greed, Fibonacci hoặc hướng ưu tiên. RAW OHLCV bên dưới dùng vol_ratio và takerBuy% thay volume thô.",
        "",
        "RAW OHLCV:",
        "\n\n".join(raw_sections),
        "",
        feature_block or "OBJECTIVE_MARKET_PACKET: N/A",
        "",
        market_context_block or "",
        "",
        decision_snapshot or "LIVE SNAPSHOT: N/A",
        "",
        "Tuân thủ toàn bộ quy trình phân tích và tự phản biện trong system prompt, nhưng phần bạn xuất ra chỉ được bắt đầu thẳng từ dòng 🎯 bên dưới — không in bất kỳ nhãn hay khối nào kiểu 'DECISION ENGINE', ghi chú xác nhận, hay bước suy luận trung gian nào trước dòng đó.",
        "",
        "OUTPUT PUBLIC:",
        f"🎯 {symbol} — {mode_label}",
        f"🏆 QUYẾT ĐỊNH: [CHỌN MỘT: {decision_example}]",
        f"Giá hiện tại: ... {BINANCE_QUOTE_ASSET}",
        "Nếu NO TRADE:",
        "Lý do: (1–2 câu ngắn gọn nêu đúng lý do bạn không vào lệnh)",
        f"Nếu {side_example}:",
        "Entry: low–high",
        "SL: ...",
        "TP1: ...",
        "TP2: ... hoặc N/A",
        "Kích hoạt: ...",
        "Bằng chứng Entry: ...",
        "Bằng chứng SL: ...",
        "Bằng chứng TP1: ...",
        "Bằng chứng TP2: ... hoặc N/A",
        "⚠️ Rủi ro:",
        "- ...",
    ])




def build_futures_user_prompt(
    symbol: str,
    current_price_str: str,
    feature_block: str | None = None,
) -> str:
    return "\n".join([
        f"PHÂN TÍCH {symbol} — FUTURES",
        f"Thời điểm tạo packet: {utc_now().astimezone(VN_TZ).strftime('%Y-%m-%d %H:%M:%S VN')}",
        current_price_str,
        "Packet bên dưới đã chứa toàn bộ dữ liệu cần thiết (nến 4H/1H/15m, chỉ báo, mức tham chiếu, phái sinh).",
        "",
        feature_block or "OBJECTIVE_MARKET_PACKET: N/A",
        "",
        "Trả về đúng MỘT đối tượng JSON theo system prompt, không thêm chữ ngoài JSON.",
    ])




def render_plan_text(plan: dict, symbol: str, mode_label: str, current_price: float | None) -> str:
    from core.tp_labels import chosen_tp_from_plan, plan_tp1_share

    plan = plan or {}
    quyet_dinh = str(plan.get("quyet_dinh") or "NO_TRADE").upper()
    lines = [
        f"{COIN} {symbol} — {mode_label}",
        f"{direction_icon(quyet_dinh)} QUYẾT ĐỊNH: {quyet_dinh if quyet_dinh != 'NO_TRADE' else 'NO TRADE'}",
        f"Giá hiện tại: {fmt(current_price)} {BINANCE_QUOTE_ASSET}" if current_price is not None else "Giá hiện tại: N/A",
    ]
    if quyet_dinh == "NO_TRADE":
        lines.append(f"Lý do: {plan.get('ly_do') or 'Không có setup đủ tốt.'}")
        return "\n".join(lines)
    # The position exits 100% at ONE level: show that single TP, never TP1 + "TP2 N/A".
    share = plan_tp1_share(plan)
    tp_key = "tp2" if (plan.get("tp2") is not None and share <= 0) else "tp1"
    lines += [
        f"{ENTRY} Entry: {fmt(plan.get('entry_thap'))}–{fmt(plan.get('entry_cao'))}",
        f"{SL} SL: {fmt(plan.get('sl'))}",
        f"{TP1} TP: {fmt(chosen_tp_from_plan(plan))}",
        f"Kích hoạt: {plan.get('kich_hoat') or '-'}",
    ]
    bang = plan.get("bang_chung") or {}
    for key, label in (("entry", "Bằng chứng Entry"), ("sl", "Bằng chứng SL"), (tp_key, "Bằng chứng TP")):
        val = bang.get(key) if isinstance(bang, dict) else None
        lines.append(f"{label}: {val or '-'}")
    risks = plan.get("rui_ro") or []
    lines.append("⚠️ Rủi ro:")
    if isinstance(risks, list) and risks:
        for r in risks:
            lines.append(f"- {r}")
    else:
        lines.append(f"- {risks}" if risks else "- Xem bằng chứng và SL/TP ở trên.")
    return "\n".join(lines)




def render_chat_plan_text(plan: dict, symbol: str, current_price: float | None) -> str:
    """Result message for the Predictions tab: still one message, but with sections split + compact line breaks.

    Same data as the public version (no Evidence section) but with blank space
    between sections for readability instead of one unbroken block.
    """
    from core.tp_labels import chosen_tp_from_plan

    plan = plan or {}
    decision = str(plan.get("quyet_dinh") or "NO_TRADE").upper()
    coin = str(symbol or "").upper()
    lines = [
        f"🎯 {coin} — SPOT",
        f"🏆 QUYẾT ĐỊNH: {'NO TRADE' if decision != 'BUY' else 'BUY'}",
        (f"Giá hiện tại: {fmt(current_price)} {BINANCE_QUOTE_ASSET}"
         if current_price is not None else "Giá hiện tại: N/A"),
    ]
    if decision != "BUY":
        # Do NOT hard-wrap by character: wrap48 then letting CSS/Telegram wrap again
        # to the frame width = "double wrapping" → orphan lines (words torn apart, e.g. "supp"/"ort").
        # Keep only the section line breaks; each platform wraps at spaces itself.
        lines += ["", "📝 Lý do:",
                  str(plan.get("ly_do") or "Không có setup đủ điều kiện.").strip()]
        return "\n".join(lines)
    lines += [
        "",
        f"📍 Entry: {fmt(plan.get('entry_thap'))} – {fmt(plan.get('entry_cao'))}",
        f"🛑 SL: {fmt(plan.get('sl'))}",
        f"🎯 TP: {fmt(chosen_tp_from_plan(plan))}",
        "",
        "⚡ Kích hoạt:",
        str(plan.get("kich_hoat") or "-").strip(),
    ]
    risks = plan.get("rui_ro") or []
    if isinstance(risks, list) and risks:
        lines += ["", "⚠️ Rủi ro:"]
        for risk in risks:
            lines.append(f"• {str(risk).strip()}")
    return "\n".join(lines)




def long_insufficient_data_note(timeframe_data: dict, horizon: str) -> str | None:
    """Option C — long-term prediction on a coin without enough history.

    When the long-term set (1D/1W/1M) has <2 frames with real data left (e.g. a newly
    listed coin: 1W/1M empty after the not-enough-candles notice), replace the model's long
    rambling ly_do with a single short notice line.
    """
    if horizon != "long":
        return None
    frames = ("1D", "1W", "1M")
    ok = [lab for lab in frames
          if (timeframe_data.get(lab) is not None and not timeframe_data[lab].empty)]
    missing_long = [lab for lab in ("1W", "1M") if lab not in ok]
    if len(ok) >= 2 or not missing_long:
        return None
    tag = "/".join(lab[-1] for lab in missing_long)
    return f"Thiếu dữ liệu khung dài hạn ({tag}), chỉ còn {ok[0] if ok else '1D'}."




def _strip_public_evidence_for_user(output: str) -> str:
    """Hide the Evidence blocks from every public message (both Manual and Auto Scan).

    The planner still returns the full content; the DB still receives/saves the full,
    unedited full_response. Only the final text sent to Telegram is trimmed, from right after
    Activation straight to Risk.
    """
    lines = (output or "").splitlines()
    kept: list[str] = []
    buffered: list[str] = []  # Lines held during evidence-skip window
    skipping = False
    for line in lines:
        normalized = line.strip().lower()
        if not skipping and normalized.startswith("bằng chứng entry"):
            skipping = True
            buffered = []
            continue
        if skipping:
            if normalized.startswith("⚠️ rủi ro") or normalized.startswith("rủi ro"):
                # Found the Risk section — discard buffered evidence lines (correct behavior)
                skipping = False
                buffered = []
                kept.append(line)
            else:
                # Hold in buffer; will be restored if Risk section is never found
                buffered.append(line)
            continue
        kept.append(line)
    # Safety: if output ended while still in evidence-skip window (no Risk section found),
    # restore buffered lines so the user sees the full content rather than nothing.
    if skipping:
        kept.extend(buffered)
    # Avoid leaving too many blank lines after removing a long block.
    compact: list[str] = []
    for line in kept:
        if line.strip() or not compact or compact[-1].strip():
            compact.append(line)
    return "\n".join(compact).strip()
