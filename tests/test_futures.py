import pandas as pd
import pytest

from core import analyze
from trading import plan_gates
from trading.plan_validator import validate_plan


@pytest.fixture
def sl_buffer_on(monkeypatch):
    """The ATR SL buffer is TEMPORARILY disabled in production (owner request). These tests still
    cover the buffer MATHS, so they re-enable it for the duration of the test."""
    monkeypatch.setattr(plan_gates, "SL_BUFFER_ENABLED", True)


def _sample_df(n=120, start="2026-09-01 00:00"):
    idx = pd.date_range(start, periods=n, freq="h", tz="UTC")
    base = 60000.0
    rows = []
    for i, ts in enumerate(idx):
        o = base + i * 2.0
        h = o + 60.0
        l = o - 60.0
        c = o + 10.0
        rows.append({
            "timestamp": ts, "open": o, "high": h, "low": l, "close": c,
            "volume": 100.0 + (i % 5), "close_time": ts + pd.Timedelta(hours=1),
            "quote_volume": 1000.0, "count": 10,
            "taker_buy_volume": 55.0, "taker_buy_quote_volume": 550.0, "ignore": 0,
        })
    return pd.DataFrame(rows)


def test_futures_indicators():
    df = analyze.add_indicators_futures(_sample_df(250))
    assert df is not None and not df.empty
    for col in ("ema_20", "ema_50", "rsi_14", "atr_14", "vol_ratio", "rng", "cl_pct"):
        assert col in df.columns
    assert (df["atr_14"] > 0).all()


def _packet_dfs(n=300):
    return {
        "4H": analyze.add_indicators_futures(_sample_df(n)),
        "1H": analyze.add_indicators_futures(_sample_df(n)),
        "15m": analyze.add_indicators_futures(_sample_df(n)),
    }


def test_futures_packet_facts_cover_printed_refs():
    import re
    dfs = _packet_dfs()
    ref = {"prev_day_high": 61000.0, "prev_day_low": 59000.0, "prev_day_close": 60000.0,
           "today_open": 60000.0, "today_high": 60500.0, "today_low": 59500.0,
           "prev_week_high": 62000.0, "prev_week_low": 58000.0}
    derivs = {"funding_hist": [0.01, 0.01, 0.02, 0.01],
              "funding": {"latest_pct": 0.01, "history_pct": [0.01, 0.01, 0.02, 0.01]},
              "oi_chg_1h": 1.0, "price_chg_1h": 0.5, "long_short_top": 1.2, "long_short_crowd": 1.0,
              "taker_buy_pct_1h": 52.0}
    text, facts = analyze.build_futures_packet(dfs, ref, derivs, 60000.0, symbol="BTCUSDT")
    assert "OBJECTIVE_MARKET_PACKET" in text
    for key in ("ema20_1h", "ema50_4h", "atr14_1h", "prev_day_high"):
        assert key in facts, key
    assert re.search(r"== 4H:", text) and re.search(r"== 1H:", text) and re.search(r"== 15m:", text)
    assert "== REGIME_CONTEXT" in text
    assert "regime_4h_width_pct" in facts
    assert "regime_1h_alternations" in facts
    assert "regime_15m_position_pct" in facts
    # (c) no liquidation block is left in the packet or the facts.
    assert "RỦI RO ĐÒN BẨY" not in text
    assert "liq_" not in text
    # (f) the derivatives block prints key=value and matches the facts in both directions.
    phai_sinh = text.split("== PHÁI SINH ==")[1].split("\n== ")[0]
    printed_keys = set(re.findall(r"\b([a-z_0-9]+)=", phai_sinh))
    printed_keys.discard("funding_last")  # funding_last appears in a note, not as a printed key=value
    deriv_fact_keys = {k for k in facts if k.startswith(
        ("funding_", "oi_chg_", "price_chg_", "long_short_", "taker_buy_pct_"))}
    assert printed_keys <= deriv_fact_keys, printed_keys - deriv_fact_keys
    assert deriv_fact_keys <= printed_keys | {"funding_last"}, deriv_fact_keys - printed_keys
    assert "funding_4=" in phai_sinh and "funding_last = funding_4" in phai_sinh


