import asyncio
import json
import os
import tempfile

# The DB must be separate from the real bot.db. Assigned directly on the module because analyze/evaluation_store
# read DB_PATH as a global at call time.
_TMP = tempfile.mkdtemp()
_TEST_DB = os.path.join(_TMP, "test_bot.db")

from core import analyze  # noqa: E402
from storage import evaluation_store  # noqa: E402
from credentials import key_store  # noqa: E402

analyze.DB_PATH = _TEST_DB
evaluation_store.DB_PATH = _TEST_DB
key_store.DB_PATH = _TEST_DB
analyze._prediction_db_initialized = False
analyze._auto_scan_db_initialized = False


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_live_tick(monkeypatch):
    """E1 re-reads the live tick before placing. The canned plans here carry fixed prices that
    never match a real tick, so the tick must read as unreadable (``None``) — the gate's
    fail-open contract — unless a test overrides it explicitly."""
    async def _none(*_a, **_k):
        return None
    monkeypatch.setattr(analyze, "_live_price_at_placement", _none)

VALID_PLAN = {
    "quyet_dinh": "LONG",
    "entry_thap": 59900.0, "entry_cao": 60100.0,
    "sl": 59400.0, "tp1": 61200.0, "tp2": 61800.0,
    "kich_hoat": "giá đã đóng nến vượt vùng",
    "bang_chung": {"entry": "ema20_1h", "sl": "đáy nến", "tp1": "đỉnh", "tp2": "đỉnh cao"},
    "rui_ro": ["nhiễu 15m"], "do_tin_cay": 72,
}

BAD_PLAN = dict(VALID_PLAN, sl=60500.0)  # SL on the wrong side for LONG

FACTS = {
    "price": 60000.0, "current_price": 60000.0,
    "atr14_1h": 500.0, "atr14_15m": 180.0,
    "ema20_1h": 59700.0, "ema20_15m": 59900.0, "h_15m_t-3": 60050.0,
}


def _canned_ctx():
    # Contains only the keys that the real prepare_analysis_context() returns and the real consumer reads
    # (xem analyze.analyze_symbol / _auto_scan_symbol_for_user).
    return {
        "timeframe_data": {}, "system_prompt": "SP",
        "current_price": 60000.0, "user_prompt": "UP",
        "feature_snapshot": "FS", "market_snapshot": "MS",
        "funding_context": None, "facts": dict(FACTS),
    }


def _run(coro):
    return asyncio.run(coro)


