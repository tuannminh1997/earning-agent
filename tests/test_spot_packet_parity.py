"""The SPOT packet at full parity with the FUTURES packet.

Contract (see `specifications/AD/trading_packet.md`, `specifications/AD/analyze_analysis.md`,
`specifications/UD/spot_flow.md`):

  * (a) ORDER — SPOT lists its frames LARGE → SMALL by timeframe duration, the direction
    `FUTURES_FRAME_ORDER` reads in (4H → 1H → 15m): short `4H → 1H → 15m`, default `1D → 4H → 1H`,
    predict-long `1M → 1W → 1D`.
  * (b) PER-CANDLE ROWS — every SPOT frame prints the same `o/h/l/c/vr/tb/rng/cl` column blocks the
    FUTURES packet prints, from the same renderer and the same candle counts.
  * (c) FACTS — the same keys: per-candle `o_/h_/l_/c_/vr_/tb_/rng_/cl_`, `price_chg_*`,
    `regime_*` (incl. `range_atr`) plus `taker_*` (Spot klines carry taker buy volume). The
    genuinely Futures-only families — `funding_*`, `oi_chg_*`, `long_short_*` — are absent.
  * (d) REGIME_CONTEXT — field-for-field the block Futures prints, over Spot candles.
  * (e) hh_/ll_ windows = `FUTURES_HH_LL_SPEC`; no `SYNCHRONIZED_DECISION_SNAPSHOT`; the header
    mirrors the Futures header; `build_spot_packet` returns `(text, facts)`.

Futures output must not change: the golden sha256 test lives in `tests/test_reference_levels_spot.py`.
"""

import asyncio
import inspect
import json
import re

import pandas as pd
import pytest

from core import analyze
from core import analyze_analysis as aa
from core.analyze_config import SPOT_LONG_ROLES
from trading import plan_validator

REF = {"prev_day_high": 61000.0, "prev_day_low": 59000.0, "prev_day_close": 60000.0,
       "today_open": 60000.0, "today_high": 60500.0, "today_low": 59500.0,
       "prev_week_high": 62000.0, "prev_week_low": 58000.0}

SHORT_ROLES = ("15m", "1H", "4H")          # trigger, structure, context
DEFAULT_ROLES = ("1H", "4H", "1D")
DEFAULT_ORDER = ("1D", "4H", "1H")         # printed order: LARGE → SMALL
SHORT_ORDER = ("4H", "1H", "15m")
LONG_ORDER = ("1M", "1W", "1D")

CANDLE_KEY_RE = re.compile(r"^(?:o|h|l|c|vr|tb|rng|cl)_[0-9a-z]+_t\d+$")


def _sample_df(n=300, start="2020-01-01"):
    """Candles anchored in 2020 (the live-candle progress clamps to 100%, so the packet is
    reproducible without freezing the clock) with the full Futures indicator set."""
    idx = pd.date_range(start, periods=n, freq="h", tz="UTC")
    rows = []
    for i, ts in enumerate(idx):
        o = 60000.0 + i * 2.0
        rows.append({
            "timestamp": ts, "open": o, "high": o + 60.0, "low": o - 60.0, "close": o + 10.0,
            "volume": 100.0 + (i % 5), "close_time": ts + pd.Timedelta(hours=1),
            "quote_volume": 1000.0, "count": 10,
            "taker_buy_volume": 55.0, "taker_buy_quote_volume": 550.0, "ignore": 0,
        })
    return pd.DataFrame(rows)


_DF_CACHE: dict = {}


def _dfs(labels):
    key = tuple(labels)
    if key not in _DF_CACHE:
        _DF_CACHE[key] = {label: analyze.add_indicators_futures(_sample_df()) for label in key}
    return _DF_CACHE[key]