def test_candle_block_two_segments():
    """(a) Two candle segments: correct row count, old segment trimmed, latest segment full width; (b) facts match."""
    dfs = {"1H": analyze.add_indicators_futures(_sample_df(300))}
    facts: dict = {}
    block = analyze._futures_candle_block("1H", dfs["1H"], 48, 60000.0, None, facts)
    lines = block.splitlines()
    old_header = next(l for l in lines if "đoạn cũ" in l)
    new_header = next(l for l in lines if "đoạn gần nhất" in l)
    old_lines = [l for l in lines[lines.index(old_header) + 1:lines.index(new_header)]]
    new_lines = [l for l in lines[lines.index(new_header) + 1:]]
    assert len(old_lines) == 24, len(old_lines)      # 48 - FUTURES_FULL_COLS_N(24)
    assert len(new_lines) == 24, len(new_lines)
    assert "vr" not in old_header and "rng" not in old_header
    assert "vr" in new_header and "cl%" in new_header
    # (b) facts: o/h/l/c for EVERY candle; vr/tb/rng/cl ONLY for the latest segment.
    assert "o_1h_t-47" in facts and "c_1h_t0" in facts
    assert "vr_1h_t-47" not in facts and "o_1h_t-47" in facts
    assert "vr_1h_t0" in facts and "cl_1h_t0" in facts
    # (e) the futures prompt no longer has a duplicated LIVE block.
    prompt = analyze.build_futures_user_prompt(symbol="BTCUSDT", current_price_str="Giá hiện tại: 60,000", feature_block=block)
    assert "SYNCHRONIZED_DECISION_SNAPSHOT" not in prompt
    assert "LIVE SNAPSHOT" not in prompt


def test_futures_packet_missing_ref_levels():
    dfs = {
        "4H": analyze.add_indicators_futures(_sample_df(320)),
        "1H": analyze.add_indicators_futures(_sample_df(320)),
        "15m": analyze.add_indicators_futures(_sample_df(320)),
    }
    text, facts = analyze.build_futures_packet(dfs, {}, {}, 60000.0, symbol="BTCUSDT")
    assert "OBJECTIVE_MARKET_PACKET" in text
    assert "prev_day_high" not in facts


def test_spot_mode_uses_daily_4h_and_1h_frames():
    assert analyze._mode_frame_roles("spot") == ("1H", "4H", "1D")
    assert set(analyze.SPOT_TIMEFRAMES) == {"1D", "4H", "1H"}
    prompt = analyze.load_system_prompt("spot")
    assert "QUYẾT ĐỊNH" in prompt
    assert "1D" in prompt and "4H" in prompt and "1H" in prompt
    assert "1W" not in prompt


def test_spot_packet_separates_context_structure_and_trigger():
    dfs = {
        "1D": analyze.add_indicators(_sample_df(300)),
        "4H": analyze.add_indicators(_sample_df(300)),
        "1H": analyze.add_indicators(_sample_df(300)),
    }
    packet = analyze.build_feature_engineering_block(dfs, "spot", 60000.0)
    # The SPOT REGIME_CONTEXT is the very block Futures prints (same header, same field labels).
    assert "REGIME_CONTEXT (phép đo thị trường; không phải tín hiệu mua/bán)" in packet
    assert "1D:" in packet and "4H:" in packet and "1H:" in packet


def test_spot_regime_context_has_ema20_for_4h_and_1h():
    df = analyze.add_indicators(_sample_df(300))
    assert "ema_20" in df.columns
    packet = analyze.build_feature_engineering_block({"4H": df, "1H": df}, "spot", 60000.0)
    for label in ("4H:", "1H:"):
        line = next(line for line in packet.splitlines() if line.startswith(label))
        assert "ema_gap=N/A" not in line
        assert "ema_slope_4bars=N/A" not in line


def test_system_prompt_placeholders_replaced():
    prompt = analyze.load_system_prompt("futures")
    for token in ("{MIN_RR}", "{SL_ATR_MIN}", "{SL_ATR_MAX}", "{LIQ_SL_MULT}",
                  "{ENTRY_READY_ATR15}", "{CITE_TOL_PCT}"):
        assert token not in prompt
    assert "0.25 lần atr14_15m" not in prompt
    assert "buffer" not in prompt.lower()
    assert "áp dụng buffer" not in prompt
    assert "2% giá" not in prompt
    for audit_term in (
        "KIỂM TRA SỐ HỌC", "validator", "hệ thống làm sau",
        "danh sách lỗi", "MIN_RR", "SL_ATR", "ENTRY_READY", "CITE_TOL",
    ):
        assert audit_term not in prompt
    assert "REGIME_CONTEXT" in prompt
    assert "R:R tối thiểu 1.2" not in prompt
    assert "Không được chọn LONG rồi SHORT" in prompt
    assert "LIMIT chờ khớp" in prompt
    assert "dan_chung" not in prompt


