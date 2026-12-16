"""Predictions ("Dự đoán") horizons = the Spot agent short/long flows, minus the reviewer pass.

The contract (specifications/AD/analyze_analysis.md — "Predictions flow"):

  * ``short`` ("Ngắn hạn") fetches the SAME frame set a Spot agent in ``short`` mode fetches — the
    Futures set 4H/1H/15m (``FUTURES_TIMEFRAMES`` + ``_mode_frame_roles("futures")``), resolved
    through `core.agent_mode` so there is no second copy of the mapping.
  * ``long`` ("Dài hạn") keeps the long-term prediction set ``PREDICT_LONG_TIMEFRAMES`` (1D/1W/1M)
    with ``SPOT_LONG_ROLES``: this tab predicts, it is not the Spot agent's hourly swing cadence, and
    the whole long branch (prompt template roles, `long_insufficient_data_note`, the
    `collect_timeframe_data` branch) is already wired for those frames.
  * Both horizons go through the ordinary Spot pipeline, so the packet has the SAME shape the Spot
    agents get (per-candle rows, REGIME_CONTEXT, the reference-level block) and returns `facts`.
  * Neither horizon ever runs the planner reviewer (``_review_plan_if_enabled``); agents keep theirs.
"""

import asyncio
import inspect
import json

import pandas as pd
import pytest

from core import agent_mode
from core import analyze
from core import analyze_analysis as aa
from core.analyze_config import FUTURES_TIMEFRAMES, PREDICT_LONG_TIMEFRAMES, SPOT_LONG_ROLES
from trading.engine_plan import parse_predict_horizon

REF = {"prev_day_high": 61000.0, "prev_day_low": 59000.0, "prev_day_close": 60000.0,
       "today_open": 60000.0, "today_high": 60500.0, "today_low": 59500.0,
       "prev_week_high": 62000.0, "prev_week_low": 58000.0}

# Same fixture shape as tests/test_reference_levels_spot.py: candles anchored in 2020, so the
# live-candle progress clamps to 100% and the packet is reproducible without freezing the clock.
def _sample_df(n=300, start="2020-01-01", freq="h"):
    idx = pd.date_range(start, periods=n, freq=freq, tz="UTC")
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


def _spot_dfs(labels):
    key = tuple(labels)
    if key not in _DF_CACHE:
        _DF_CACHE[key] = {label: analyze.add_indicators(_sample_df()) for label in key}
    return _DF_CACHE[key]


def _valid_buy_plan() -> str:
    return json.dumps({
        "quyet_dinh": "BUY",
        "entry_thap": 59900.0, "entry_cao": 60100.0,
        "sl": 58000.0, "tp1": 63000.0, "tp2": 65000.0,
        "kich_hoat": "nến 15m đóng trên EMA20",
        "rui_ro": ["biến động mạnh"],
    }, ensure_ascii=False)


class _Harness:
    """Runs `predict_chat_analysis` with Binance/LLM stubbed and records the wiring."""

    def __init__(self, monkeypatch):
        self.calls = []
        self.prompts = []

        async def fake_collect(symbol, mode, roles=None, frames=None):
            self.calls.append({"symbol": symbol, "mode": mode, "roles": roles, "frames": frames})
            return _spot_dfs(tuple(frames) if frames else (roles or ("1D", "4H", "1H")))

        def fake_llm(system_prompt, user_prompt):
            self.prompts.append({"system": system_prompt, "user": user_prompt})
            return _valid_buy_plan()

        monkeypatch.setattr(aa, "collect_timeframe_data", fake_collect)
        monkeypatch.setattr(aa, "_fetch_daily_weekly_levels", lambda symbol: dict(REF))
        monkeypatch.setattr(aa, "get_current_price_str",
                            lambda symbol, market="futures": ("Giá hiện tại: 60,000.00 USDT", 60000.0))
        monkeypatch.setattr(aa, "fetch_orderbook_snapshot", lambda symbol, market="futures": None)
        monkeypatch.setattr(aa, "summarize_orderbook", lambda snapshot, price=None: "")
        monkeypatch.setattr(aa, "ensure_ai_config", lambda: None)
        monkeypatch.setattr(aa, "request_json_analysis", fake_llm)

    def run(self, horizon, symbol="BTCUSDT"):
        return asyncio.run(aa.predict_chat_analysis(symbol, horizon))


# ─── 1. the frame set per horizon ─────────────────────────────────────────────