def _seed_agent(user_id, market, symbol, qty="100", leverage=10, share=0.8):
    key_store.DB_PATH = _TEST_DB
    key_store.save_api_keys(user_id, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    analyze.set_miniapp_agent_settings(
        user_id, market, "ToTo", symbol, qty, leverage, share,
    )


def test_manual_valid_plan_is_saved(monkeypatch, tmp_path):
    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", lambda s, u: json.dumps(VALID_PLAN))
    out = _run(analyze.analyze_symbol("BTCUSDT", "futures", user_id=990001, chat_id=1))
    # The user sees the rendered version; the raw JSON sits under the "json" key for the agent.
    assert '"quyet_dinh": "LONG"' in out["json"]
    assert '"entry_thap": 59900' in out["json"]
    assert "QUYẾT ĐỊNH: LONG" in out["text"] and "Entry:" in out["text"]
    assert '"quyet_dinh"' not in out["text"]


def test_manual_invalid_plan_repaired_then_rejected(monkeypatch):
    # The model returns a wrong plan and the fix is still wrong -> the guard rejects it, nothing is saved.
    calls = {"n": 0}

    def fake_llm(s, u):
        calls["n"] += 1
        return json.dumps(BAD_PLAN)

    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", fake_llm)
    out = _run(analyze.analyze_symbol("BTCUSDT", "futures", user_id=990002, chat_id=1))
    assert calls["n"] == 2  # 1 main call + 1 fix
    assert '"quyet_dinh": "NO_TRADE"' in out["json"]
    assert "NO TRADE" in out["text"] and '"quyet_dinh"' not in out["text"]
    assert "Bot đã tự lưu phân tích này" not in out["text"]


def test_manual_repair_recovers(monkeypatch):
    # Attempt 1 is wrong, the fix is right.
    calls = {"n": 0}

    def fake_llm(s, u):
        calls["n"] += 1
        return json.dumps(BAD_PLAN if calls["n"] == 1 else VALID_PLAN)

    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", fake_llm)
    out = _run(analyze.analyze_symbol("BTCUSDT", "futures", user_id=990003, chat_id=1))
    assert calls["n"] == 2
    assert '"quyet_dinh": "LONG"' in out["json"]
    assert "QUYẾT ĐỊNH: LONG" in out["text"]


def test_manual_no_trade_not_saved(monkeypatch):
    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(
        analyze, "request_json_analysis",
        lambda s, u: json.dumps({"quyet_dinh": "NO_TRADE", "ly_do": "trend chưa rõ"}))
    out = _run(analyze.analyze_symbol("BTCUSDT", "futures", user_id=990004, chat_id=1))
    assert '"quyet_dinh": "NO_TRADE"' in out["json"]
    assert "NO TRADE" in out["text"] and '"quyet_dinh"' not in out["text"]
    assert "Bot đã tự lưu" not in out["text"]


def test_autoscan_valid_plan_sent(monkeypatch):
    _seed_agent(990005, "futures", "BTCUSDT")
    monkeypatch.setattr(analyze, "collect_timeframe_data", lambda *a, **k: _async({}))
    monkeypatch.setattr(analyze, "_missing_critical_timeframes", lambda *a, **k: [])
    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", lambda s, u: json.dumps(VALID_PLAN))
    # E1 re-reads the live tick before placing; keep it inside the plan's validity.
    monkeypatch.setattr(analyze, "_live_price_at_placement", lambda *a, **k: _async(60000.0))

    class FakeLog:
        def __init__(self):
            self.entries = []

        async def __call__(self, stage, status, reason, **kw):
            self.entries.append((stage, status, reason))
            return {"send": False, "reason": reason, "stage": stage, "status": status, **kw}

    fake_log = FakeLog()
    result = _run(analyze._auto_scan_futures(
        symbol="BTCUSDT", mode="futures", user_id=990005, chat_id=1, scan_slot="s",
        ctx=_canned_ctx(), timeframe_data={}, system_prompt="SP", current_price=60000.0,
        market_snapshot="MS", feature_snapshot="FS",
        facts=dict(FACTS), log_and_return=fake_log,
    ))
    assert result["send"] is True
    assert result["direction"] == "LONG"
    assert "AUTO SCAN" in result["text"]


def test_autoscan_invalid_rejected(monkeypatch):
    _seed_agent(990006, "futures", "BTCUSDT")
    calls = {"n": 0}

    def fake_llm(s, u):
        calls["n"] += 1
        return json.dumps(BAD_PLAN)

    monkeypatch.setattr(analyze, "request_json_analysis", fake_llm)

    class FakeLog:
        def __init__(self):
            self.entries = []

        async def __call__(self, stage, status, reason, **kw):
            self.entries.append((stage, status, reason))
            return {"send": False, "reason": reason, "stage": stage, "status": status, **kw}

    fake_log = FakeLog()
    result = _run(analyze._auto_scan_futures(
        symbol="BTCUSDT", mode="futures", user_id=990006, chat_id=1, scan_slot="s",
        ctx=_canned_ctx(), timeframe_data={}, system_prompt="SP", current_price=60000.0,
        market_snapshot="MS", feature_snapshot="FS",
        facts=dict(FACTS), log_and_return=fake_log,
    ))
    assert result["send"] is False
    assert calls["n"] == 2  # main + fix, both still wrong -> rejected
    assert fake_log.entries[-1][0] == "guard"


def _async(value):
    async def _inner(*a, **k):
        return value
    return _inner()


BUY_JSON_PLAN = """{
  "quyet_dinh": "BUY",
  "entry_thap": 59900,
  "entry_cao": 60100,
  "sl": 59400,
  "tp1": 61200,
  "tp2": 61800,
  "kich_hoat": "Nến 4H đóng giữ hỗ trợ",
  "bang_chung": {"entry": "Hỗ trợ", "sl": "Đáy cấu trúc", "tp1": "Kháng cự", "tp2": "Đỉnh tuần"},
  "rui_ro": ["Thị trường đi ngang"],
  "do_tin_cay": 70
}"""


def test_spot_mode_returns_buy_json(monkeypatch):
    """long mode runs with a template that no longer has a Status line; the snapshot records TRADE."""
    import sqlite3

    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", lambda s, u: BUY_JSON_PLAN)
    out = _run(analyze.analyze_symbol("BTCUSDT", "spot", user_id=990007, chat_id=1))
    assert '"quyet_dinh": "BUY"' in out["json"]
    assert '"entry_thap": 59900' in out["json"]
    payload = json.loads(out["json"])
    # Manual Spot passes the LLM's own SL/Entry/TP straight to the user after geometry validation.
    assert abs(payload["sl"] - 59400.0) < 1e-6
    assert "QUYẾT ĐỊNH: BUY" in out["text"] and "Entry:" in out["text"]
    assert '"quyet_dinh"' not in out["text"]
    conn = sqlite3.connect(_TEST_DB)
    row = conn.execute(
        "SELECT planner_status FROM evaluation_cases WHERE mode='spot' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert row is not None and row[0] == "TRADE"


def test_autoscan_spot_missing_qty_aborts_plan(monkeypatch):
    """no_auto mode has been removed: a missing Qty → the plan is cancelled, no signal saved."""
    import sqlite3

    import pandas as pd

    _seed_agent(990008, "spot", "BTCUSDT", qty="", leverage=0)

    fake_dfs = {"1D": pd.DataFrame({"close": [1.0]})}
    monkeypatch.setattr(analyze, "collect_timeframe_data", lambda *a, **k: _async(fake_dfs))
    monkeypatch.setattr(analyze, "_missing_critical_timeframes", lambda *a, **k: [])
    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", lambda s, u: BUY_JSON_PLAN)
    conn = sqlite3.connect(_TEST_DB)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.commit()
    conn.close()

    result = _run(analyze.auto_scan_symbol_for_user("BTCUSDT", "spot", 990008, 5, scan_slot="s"))
    assert result.get("send") is True, result
    assert result.get("direction") == "BUY"
    assert '"quyet_dinh": "BUY"' in result["json"]
    assert "bị hủy" in result["text"] and "Khối lượng" in result["text"], result["text"]
    conn = sqlite3.connect(_TEST_DB)
    n = conn.execute("SELECT COUNT(*) FROM auto_scan_signals").fetchone()[0]
    conn.close()
    assert n == 0, "thiếu cấu hình thì không được lưu signal kiểu no_auto nữa"


# ─── _auto_execute_plan: the entry comes from the PLAN, guarded by the real price, demo re-anchor ──

def _stub_execute(monkeypatch, *, real_px, futu_base):
    """Trap place_plan's args; return (captured, placed_flag, fake_keys)."""
    from execution import executor as binance_executor
    from credentials import key_store
    captured = {}
    placed = {"n": 0}

    def fake_place(market, symbol, direction, entry_price, tp1, sl, qty, leverage, keys, plan_id,
                   tp2=None, tp1_share=None, defer_futures_protection=False, limit_entry=False):
        placed["n"] += 1
        captured.update(symbol=symbol, entry=entry_price, tp1=tp1, tp2=tp2, sl=sl, qty=qty,
                        direction=direction)
        return {"plan_id": plan_id, "entry_order_id": 1, "tp_algo_id": 2, "sl_algo_id": 3,
                "tp2_algo_id": 4 if tp2 else None,
                "qty": qty, "entry_price": entry_price}

    monkeypatch.setattr(analyze, "_auto_scan_order_cfg",
                        lambda uid, market, symbol: {
                            "agent": "ToTo", "qty": "100", "leverage": 10,
                            "tp1_share": 0.8,
                        })
    monkeypatch.setattr(analyze, "_auto_scan_agent_has_active_plan",
                        lambda *args, **kwargs: False)
    monkeypatch.setattr(analyze, "get_agent_selection_state",
                        lambda uid, m: {"user_enabled": True, "symbol": "ETHUSDT",
                                        "selection_epoch": 0, "enabled": True,
                                        "night_resume": False})
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: real_px)
    monkeypatch.setattr(binance_executor, "FUTURES_API_BASE", futu_base)
    # This test only checks the ENTRY PRICE — not min-order. Simulate a very low
    # minimum so it is not aborted early by the minimum-USDT check.
    monkeypatch.setattr(binance_executor, "min_order_usdt",
                        lambda *a, **k: {"usdt_min": 0.0001})
    monkeypatch.setattr(binance_executor, "place_plan", fake_place)
    monkeypatch.setattr(analyze, "update_signal_orders", lambda plan_id, **kw: None)
    return captured, placed


def test_execute_entry_uses_short_zone_low_for_fast_fill(monkeypatch):
    """SHORT: the entry takes the lower edge of the Entry zone — not current_price."""
    captured, placed = _stub_execute(
        monkeypatch, real_px=2700.0,
        futu_base=analyze.BINANCE_FUTURES_API_BASE,  # live run: ratio = 1
    )
    plan = {"entry_thap": 2695.0, "entry_cao": 2705.0, "sl": 2720.0, "tp1": 2690.0}
    block, info = _run(analyze._auto_execute_plan(
        user_id=1, mode="futures", symbol="ETHUSDT", direction="SHORT",
        plan=plan, plan_id="futu-eth-t1", current_price=2700.0,
    ))
    assert info["status"] == "placed", block
    assert placed["n"] == 1, block
    assert captured["entry"] == 2695.0      # SHORT takes the lower edge of the Entry zone
    assert captured["tp1"] == 2690.0        # unchanged while live
    assert captured["sl"] == 2720.0
    assert "Re-anchor" not in block


def test_execute_skips_when_real_price_outside_sl_tp(monkeypatch):
    """The real price ran past the SL → skip, place no order at all."""
    captured, placed = _stub_execute(
        monkeypatch, real_px=2725.0,
        futu_base=analyze.BINANCE_FUTURES_API_BASE,
    )
    plan = {"entry_thap": 2695.0, "entry_cao": 2705.0, "sl": 2720.0, "tp1": 2690.0}
    block, info = _run(analyze._auto_execute_plan(
        user_id=1, mode="futures", symbol="ETHUSDT", direction="SHORT",
        plan=plan, plan_id="futu-eth-t2", current_price=2700.0,
    ))
    assert placed["n"] == 0
    assert info["status"] == "aborted"
    assert "Kế hoạch bị hủy" in block and "hết hiệu lực" in block
    # The cancellation message must not leak the plan's Entry/SL/TP.
    assert "2,695" not in block and "2695" not in block


def test_execute_uses_live_symbol_and_keeps_plan_prices(monkeypatch):
    """Placement uses production symbol directly; Entry/TP/SL keep every number (no re-anchor)."""
    captured, placed = _stub_execute(
        monkeypatch, real_px=2700.0,
        futu_base="https://fapi.binance.com",
    )
    plan = {"entry_thap": 2695.0, "entry_cao": 2705.0, "sl": 2680.0, "tp1": 2740.0}
    block, info = _run(analyze._auto_execute_plan(
        user_id=1, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=plan, plan_id="futu-eth-t3", current_price=2700.0,
    ))
    assert info["status"] == "placed", block
    assert placed["n"] == 1, block
    assert captured["symbol"] == "ETHUSDT"
    assert captured["entry"] == 2705.0              # LONG takes the upper edge of the plan zone
    assert captured["tp1"] == 2740.0
    assert captured["sl"] == 2680.0
    assert "Re-anchor" not in block                 # the re-anchor mechanism was removed
    # The compact order-placement block: header + Plan... only, no orderId/algoId listing.
    assert "✅ ĐÃ ĐẶT LỆNH TỰ ĐỘNG" in block
    assert "Plan: futu-eth-t3" in block
    assert "entry:" not in block and "algoId" not in block


def test_autoscan_combo_fail_not_saved_and_plan_not_sent(monkeypatch):
    """Turning automation on while place_plan fails → no prediction/signal saved, no plan sent."""
    import sqlite3

    from execution import executor as binance_executor
    from credentials import key_store
    import pandas as pd

    _seed_agent(990010, "futures", "BTCUSDT")

    fake_dfs = {"1D": pd.DataFrame({"close": [1.0]})}
    monkeypatch.setattr(analyze, "collect_timeframe_data", lambda *a, **k: _async(fake_dfs))
    monkeypatch.setattr(analyze, "_missing_critical_timeframes", lambda *a, **k: [])
    monkeypatch.setattr(analyze, "prepare_analysis_context", lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", lambda s, u: json.dumps(VALID_PLAN))
    monkeypatch.setattr(analyze, "get_agent_selection_state",
                        lambda uid, m: {"user_enabled": True, "symbol": "BTCUSDT",
                                        "selection_epoch": 0, "enabled": True,
                                        "night_resume": False})
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 60000.0)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "FUTURES_API_BASE", analyze.BINANCE_FUTURES_API_BASE)
    # This test checks the intent ledger when place_plan fails — not min-order.
    monkeypatch.setattr(binance_executor, "min_order_usdt",
                        lambda *a, **k: {"usdt_min": 0.0001})

    def boom(*a, **k):
        raise binance_executor.ExecutorError(-2021, "Order would immediately trigger.")

    monkeypatch.setattr(binance_executor, "place_plan", boom)

    class FakeLog:
        def __init__(self):
            self.entries = []

        async def __call__(self, stage, status, reason, **kw):
            self.entries.append((stage, status, reason))
            return {"send": False, "reason": reason, "stage": stage, "status": status, **kw}

    conn = sqlite3.connect(_TEST_DB)
    before_pred = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    conn.execute("DELETE FROM auto_scan_signals")
    conn.commit()
    conn.close()

    result = _run(analyze._auto_scan_futures(
        symbol="BTCUSDT", mode="futures", user_id=990010, chat_id=1, scan_slot="s",
        ctx=_canned_ctx(), timeframe_data={}, system_prompt="SP", current_price=60000.0,
        market_snapshot="MS", feature_snapshot="FS",
        facts=dict(FACTS), log_and_return=FakeLog(),
    ))

    # Only the cancellation message is sent, NOT the plan.
    assert result["send"] is True
    assert "Kế hoạch bị hủy" in result["text"]
    assert "QUYẾT ĐỊNH" not in result["text"]
    assert "Entry:" not in result["text"]
    assert result.get("prediction_id") is None

    conn = sqlite3.connect(_TEST_DB)
    after_pred = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    n_sig = conn.execute("SELECT COUNT(*) FROM auto_scan_signals").fetchone()[0]
    # Check that failed attempt is recorded in intent ledger
    failed_intent = conn.execute(
        "SELECT intent_status FROM auto_scan_signals WHERE intent_status IN ('failed', 'entry_unknown')"
    ).fetchone()
    conn.close()
    assert after_pred == before_pred, "aborted thì không được lưu prediction"
    # Intent ledger records the attempt even on failure for recovery
    assert failed_intent is not None, "aborted thì phải ghi intent ledger để recovery"
    assert failed_intent[0] in ("failed", "entry_unknown")
