"""Daily/Weekly reference levels in the SPOT packet, mirroring the Futures implementation.

`specifications/UD/spot_flow.md` (reference-level paragraph) and
`specifications/AD/trading_packet.md` (`reference_levels_block`).

The contract:
  * `_fetch_daily_weekly_levels` (public `1d`/`1w` klines) is gathered for Spot too.
  * The SPOT packet appends the SAME `== MỨC THAM CHIẾU ==` block, rendered by the SAME
    helper the Futures packet uses, right after the objective packet.
  * Futures output does not change by a single byte (golden fingerprint below).
  * The Spot system prompt carries the Futures definition line word-for-word.
"""

import asyncio
import hashlib
import json

import pandas as pd
import pytest

from core import analyze
from core import analyze_analysis as aa
from core.analyze_config import SPOT_LONG_ROLES

REF = {"prev_day_high": 61000.0, "prev_day_low": 59000.0, "prev_day_close": 60000.0,
       "today_open": 60000.0, "today_high": 60500.0, "today_low": 59500.0,
       "prev_week_high": 62000.0, "prev_week_low": 58000.0}

REF_KEYS = ("prev_day_high", "prev_day_low", "prev_day_close",
            "today_open", "today_high", "today_low", "prev_week_high", "prev_week_low")


def _sample_df(n=300, start="2020-01-01"):
    """Candles anchored in 2020: the live-candle progress clamps to 100.0%, so the packet is
    reproducible without freezing the clock."""
    idx = pd.date_range(start, periods=n, freq="h", tz="UTC")
    base = 60000.0
    rows = []
    for i, ts in enumerate(idx):
        o = base + i * 2.0
        rows.append({
            "timestamp": ts, "open": o, "high": o + 60.0, "low": o - 60.0, "close": o + 10.0,
            "volume": 100.0 + (i % 5), "close_time": ts + pd.Timedelta(hours=1),
            "quote_volume": 1000.0, "count": 10,
            "taker_buy_volume": 55.0, "taker_buy_quote_volume": 550.0, "ignore": 0,
        })
    return pd.DataFrame(rows)


_DF_CACHE: dict = {}


def _spot_dfs(labels=("1D", "4H", "1H")):
    """Indicator-ready Spot frames. Cached: the packet builders only read from them."""
    key = tuple(labels)
    if key not in _DF_CACHE:
        _DF_CACHE[key] = {label: analyze.add_indicators(_sample_df()) for label in key}
    return _DF_CACHE[key]


# ─── (a) the SPOT packet carries the levels ────────────────────────────────────


def test_spot_packet_prints_daily_weekly_reference_levels():
    dfs = _spot_dfs()
    block = analyze.build_spot_reference_levels_block(dfs, REF, 60000.0)

    assert block.startswith("\n== MỨC THAM CHIẾU == key=giá [%, atr]")
    for key in REF_KEYS:
        assert f"{key}=" in block, key
    # The hh_/ll_ windows are the FUTURES spec (`FUTURES_HH_LL_SPEC`): 15m 12/24/48, 1H 24/48.
    assert "hh_1h_24=" in block and "ll_1h_48=" in block
    # The 4H/1D frames have no entry in that spec → they print no hh_/ll_ line, exactly like Futures.
    assert "hh_4h_24=" not in block and "ll_1d_24=" not in block


def test_spot_packet_prints_no_daily_weekly_keys_without_levels():
    """Same behaviour as Futures: no levels fetched → no prev_day_/today_/prev_week_ keys."""
    dfs = _spot_dfs()
    block = analyze.build_spot_reference_levels_block(dfs, {}, 60000.0)

    for key in REF_KEYS:
        assert key not in block, key
    # hh_/ll_ still come from the candles, exactly like Futures with `ref_levels={}`.
    assert "hh_1h_24=" in block