def _section(text: str, header_prefix: str) -> list[str]:
    """Lines of the block that starts at `header_prefix` (until the next `== ` header)."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(header_prefix))
    out = [lines[start]]
    for line in lines[start + 1:]:
        if line.startswith("== "):
            break
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return out


CANDLE_ROW_RE = re.compile(r"^t(?:0|-\d+) \| ")


def _frame_candle_block(text: str, label: str) -> str:
    """The printed candle block of one frame (its `== label: đoạn …` header(s) + candle rows)."""
    out = []
    for line in text.splitlines():
        if line.startswith(f"== {label}: đoạn") or (CANDLE_ROW_RE.match(line) and out):
            out.append(line)
        elif out:
            break
    return "\n".join(out)


def _frame_order(text: str) -> list[str]:
    """Frame order as printed, first appearance of each `== label: đoạn …` header."""
    order: list[str] = []
    for line in text.splitlines():
        match = re.match(r"^== (\S+): đoạn", line)
        if match and match.group(1) not in order:
            order.append(match.group(1))
    return order


# ─── (a) frame order: LARGE → SMALL, exactly like Futures ─────────────────────


def test_frames_large_to_small_orders_by_duration():
    assert analyze.frames_large_to_small(("1H", "4H", "1D")) == ["1D", "4H", "1H"]
    assert analyze.frames_large_to_small(("15m", "4H", "1H")) == ["4H", "1H", "15m"]
    assert analyze.frames_large_to_small(("1D", "1M", "1W")) == ["1M", "1W", "1D"]
    # The Futures frame set reproduces FUTURES_FRAME_ORDER: the one direction both markets read in.
    assert analyze.frames_large_to_small(("15m", "1H", "4H")) == list(analyze.FUTURES_FRAME_ORDER)
    # A label outside the ladder keeps its relative order, at the end (stable sort).
    assert analyze.frames_large_to_small(("3h", "1D", "1H")) == ["1D", "1H", "3h"]
    # The ascending helper the first draft used is gone.
    assert not hasattr(analyze, "frames_small_to_large")


@pytest.mark.parametrize("roles,expected", [
    (None, DEFAULT_ORDER),
    (SHORT_ROLES, SHORT_ORDER),
    (SPOT_LONG_ROLES, LONG_ORDER),
])
def test_spot_packet_lists_frames_large_to_small(roles, expected):
    text, _facts = analyze.build_spot_packet(
        _dfs(expected), REF, 60000.0, symbol="BTCUSDT", roles=roles)

    # The indicator section per frame: "1D chỉ báo trên nến đóng t0: …".
    indicator_order = tuple(
        line.split(" chỉ báo", 1)[0]
        for line in text.splitlines() if "chỉ báo trên nến đóng t0" in line
    )
    assert indicator_order == expected
    # The per-candle blocks come in the same order.
    assert tuple(_frame_order(text)) == expected
    # The REGIME_CONTEXT rows name the same frames, in the same descending order.
    regime_order = tuple(
        line.split(":", 1)[0]
        for line in text.splitlines()
        if "range_width=" in line and line.split(":", 1)[0] in expected
    )
    assert regime_order == expected


def test_spot_user_prompt_raw_sections_are_large_to_small():
    text, _facts = analyze.build_spot_packet(
        _dfs(DEFAULT_ROLES), REF, 60000.0, symbol="BTCUSDT")
    prompt = analyze.build_user_prompt(
        symbol="BTCUSDT", mode="spot", timeframe_data=_dfs(DEFAULT_ROLES),
        current_price_str="Giá hiện tại: 60,000.00 USDT", feature_block=text,
    )
    # Duplicate legacy `RAW OHLCV:` dump is gone; macro map precedes LARGE → SMALL frames.
    assert "RAW OHLCV:" not in prompt
    assert prompt.index("== REGIME_CONTEXT") < prompt.index("== MỨC THAM CHIẾU ==") < prompt.index("== 1D:")
    assert prompt.index("== 1D:") < prompt.index("== 4H:") < prompt.index("== 1H:")


# ─── (b) per-candle rows: the Futures renderer, over Spot candles ─────────────


def test_spot_prints_the_same_candle_blocks_as_futures():
    """For the frames both markets use, the printed blocks are byte-identical."""
    futures_text, _futures_facts = analyze.build_futures_packet(
        _dfs(SHORT_ROLES), REF, {}, 60000.0, symbol="BTCUSDT")
    spot_text, _spot_facts = analyze.build_spot_packet(
        _dfs(SHORT_ROLES), REF, 60000.0, symbol="BTCUSDT", roles=SHORT_ROLES)

    for label in SHORT_ROLES:
        assert _frame_candle_block(spot_text, label) == _frame_candle_block(futures_text, label), label
    # Same column set, same two-segment split, same row counts (FUTURES_DISPLAY / FUTURES_FULL_COLS_N).
    header = next(line for line in spot_text.splitlines() if line.startswith("== 1H: đoạn gần nhất"))
    assert header.endswith("cột: n | thời gian | O H L C | ema | vr | tb% | rng | cl%")
    old_segment = next(line for line in spot_text.splitlines() if line.startswith("== 1H: đoạn cũ"))
    assert "6 nến" in old_segment        # 30 printed 1H candles − 24 full-column rows
    assert "24 nến" in header
    # 4H prints its 18 rows with full columns (18 < FUTURES_FULL_COLS_N), and 15m prints 48 rows
    # (24 full-column recent rows + 24 compact older rows = 12h swing horizon).
    assert "== 4H: đoạn gần nhất, 18 nến (đủ cột) ==" in spot_text
    assert "== 15m: đoạn gần nhất, 24 nến (đủ cột) ==" in spot_text
    assert "== 15m: đoạn cũ, 24 nến ==" in spot_text


def test_spot_candle_blocks_are_rendered_by_the_shared_futures_renderer():
    spot_src = inspect.getsource(analyze.build_feature_engineering_block)
    assert "_futures_candle_block(" in spot_src, "SPOT must reuse the Futures renderer"
    # No second per-candle formatter was written for Spot.
    assert not hasattr(analyze, "_spot_candle_block")
    assert not hasattr(analyze, "_spot_candle_rows")


# ─── (c) facts: the mirrored families ────────────────────────────────────────


def test_spot_facts_mirror_the_futures_candle_keys():
    _futures_text, futures_facts = analyze.build_futures_packet(
        _dfs(SHORT_ROLES), REF, {}, 60000.0, symbol="BTCUSDT")
    _spot_text, spot_facts = analyze.build_spot_packet(
        _dfs(SHORT_ROLES), REF, 60000.0, symbol="BTCUSDT", roles=SHORT_ROLES)

    futures_candles = {k: v for k, v in futures_facts.items() if CANDLE_KEY_RE.match(k)}
    assert futures_candles, futures_facts
    # Every candle key Futures mirrors exists for Spot with the same value.
    for key, value in futures_candles.items():
        assert key in spot_facts, key
        assert spot_facts[key] == pytest.approx(value)


@pytest.mark.parametrize("roles,labels", [
    (None, DEFAULT_ROLES), (SHORT_ROLES, SHORT_ROLES),
])
def test_spot_facts_carry_price_change_taker_and_regime(roles, labels):
    _text, facts = analyze.build_spot_packet(
        _dfs(labels), REF, 60000.0, symbol="BTCUSDT", roles=roles)

    for key in ("price_chg_1h", "price_chg_4h", "price_chg_24h"):
        assert isinstance(facts.get(key), float), key
    for key in ("taker_buy_pct_1h", "taker_buy_pct_4h"):
        assert isinstance(facts.get(key), float), key
    # `regime_*` incl. `range_atr` (facts key `width_atr`), for every printed frame.
    regime_keys = {k for k in facts if k.startswith("regime_")}
    assert regime_keys
    for label in labels:
        assert f"regime_{label.lower()}_range" not in facts  # field names are the Futures ones
        for field in ("width_pct", "width_atr", "position_pct", "alternations",
                      "net_move_pct", "ema_gap_pct", "ema_slope_pct", "adx"):
            assert f"regime_{label.lower()}_{field}" in facts, (label, field)
    # No Futures-only family is invented for Spot.
    assert not [k for k in facts if k.startswith(("funding_", "oi_chg_", "long_short_"))]


def test_spot_packet_prints_no_futures_only_family():
    text, facts = analyze.build_spot_packet(
        _dfs(SHORT_ROLES), REF, 60000.0, symbol="BTCUSDT", roles=SHORT_ROLES)

    for forbidden in ("PHÁI SINH", "funding", "oi_chg_", "long_short_", "OPEN INTEREST"):
        assert forbidden not in text, forbidden
    for key in facts:
        assert not key.startswith(("funding_", "oi_chg_", "long_short_")), key


def test_spot_reports_price_change_and_taker_in_the_packet():
    text, _facts = analyze.build_spot_packet(
        _dfs(SHORT_ROLES), REF, 60000.0, symbol="BTCUSDT", roles=SHORT_ROLES)
    line = next(line for line in text.splitlines() if line.startswith("price_chg_1h="))
    assert "taker_buy_pct_1h=" in line and "taker_buy_pct_4h=" in line


# ─── (d) REGIME_CONTEXT identical to the Futures block ───────────────────────


def test_spot_regime_context_is_identical_to_futures():
    futures_text, futures_facts = analyze.build_futures_packet(
        _dfs(SHORT_ROLES), REF, {}, 60000.0, symbol="BTCUSDT")
    spot_text, spot_facts = analyze.build_spot_packet(
        _dfs(SHORT_ROLES), REF, 60000.0, symbol="BTCUSDT", roles=SHORT_ROLES)

    # Same header, same field labels, same format, same numbers — the frames are the same set.
    assert _section(spot_text, "== REGIME_CONTEXT") == _section(futures_text, "== REGIME_CONTEXT")
    futures_regime = {k: v for k, v in futures_facts.items() if k.startswith("regime_")}
    spot_regime = {k: v for k, v in spot_facts.items() if k.startswith("regime_")}
    assert spot_regime == futures_regime
    assert "regime_4h_width_atr" in spot_regime          # range_atr is mirrored
    assert "range_atr=" in spot_text and "range_atr=N/A" not in spot_text


def test_spot_regime_context_has_the_futures_fields_for_the_long_set():
    futures_text, _facts = analyze.build_futures_packet(
        _dfs(SHORT_ROLES), REF, {}, 60000.0, symbol="BTCUSDT")
    long_text, long_facts = analyze.build_spot_packet(
        _dfs(LONG_ORDER), REF, 60000.0, symbol="BTCUSDT", roles=SPOT_LONG_ROLES)

    def field_labels(text):
        return [re.sub(r"^\S+: ", "", line) for line in _section(text, "== REGIME_CONTEXT")
                if re.match(r"^\S+: range_width=", line)]

    def field_names(row):
        return [bit.split("=", 1)[0] for bit in row.split(" | ")]

    futures_fields = field_names(field_labels(futures_text)[0])
    long_fields = field_names(field_labels(long_text)[0])
    assert futures_fields == long_fields
    assert "range_atr" in long_fields
    assert set(f"regime_1m_{name}" for name in ("width_pct", "width_atr", "position_pct")) <= set(long_facts)


# ─── (e) hh_/ll_ windows = the Futures spec ──────────────────────────────────


def test_spot_hh_ll_keys_are_the_futures_spec_keys():
    text, facts = analyze.build_spot_packet(
        _dfs(SHORT_ROLES), {}, 60000.0, symbol="BTCUSDT", roles=SHORT_ROLES)

    expected = {key for key, _label, _n in analyze.FUTURES_HH_LL_SPEC}
    printed = set(re.findall(r"\b(?:hh|ll)_[0-9a-z]+_\d+", text))
    assert printed == expected, printed ^ expected
    # Every printed hh_/ll_ level is mirrored into facts, key for key (like Futures).
    assert expected <= set(facts)


def test_spot_hh_ll_uses_the_futures_windows_not_a_role_ladder():
    text, _facts = analyze.build_spot_packet(
        _dfs(DEFAULT_ROLES), {}, 60000.0, symbol="BTCUSDT")

    # 1H (24/48) and the 4H boundary (18) are in the spec → printed. The 3–6h rolling 15m
    # extremes are gone, and a frame with no spec entry (1D here) prints no line at all.
    assert "hh_1h_24=" in text and "ll_1h_48=" in text and "hh_4h_18=" in text
    assert "hh_1h_12=" not in text and "hh_15m_12=" not in text
    assert "ll_1d_" not in text
    # The old Spot-only spec helpers are gone.
    assert not hasattr(analyze, "_spot_hh_ll_spec")
    assert not hasattr(analyze, "SPOT_HH_LL_WINDOWS")


def test_spot_reference_block_renders_the_futures_spec():
    source = inspect.getsource(analyze.build_spot_reference_levels_block)
    assert "FUTURES_HH_LL_SPEC" in source
    assert "_spot_hh_ll_spec" not in source


# ─── (f) no SYNCHRONIZED_DECISION_SNAPSHOT for Spot ───────────────────────────


def _prepare_ctx_monkeypatch(monkeypatch, dfs, roles=None):
    async def fake_collect(symbol, mode, roles=None, frames=None):
        return dfs

    monkeypatch.setattr(aa, "collect_timeframe_data", fake_collect)
    monkeypatch.setattr(aa, "_fetch_daily_weekly_levels", lambda symbol: dict(REF))
    monkeypatch.setattr(aa, "get_current_price_str",
                        lambda symbol, market="futures": ("Giá hiện tại: 60,000.00 USDT", 60000.0))
    monkeypatch.setattr(aa, "fetch_orderbook_snapshot", lambda symbol, market="futures": None)
    monkeypatch.setattr(aa, "summarize_orderbook", lambda snapshot, price=None: "")


def test_spot_context_has_no_synchronized_decision_snapshot(monkeypatch):
    _prepare_ctx_monkeypatch(monkeypatch, _dfs(DEFAULT_ROLES))
    ctx = asyncio.run(aa.prepare_analysis_context("BTCUSDT", "spot"))

    assert "SYNCHRONIZED_DECISION_SNAPSHOT" not in ctx["user_prompt"]
    assert "LIVE SNAPSHOT" not in ctx["user_prompt"]
    # The builder itself is gone (nothing else used it).
    assert not hasattr(analyze, "build_synchronized_decision_snapshot")
    assert "build_synchronized_decision_snapshot" not in inspect.getsource(aa)


# ─── (g) header mirrors Futures ───────────────────────────────────────────────


def test_spot_packet_header_mirrors_the_futures_header():
    text, _facts = analyze.build_spot_packet(
        _dfs(DEFAULT_ROLES), REF, 60000.0, symbol="BTCUSDT")
    lines = text.splitlines()

    assert lines[0] == "OBJECTIVE_MARKET_PACKET"
    assert re.fullmatch(
        r"Symbol BTCUSDT \| SPOT \| tạo lúc \d{4}-\d{2}-\d{2} \d{2}:\d{2} \| giờ VN \(UTC\+7\)",
        lines[1],
    ), lines[1]
    # The exact sentence the Futures header prints, verbatim.
    assert lines[2] == (
        "Dữ liệu trong packet là số liệu thị trường; bạn tự phân tích và tự quyết định hướng cùng kế hoạch."
    )
    futures_source = inspect.getsource(analyze.build_futures_packet)
    assert "| FUTURES | tạo lúc {created} | giờ VN (UTC+7)" in futures_source
    assert lines[2] in futures_source
    # The [%, atr] distance note of the reference block, like Futures.
    assert any(line.startswith("Khoảng cách trong [ ]:") for line in lines)


# ─── (h) facts dict, like Futures ─────────────────────────────────────────────


def test_spot_builder_returns_text_and_facts():
    result = analyze.build_spot_packet(_dfs(DEFAULT_ROLES), REF, 60000.0, symbol="BTCUSDT")
    assert isinstance(result, tuple) and len(result) == 2
    text, facts = result
    assert isinstance(text, str) and isinstance(facts, dict)
    assert facts["atr14_1h"] > 0            # ATR of the 1H frame
    assert facts["atr14_4h"] > 0            # ATR of the structure frame
    for key in ("ema20_1h", "ema50_1h", "rsi14_1h", "ema50_4h", "ema200_4h", "adx14_4h"):
        assert key in facts, key
    for key in ("prev_day_high", "prev_day_low", "prev_day_close", "today_open",
                "today_high", "today_low", "prev_week_high", "prev_week_low"):
        assert facts[key] == REF[key]
    assert "hh_1h_24" in facts and "ll_1h_48" in facts
    # Per-candle keys exist for the printed rows (same naming as Futures).
    assert "c_1d_t0" in facts and "o_4h_t0" in facts and "c_1h_t0" in facts


def test_spot_facts_cover_the_futures_indicator_keys_for_shared_frames():
    futures_text, futures_facts = analyze.build_futures_packet(
        _dfs(SHORT_ROLES), REF, {}, 60000.0, symbol="BTCUSDT")
    _spot_text, spot_facts = analyze.build_spot_packet(
        _dfs(SHORT_ROLES), REF, 60000.0, symbol="BTCUSDT", roles=SHORT_ROLES)

    # The single-value indicator keys the Futures packet mirrors for 15m/1H/4H all exist for Spot.
    futures_singles = {k for k in futures_facts if re.fullmatch(
        r"(ema20|ema50|ema200|atr14|rsi14|adx14|vwap)_(15m|1h|4h)", k)}
    assert futures_singles, futures_facts
    assert futures_singles <= set(spot_facts), futures_singles - set(spot_facts)


def test_spot_context_exposes_price_like_futures(monkeypatch):
    """`prepare_analysis_context` adds price/current_price and hands the dict on (Spot == Futures)."""
    _prepare_ctx_monkeypatch(monkeypatch, _dfs(DEFAULT_ROLES))
    ctx = asyncio.run(aa.prepare_analysis_context("BTCUSDT", "spot"))

    assert ctx["facts"]["price"] == 60000.0
    assert ctx["facts"]["current_price"] == 60000.0
    assert ctx["facts"]["atr14_1h"] > 0
    assert "prev_day_high" in ctx["facts"]
    assert "c_1d_t0" in ctx["facts"]
    assert "regime_1d_width_atr" in ctx["facts"]

    # Futures keeps doing exactly the same thing (its own 4H/1H/15m frame set).
    monkeypatch.setattr(aa, "_fetch_futures_derivs", lambda symbol: {})
    _prepare_ctx_monkeypatch(monkeypatch, _dfs(SHORT_ROLES))
    futures_ctx = asyncio.run(aa.prepare_analysis_context("BTCUSDT", "futures"))
    assert futures_ctx["facts"]["price"] == 60000.0
    assert futures_ctx["facts"]["current_price"] == 60000.0


BUY_PLAN = {
    "quyet_dinh": "BUY",
    "entry_thap": 59900.0, "entry_cao": 60100.0,
    "sl": 59400.0, "tp1": 61200.0, "tp2": 61800.0,
    "kich_hoat": "nến 1H đóng giữ hỗ trợ",
    "bang_chung": {"entry": "x", "sl": "y", "tp1": "z", "tp2": "w"},
    "rui_ro": ["nhiễu"], "do_tin_cay": 70,
}


def test_spot_caller_passes_the_packet_facts_to_plan_validation(monkeypatch):
    """`analyze_symbol('spot')` validates the plan against the same facts dict Futures uses."""
    captured = {}

    def fake_validate(plan, facts):
        captured["facts"] = facts
        return ["SL sai phía"]  # reject → NO_TRADE, nothing is saved

    async def fake_review(*_args, **_kwargs):
        return {"passed": True, "enabled": True}

    canned = {
        "timeframe_data": {}, "system_prompt": "SP", "current_price": 60000.0,
        "user_prompt": "UP", "feature_snapshot": "FS", "market_snapshot": "MS",
        "funding_context": None,
        "facts": {"price": 60000.0, "current_price": 60000.0, "atr14_1h": 500.0,
                  "atr14_4h": 900.0, "ema20_1h": 59700.0, "prev_day_high": 61000.0},
    }

    async def fake_ctx(*_args, **_kwargs):
        return canned

    monkeypatch.setattr(aa, "prepare_analysis_context", fake_ctx)
    monkeypatch.setattr(aa, "resolve_binance_symbol", lambda symbol, market: "BTCUSDT")
    monkeypatch.setattr(aa, "init_prediction_db", lambda: None)
    monkeypatch.setattr(aa, "ensure_ai_config", lambda: None)
    monkeypatch.setattr(aa, "request_json_analysis", lambda s, u: json.dumps(BUY_PLAN))
    monkeypatch.setattr(aa, "PLAN_REVIEWER_ENABLED", False)
    monkeypatch.setattr(aa, "get_ai_model_name", lambda: "test-model")
    monkeypatch.setattr(aa, "_save_analysis_snapshot", lambda **kwargs: None)
    monkeypatch.setattr(aa, "save_prediction", lambda **kwargs: None)
    monkeypatch.setattr(plan_validator, "validate_plan", fake_validate)

    out = asyncio.run(aa.analyze_symbol("BTCUSDT", "spot", user_id=1, chat_id=1))

    assert captured["facts"]["price"] == 60000.0
    assert captured["facts"]["current_price"] == 60000.0
    assert captured["facts"]["atr14_1h"] == 500.0
    assert "NO_TRADE" in out["json"]