def test_short_horizon_uses_the_spot_short_mode_frames(monkeypatch):
    """Short ("Ngắn hạn") = the Futures frame set, byte-for-byte the Spot short agent's set."""
    harness = _Harness(monkeypatch)
    harness.run("short")

    call = harness.calls[0]
    assert call["mode"] == "spot", "predictions still read Spot candles"
    assert call["frames"] == FUTURES_TIMEFRAMES
    # Delegated to the spot-mode resolver: no second copy of 4H/1H/15m anywhere.
    assert call["frames"] == agent_mode.spot_analysis_frames("short")
    assert call["roles"] == ("15m", "1H", "4H")
    assert call["roles"] == agent_mode.spot_analysis_roles("short")


def test_long_horizon_keeps_the_long_term_prediction_frames(monkeypatch):
    harness = _Harness(monkeypatch)
    harness.run("long")

    call = harness.calls[0]
    assert call["mode"] == "spot"
    assert call["frames"] == PREDICT_LONG_TIMEFRAMES
    assert tuple(call["frames"]) == ("1D", "1W", "1M")
    assert call["roles"] == SPOT_LONG_ROLES


def test_predict_horizon_resolvers_mirror_the_spot_modes():
    # Short: identical objects/values the Spot short agent uses.
    assert agent_mode.predict_analysis_frames("short") == agent_mode.spot_analysis_frames("short")
    assert agent_mode.predict_analysis_roles("short") == agent_mode.spot_analysis_roles("short")
    # Long: the long-term prediction set.
    assert agent_mode.predict_analysis_frames("long") == PREDICT_LONG_TIMEFRAMES
    assert agent_mode.predict_analysis_roles("long") == SPOT_LONG_ROLES
    # Absent/garbled → short (the entry point's own default).
    assert agent_mode.predict_analysis_frames(None) == FUTURES_TIMEFRAMES
    assert agent_mode.predict_analysis_frames("???") == FUTURES_TIMEFRAMES
    assert agent_mode.normalize_predict_horizon("LONG") == "long"
    assert agent_mode.normalize_predict_horizon(" Dài hạn ") == "short"  # text is parsed by the API


@pytest.mark.parametrize("text,expected", [
    ("short", "short"), ("SHORT", "short"), ("long", "long"), ("Long", "long"),
    ("ngắn hạn", "short"), ("ngan han", "short"), ("ngắn", "short"),
    ("dài hạn", "long"), ("dai", "long"), ("dài?", "long"),
    ("", None), ("btcusdt", None),
])
def test_parse_predict_horizon_accepts_the_ui_values(text, expected):
    """The UI sends the canonical "short"/"long" (the SPOT_MODE_LABEL keys); typed text still works."""
    assert parse_predict_horizon(text) == expected


# ─── 2. the packet shape + facts, for both horizons ───────────────────────────


@pytest.mark.parametrize("horizon,target_frame", [("short", "15m"), ("long", "1W")])
def test_both_horizons_get_the_spot_packet_shape_and_facts(monkeypatch, horizon, target_frame):
    harness = _Harness(monkeypatch)
    result = harness.run(horizon)

    prompt = harness.prompts[0]["user"]
    # Same blocks the Spot agents now get: objective packet, reference levels, REGIME_CONTEXT.
    assert "OBJECTIVE_MARKET_PACKET" in prompt
    assert "\n\n== MỨC THAM CHIẾU ==" in prompt
    assert "prev_day_high=" in prompt and "prev_week_low=" in prompt
    assert "== REGIME_CONTEXT" in prompt
    # Per-candle rows (t0 = newest closed candle, t-1 the one before it), no duplicate RAW OHLCV dump.
    assert "t0 | " in prompt and "t-1 | " in prompt
    assert "RAW OHLCV:" not in prompt
    assert prompt.index("== REGIME_CONTEXT") < prompt.index(f"== {target_frame}:")

    facts = result["facts"]
    assert facts, "both horizons must expose the facts dict, not only rendered text"
    for key in ("prev_day_high", "prev_week_low", "current_price"):
        assert key in facts, key
    assert any(k.startswith("regime_") for k in facts), sorted(facts)[:20]
    assert any(k.startswith(("atr14_", "ema", "rsi14_")) for k in facts), sorted(facts)[:20]

    # The system prompt is rendered for the frames of the chosen horizon.
    system = harness.prompts[0]["system"]
    assert "{" + "trigger_frame" + "}" not in system
    expected_frames = agent_mode.predict_analysis_roles(horizon)
    assert all(frame in system for frame in expected_frames), expected_frames