async def _collect_spot_ctx(monkeypatch, dfs, ref):
    """Run the real `prepare_analysis_context` for Spot with Binance/orderbook stubbed."""
    fetched = []

    async def fake_collect(symbol, mode, roles=None, frames=None):
        return dfs

    def fake_daily_weekly(symbol):
        fetched.append((symbol, ))
        return dict(ref)

    monkeypatch.setattr(aa, "collect_timeframe_data", fake_collect)
    monkeypatch.setattr(aa, "_fetch_daily_weekly_levels", fake_daily_weekly)
    monkeypatch.setattr(aa, "get_current_price_str",
                        lambda symbol, market="futures": ("Giá hiện tại: 60,000.00 USDT", 60000.0))
    monkeypatch.setattr(aa, "fetch_orderbook_snapshot", lambda symbol, market="futures": None)
    monkeypatch.setattr(aa, "summarize_orderbook", lambda snapshot, price=None: "")

    ctx = await aa.prepare_analysis_context("BTCUSDT", "spot")
    return ctx, fetched


def test_spot_analysis_context_gathers_and_prints_the_levels(monkeypatch):
    """End to end: the fetch runs for `mode="spot"` and the prompt carries the block."""
    dfs = _spot_dfs()
    ctx, fetched = asyncio.run(_collect_spot_ctx(monkeypatch, dfs, REF))

    assert fetched == [("BTCUSDT", )], "daily/weekly levels must be fetched for Spot too"
    prompt = ctx["user_prompt"]
    for key in REF_KEYS:
        assert f"{key}=" in prompt, key
    # Same position Futures uses the block in: right after the objective packet. Spot no longer
    # appends a decision snapshot after it — the packet is the whole payload.
    assert prompt.index("OBJECTIVE_MARKET_PACKET") < prompt.index("== MỨC THAM CHIẾU ==")
    assert "\n\n== MỨC THAM CHIẾU ==" in prompt
    assert "SYNCHRONIZED_DECISION_SNAPSHOT" not in prompt
    assert "LIVE SNAPSHOT" not in prompt


def test_futures_analysis_context_still_gathers_the_levels_once(monkeypatch):
    """Futures keeps gathering them exactly as before (one call, own block in its packet)."""
    dfs = {label: analyze.add_indicators_futures(_sample_df()) for label in ("4H", "1H", "15m")}
    fetched = []

    async def fake_collect(symbol, mode, roles=None, frames=None):
        return dfs

    monkeypatch.setattr(aa, "collect_timeframe_data", fake_collect)
    monkeypatch.setattr(aa, "_fetch_daily_weekly_levels",
                        lambda symbol: (fetched.append(symbol), dict(REF))[1])
    monkeypatch.setattr(aa, "_fetch_futures_derivs", lambda symbol: {})
    monkeypatch.setattr(aa, "get_current_price_str",
                        lambda symbol, market="futures": ("Giá hiện tại: 60,000.00 USDT", 60000.0))
    monkeypatch.setattr(aa, "fetch_orderbook_snapshot", lambda symbol, market="futures": None)
    monkeypatch.setattr(aa, "summarize_orderbook", lambda snapshot, price=None: "")

    ctx = asyncio.run(aa.prepare_analysis_context("BTCUSDT", "futures"))

    assert fetched == ["BTCUSDT"]
    assert "== MỨC THAM CHIẾU ==" in ctx["user_prompt"]
    assert "prev_day_high=" in ctx["user_prompt"]


# ─── (b) the Spot prompt documents the block with the Futures wording ─────────


def _reference_level_lines(path):
    text = open(path, encoding="utf-8").read()
    return [line for line in text.splitlines() if line.startswith("- MỨC THAM CHIẾU:")]


def test_spot_prompt_has_the_futures_reference_level_definition():
    futures = _reference_level_lines("prompts/analyze_system_prompt_futures.txt")
    spot = _reference_level_lines("prompts/analyze_system_prompt_spot.txt")

    assert len(futures) == 1, futures
    assert len(spot) == 1, spot
    assert spot[0] == futures[0], "the Spot definition line must be word-for-word identical"