def test_prompts_do_not_mention_sl_adjustment_buffers():
    for path in ("prompts/analyze_system_prompt_futures.txt", "prompts/analyze_system_prompt_spot.txt"):
        text = open(path, encoding="utf-8").read()
        lowered = text.lower()
        for banned in ("buffer", "0.20%", "0.998"):
            assert banned not in lowered, f"{path}: còn {banned}"
        for phrase in ("ép lệnh hợp lệ", "SL cuối cùng", "gửi lên sàn", "từ 3 đến 8"):
            assert phrase not in text, f"{path}: còn {phrase}"
    spot = open("prompts/analyze_system_prompt_spot.txt", encoding="utf-8").read()
    assert "SL cuối = mức SL cấu trúc" not in spot
    for audit_term in ("validator", "hệ thống làm sau", "danh sách lỗi",
                       "điều kiện kiểm tra", "MIN_RR", "SL_ATR"):
        assert audit_term not in spot


def test_prompts_have_no_citation_schema():
    for path in ("prompts/analyze_system_prompt_futures.txt", "prompts/analyze_system_prompt_spot.txt"):
        text = open(path, encoding="utf-8").read()
        assert "dan_chung" not in text, f"{path}: còn dan_chung"
        assert "CÁCH TRÍCH DẪN" not in text, f"{path}: còn CÁCH TRÍCH DẪN"


def test_prompts_have_two_states_only():
    for path in ("prompts/analyze_system_prompt_futures.txt", "prompts/analyze_system_prompt_spot.txt"):
        text = open(path, encoding="utf-8").read()
        for banned in ("READY_TO_ENTER", "SETUP_WAITING_TRIGGER", "STATUS_PARSE_ERROR",
                       "Trạng thái:", "trang_thai"):
            assert banned not in text, f"{path}: còn {banned}"


def test_no_legacy_status_strings_in_flow_code():
    files = ("core/analyze.py", "trading/plan_validator.py", "scheduler/symbol_control.py",
             "bot.py", "credentials/auth.py")
    banned = ("READY_TO_ENTER", "SETUP_WAITING_TRIGGER", "STATUS_PARSE_ERROR",
              "chờ trigger", "Trigger đã sẵn sàng")
    for fname in files:
        text = open(fname, encoding="utf-8").read()
        for token in banned:
            assert token not in text, f"{fname}: còn {token}"


def _base_facts(price=60000.0, atr=500.0):
    return {
        "price": price, "current_price": price,
        "atr14_1h": atr, "atr14_15m": 180.0,
        "ema20_1h": price - 300.0, "ema20_15m": price - 100.0,
        "prev_day_high": price + 800.0, "h_15m_t-3": price + 50.0, "c_1h_t0": price - 20.0,
    }


def _base_plan(price=60000.0):
    return {
        "quyet_dinh": "LONG",
        "entry_thap": price - 100.0, "entry_cao": price + 100.0,
        "sl": price - 600.0, "tp1": price + 1200.0, "tp2": price + 1800.0,
        "kich_hoat": "gia nam trong vung", "bang_chung": {"entry": "x", "sl": "y", "tp1": "z"},
        "rui_ro": ["nhieu"], "do_tin_cay": 70,
    }


def test_validator_accepts_good_plan():
    assert validate_plan(_base_plan(), _base_facts()) == []