def test_horizon_is_normalized_and_reported(monkeypatch):
    harness = _Harness(monkeypatch)
    short = harness.run("SHORT")

    assert short["horizon"] == "short"
    assert short["frames"] == list(FUTURES_TIMEFRAMES)
    assert short["roles"] == ["15m", "1H", "4H"]


# ─── 3. no reviewer on the Predictions path (agents keep theirs) ─────────────


def test_predictions_never_run_the_reviewer(monkeypatch):
    """The reviewer would explode if it were reached — Predictions must finish without it."""
    harness = _Harness(monkeypatch)
    reviewed = []

    def _boom(*args, **kwargs):
        reviewed.append((args, kwargs))
        raise AssertionError("the reviewer must never run for Predictions")

    monkeypatch.setattr(aa, "_review_plan_if_enabled", _boom)
    monkeypatch.setattr(aa, "PLAN_REVIEWER_ENABLED", True)

    for horizon in ("short", "long"):
        result = harness.run(horizon)
        assert result["json"]["quyet_dinh"] == "BUY"
        assert result["text"]
    assert reviewed == []


def test_predict_chat_analysis_source_has_no_reviewer_or_sl_buffer_call():
    source = inspect.getsource(aa.predict_chat_analysis)
    assert "_review_plan_if_enabled" not in source
    assert "_apply_spot_sl_buffer" not in source
    # Manual Spot (`analyze_symbol`) likewise keeps LLM output as-is after geometry validation.
    spot_manual_source = inspect.getsource(aa.analyze_symbol)
    assert "_review_plan_if_enabled" not in spot_manual_source
    assert "_apply_spot_sl_buffer" not in spot_manual_source
    # Trading/Auto Scan paths still call the reviewer.
    assert "_review_plan_if_enabled" in inspect.getsource(aa._analyze_symbol_futures)
    assert "_review_plan_if_enabled" in inspect.getsource(analyze._auto_scan_futures)
    assert "_review_plan_if_enabled" in inspect.getsource(analyze.auto_scan_symbol_for_user)


def test_predictions_keep_exact_llm_sl_even_if_buffer_enabled(monkeypatch):
    """Whatever SL/Entry/TP the LLM returns goes straight to the user without SL buffer mutation."""
    from trading import plan_gates

    harness = _Harness(monkeypatch)
    monkeypatch.setattr(plan_gates, "SL_BUFFER_ENABLED", True)
    result = harness.run("short")
    assert result["json"]["quyet_dinh"] == "BUY"
    assert result["json"]["sl"] == 58000.0
    assert result["json"]["entry_thap"] == 59900.0
    assert result["json"]["tp1"] == 63000.0


# ─── 4. an invalid plan is still rejected without the reviewer ───────────────


def test_invalid_plan_turns_into_no_trade_without_the_reviewer(monkeypatch):
    harness = _Harness(monkeypatch)
    monkeypatch.setattr(aa, "request_json_analysis", lambda system, user: json.dumps({
        "quyet_dinh": "BUY", "entry_thap": 60100.0, "entry_cao": 59900.0,
        "sl": 58000.0, "tp1": 63000.0,
    }))

    result = harness.run("short")

    assert result["json"]["quyet_dinh"] == "NO_TRADE"
    assert "Entry" in result["json"]["ly_do"]


@pytest.mark.parametrize("bad_plan", [
    {"quyet_dinh": "BUY", "entry_thap": 59900.0, "entry_cao": 60100.0, "sl": 60000.0, "tp1": 63000.0},
    {"quyet_dinh": "BUY", "entry_thap": 59900.0, "entry_cao": 60100.0, "sl": 58000.0, "tp1": 60000.0},
    {"quyet_dinh": "BUY", "entry_thap": 59900.0, "entry_cao": 60100.0, "sl": 58000.0, "tp1": 63000.0, "tp2": 62000.0},
])
def test_wrong_side_sl_or_tp_is_rejected_in_predictions(monkeypatch, bad_plan):
    harness = _Harness(monkeypatch)
    monkeypatch.setattr(aa, "request_json_analysis", lambda system, user: json.dumps(bad_plan))
    result = harness.run("short")
    assert result["json"]["quyet_dinh"] == "NO_TRADE"