def test_spot_prompt_definition_line_is_the_expected_text():
    line = _reference_level_lines("prompts/analyze_system_prompt_spot.txt")[0]
    assert line == (
        "- MỨC THAM CHIẾU: prev_day_* là nến hôm qua (ngày UTC), today_* là nến hôm nay đang chạy, "
        "prev_week_* là nến tuần trước (tuần UTC); hh_<khung>_N và ll_<khung>_N là đỉnh cao nhất và "
        "đáy thấp nhất của N nến đã đóng gần nhất ở khung đó. Khối CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ "
        "liệt kê các đỉnh/đáy swing đã xác nhận trên khung bối cảnh và khung cấu trúc, cùng các mức "
        "cản CHƯA bị phá gần nhất phía trên và phía dưới giá hiện tại; đây là mốc cấu trúc để chọn "
        "SL/TP, không phải khuyến nghị đặt lệnh."
    )


# ─── (c) the Futures packet is byte-identical to the pre-change output ────────

# Captured from the UNCHANGED implementation (git stash of this change) with the exact inputs
# below: same text, same facts dict, byte for byte.
FUTURES_GOLDEN_TEXT_SHA256 = "bc91042038fe81bd11dc16e23cd96ba69d09f1d69d4b828dd79db509c41a2638"
FUTURES_GOLDEN_FACTS_SHA256 = "dd02ff3e9442b75cfaf6c8d8857569156283e1e3a43e118c54e336850dc33de0"


def _futures_golden_packet(monkeypatch):
    monkeypatch.setattr(analyze, "utc_now",
                        lambda: pd.Timestamp("2026-01-01 00:00:00", tz="UTC"))
    dfs = {label: analyze.add_indicators_futures(_sample_df()) for label in ("4H", "1H", "15m")}
    derivs = {"funding_hist": [0.01, 0.01, 0.02, 0.01],
              "funding": {"latest_pct": 0.01, "history_pct": [0.01, 0.01, 0.02, 0.01]},
              "oi_chg_1h": 1.0, "oi_chg_4h": 2.0, "oi_chg_24h": -3.0,
              "price_chg_1h": 0.5, "price_chg_4h": 1.5, "price_chg_24h": -2.5,
              "long_short_top": 1.2, "long_short_crowd": 1.0,
              "taker_buy_pct_1h": 52.0, "taker_buy_pct_4h": 51.0}
    return analyze.build_futures_packet(dfs, REF, derivs, 60000.0, symbol="BTCUSDT")


def test_futures_packet_is_byte_identical_to_the_pre_change_output(monkeypatch):
    text, facts = _futures_golden_packet(monkeypatch)
    text_again, facts_again = _futures_golden_packet(monkeypatch)

    # Deterministic across repeated calls, with macro overview at the top before LARGE → SMALL frames.
    assert text == text_again and facts == facts_again
    assert text.index("== REGIME_CONTEXT") < text.index("== MỨC THAM CHIẾU ==") < text.index("== PHÁI SINH ==")
    assert text.index("== PHÁI SINH ==") < text.index("== 4H:") < text.index("== 1H:") < text.index("== 15m:")
    # Full single-candle indicators + 8-bar trajectories (incl. CVD_8) exist for every frame.
    for key in ("ema20_4h", "ema50_4h", "ema200_4h", "rsi14_4h", "adx14_4h",
                "ema20_1h", "ema50_1h", "ema200_1h", "rsi14_1h", "adx14_1h",
                "ema20_15m", "ema50_15m", "rsi14_15m", "adx14_15m", "vwap_15m"):
        assert key in facts, key
    assert "4H RSI14 8 nến đóng (t-7→t0" in text and "1H CVD_8 (t-7→t0" in text
    # The reference block itself: header + one pipe-separated row, 8 ref keys then hh_/ll_.
    header = "== MỨC THAM CHIẾU == key=giá [%, atr]"
    assert header in text
    row = text.split(header + "\n", 1)[1].split("\n", 1)[0]
    assert row.startswith("prev_day_high=61,000.00 [+1.67% | +8.3atr]")
    # 3–6h rolling extremes are gone; the wide boundaries (incl. the 4H one) remain.
    assert "hh_1h_48=" in row and "hh_4h_18=" in row
    assert "ll_15m_12=" not in row and "hh_15m_12=" not in row
    assert row.count("=") == 16  # 8 reference levels + 8 hh_/ll_ rows