def test_futures_sl_buffer_changes_only_sl(sl_buffer_on):
    # A2: `SL_final = model_SL ∓ buffer`; the buffer is `3 × ATR14(4H)%` (floor 3 %), so an
    # ATR of 0.5 % still widens by the 3 % floor.
    long_plan = {"quyet_dinh": "LONG", "sl": 99.0, "tp1": 110.0, "tp2": 120.0}
    adjusted_long = analyze._apply_futures_sl_buffer(long_plan, atr_pct=0.5)
    assert adjusted_long["sl"] == pytest.approx(99.0 * 0.97)
    assert adjusted_long["sl_original"] == pytest.approx(99.0)
    assert adjusted_long["tp1"] == 110.0 and adjusted_long["tp2"] == 120.0

    short_plan = {"quyet_dinh": "SHORT", "sl": 101.0, "tp1": 90.0, "tp2": 80.0}
    adjusted_short = analyze._apply_futures_sl_buffer(short_plan, atr_pct=0.5)
    assert adjusted_short["sl"] == pytest.approx(101.0 * 1.03)
    assert adjusted_short["sl_original"] == pytest.approx(101.0)
    assert adjusted_short["tp1"] == 90.0 and adjusted_short["tp2"] == 80.0
    # The old buffer read the plan dict; the new one takes the ATR (the plan is not consulted).
    assert long_plan["sl"] == 99.0 and short_plan["sl"] == 101.0


def test_sl_buffer_rounds_float_residue(sl_buffer_on):
    """float multiplication of the buffer produces odd values like68910.40000001 (IEEE754) — the plan MUST
    round to68910.4 so the message/DB/UI does not print garbage digits."""
    short = analyze._apply_futures_sl_buffer(
        {"quyet_dinh": "SHORT", "entry_thap": 66260.0, "entry_cao": 66260.0,
         "sl": 66260.0, "tp1": None, "tp2": 69000.0}, atr_pct=1.0)
    assert repr(short["sl"]) == "68247.8"
    long_ = analyze._apply_futures_sl_buffer(
        {"quyet_dinh": "LONG", "entry_thap": 100.0, "entry_cao": 100.0,
         "sl": 99.5, "tp1": 101.0, "tp2": 101.5}, atr_pct=None)
    # A4 — no ATR → the 4 % fallback.
    assert repr(long_["sl"]) == repr(round(99.5 * 0.96, 8))
    spot = analyze._apply_spot_sl_buffer(
        {"quyet_dinh": "BUY", "sl": 123.45}, atr_pct=None)
    # S1 — spot shares the ATR maths now: an unreadable ATR → the 4 % fallback (the old fixed
    # 20 % is only the CEILING of the spot gate, see trading/plan_gates.evaluate_spot_plan).
    assert repr(spot["sl"]) == repr(round(123.45 * 0.96, 8))


def test_futures_sl_buffer_scales_with_atr(sl_buffer_on):
    """`buffer = clamp(ATR7(4H)%, 3 %, 6 %)`: the buffer IS the ATR, clamped at both ends."""
    plan = {"quyet_dinh": "LONG", "entry_thap": 99.5, "entry_cao": 100.5,
            "sl": 98.0, "tp1": 101.5, "tp2": 102.0}
    # Below the floor → 3 %.
    assert analyze._apply_futures_sl_buffer(plan, atr_pct=0.91)["sl"] == pytest.approx(98.0 * 0.97)
    assert analyze._apply_futures_sl_buffer(plan, atr_pct=2.50)["sl"] == pytest.approx(98.0 * 0.97)
    # Inside the band → the ATR value verbatim.
    assert analyze._apply_futures_sl_buffer(plan, atr_pct=3.81)["sl"] == pytest.approx(
        98.0 * (1 - 0.0381))
    assert analyze._apply_futures_sl_buffer(plan, atr_pct=4.80)["sl"] == pytest.approx(
        98.0 * (1 - 0.048))
    # Above the cap → 6 %, never more.
    assert analyze._apply_futures_sl_buffer(plan, atr_pct=15.60)["sl"] == pytest.approx(
        98.0 * 0.94)
    # The same ATR on a SHORT widens the other way.
    short = dict(plan, quyet_dinh="SHORT", sl=102.0)
    assert analyze._apply_futures_sl_buffer(short, atr_pct=3.81)["sl"] == pytest.approx(
        102.0 * (1 + 0.0381))


def test_futures_sl_buffer_never_tightens(sl_buffer_on):
    """A2 — the buffer only ever moves the SL AWAY from the entry."""
    long_plan = {"quyet_dinh": "LONG", "entry_thap": 99.0, "entry_cao": 101.0, "sl": 98.0}
    assert analyze._apply_futures_sl_buffer(long_plan, atr_pct=0.5)["sl"] < 98.0
    short_plan = {"quyet_dinh": "SHORT", "entry_thap": 99.0, "entry_cao": 101.0, "sl": 102.0}
    assert analyze._apply_futures_sl_buffer(short_plan, atr_pct=0.5)["sl"] > 102.0


def test_futures_sl_buffer_tp1_and_tp2_are_untouched(sl_buffer_on):
    """The owner's rule: only the SL is widened — TP1/TP2 keep the model's numbers."""
    plan = {"quyet_dinh": "SHORT", "entry_thap": 68540.0, "entry_cao": 68560.0,
            "sl": 69150.0, "tp1": 67449.0, "tp2": 67000.0}
    out = analyze._apply_futures_sl_buffer(plan, atr_pct=4.8)
    assert out["sl"] == pytest.approx(69150.0 * 1.048)
    assert out["tp1"] == 67449.0 and out["tp2"] == 67000.0


def test_spot_sl_buffer_changes_only_sl(sl_buffer_on):
    """S1 — the spot SL is widened by `clamp(ATR7(4H)%, 3 %, 6 %)`, never by a fixed 20 %."""
    plan = {"quyet_dinh": "BUY", "sl": 100.0, "tp1": 120.0, "tp2": 130.0}
    adjusted = analyze._apply_spot_sl_buffer(plan, atr_pct=1.0)      # below floor → 3 %
    assert adjusted["sl"] == pytest.approx(97.0)
    assert adjusted["sl_original"] == 100.0
    assert adjusted["tp1"] == 120.0 and adjusted["tp2"] == 130.0
    # 3 % ATR → 3 %; 6 % ATR → 6 %; 20 % ATR → clamped to the 6 % cap.
    assert analyze._apply_spot_sl_buffer(plan, atr_pct=3.0)["sl"] == pytest.approx(100.0 * 0.97)
    assert analyze._apply_spot_sl_buffer(plan, atr_pct=6.0)["sl"] == pytest.approx(100.0 * 0.94)
    assert analyze._apply_spot_sl_buffer(plan, atr_pct=20.0)["sl"] == pytest.approx(100.0 * 0.94)
    # The plan dict itself is not mutated (the helper copies).
    assert plan["sl"] == 100.0


def test_validator_rejects_wrong_side_sl():
    plan = _base_plan()
    plan["sl"] = 60000.0 + 500.0
    assert validate_plan(plan, _base_facts())


def test_validator_does_not_apply_max_sl_pct_rule():
    # No more % price limit.
    plan = _base_plan()
    plan["sl"] = 60000.0 - 1300.0
    errors = validate_plan(plan, _base_facts())
    assert not any("% giá vượt giới hạn" in e for e in errors), errors
    # No more liq_ references in the validator.
    import inspect
    src = inspect.getsource(validate_plan)
    assert "liq_" not in src


def test_validator_only_checks_structure():
    # Low R:R, Entry far from the current price, empty evidence → still passes because those checks were removed.
    plan = _base_plan()
    plan["tp1"] = 60000.0 + 101.0
    facts = _base_facts()
    facts["price"] = facts["current_price"] = 55000.0
    assert validate_plan(plan, facts) == []


def test_render_roundtrip():
    plan = _base_plan()
    text = analyze.render_plan_text(plan, "BTCUSDT", "FUTURES", 60000.0)
    parsed = analyze.parse_prediction_from_output(text)
    assert parsed["direction"] == "LONG"
    assert abs(parsed["entry_low"] - 59900.0) < 1e-6
    assert abs(parsed["entry_high"] - 60100.0) < 1e-6
    assert abs(parsed["sl"] - 59400.0) < 1e-6
    assert abs(parsed["tp1"] - 61200.0) < 1e-6


def test_render_roundtrip_small_price():
    plan = _base_plan(price=0.08423)
    plan.update({"entry_thap": 0.08300, "entry_cao": 0.08400, "sl": 0.08200, "tp1": 0.08600, "tp2": 0.08800})
    text = analyze.render_plan_text(plan, "XUSDT", "FUTURES", 0.08423)
    parsed = analyze.parse_prediction_from_output(text)
    assert abs(parsed["entry_low"] - 0.08300) < 1e-9
    assert abs(parsed["tp1"] - 0.08600) < 1e-9