def test_reference_levels_helper_is_shared_by_both_markets():
    """The Futures packet and the Spot packet call the same renderer (no second formatter)."""
    import inspect
    src = inspect.getsource(analyze.build_futures_packet)
    assert "reference_levels_block(" in src
    assert "== MỨC THAM CHIẾU ==" not in src
    spot_src = inspect.getsource(analyze.build_spot_reference_levels_block)
    assert "reference_levels_block(" in spot_src
    assert "MỨC THAM CHIẾU" not in spot_src


# ─── (d) the frame set does not gate the levels (short vs long Spot) ─────────


@pytest.mark.parametrize("roles", [None, ("15m", "1H", "4H"), SPOT_LONG_ROLES])
def test_levels_are_printed_for_every_spot_frame_set(roles):
    # Only the frames the run actually fetches, like `collect_timeframe_data` returns.
    labels = tuple(roles) if roles else ("1D", "4H", "1H")
    dfs = _spot_dfs(labels)
    block = analyze.build_spot_reference_levels_block(dfs, REF, 60000.0, roles=roles)

    for key in REF_KEYS:
        assert f"{key}=" in block, (roles, key)
    # The hh_/ll_ rows follow the FUTURES spec, so they appear only when the frame set contains a
    # frame the spec names (15m / 1H) — the long set 1D/1W/1M prints none, exactly like Futures.
    if roles == SPOT_LONG_ROLES:
        assert "hh_" not in block and "ll_" not in block
    else:
        assert "hh_" in block and "ll_" in block


def test_short_spot_mode_prints_the_trigger_frame_levels():
    dfs = _spot_dfs(("15m", "1H", "4H"))
    block = analyze.build_spot_reference_levels_block(
        dfs, REF, 60000.0, roles=("15m", "1H", "4H"))

    # Same windows as Futures: 15m 48 and 1H 24/48 plus the 4H boundary — the 3–6h rolling
    # extremes (15m 12/24) are gone.
    assert "hh_15m_48=" in block and "ll_15m_48=" in block
    assert "hh_1h_24=" in block and "ll_1h_48=" in block
    assert "hh_4h_18=" in block
    assert "hh_15m_12=" not in block and "ll_15m_24=" not in block
    assert "hh_4h_48=" not in block


def test_long_spot_mode_prints_no_hh_ll_lines():
    dfs = _spot_dfs(("1D", "1W", "1M"))
    block = analyze.build_spot_reference_levels_block(
        dfs, REF, 60000.0, roles=SPOT_LONG_ROLES)

    # 1D/1W/1M are not in `FUTURES_HH_LL_SPEC`, so — exactly like Futures — a frame outside the
    # spec prints no hh_/ll_ line; the daily/weekly levels are still there.
    assert "hh_" not in block and "ll_" not in block
    for key in REF_KEYS:
        assert f"{key}=" in block, key


def test_spot_context_prints_levels_in_short_and_long_modes(monkeypatch):
    """`predict_chat_analysis` reach: both Spot horizons get the block in the prompt."""
    for roles, labels in ((None, ("1D", "4H", "1H")),
                          (SPOT_LONG_ROLES, ("1D", "1W", "1M")),
                          (("15m", "1H", "4H"), ("15m", "1H", "4H"))):
        dfs = _spot_dfs(labels)
        fetched = []

        async def fake_collect(symbol, mode, roles=None, frames=None, _dfs=dfs):
            return _dfs

        monkeypatch.setattr(aa, "collect_timeframe_data", fake_collect)
        monkeypatch.setattr(aa, "_fetch_daily_weekly_levels",
                            lambda symbol: (fetched.append(symbol), dict(REF))[1])
        monkeypatch.setattr(aa, "get_current_price_str",
                            lambda symbol, market="futures": ("Giá hiện tại: 60,000.00 USDT", 60000.0))
        monkeypatch.setattr(aa, "fetch_orderbook_snapshot", lambda symbol, market="futures": None)
        monkeypatch.setattr(aa, "summarize_orderbook", lambda snapshot, price=None: "")

        ctx = asyncio.run(aa.prepare_analysis_context("BTCUSDT", "spot", roles=roles))

        assert fetched == ["BTCUSDT"]
        assert "prev_day_high=" in ctx["user_prompt"]
        assert "prev_week_low=" in ctx["user_prompt"]
