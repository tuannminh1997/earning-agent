"""Mini App agent card editing: validation and session-config persistence."""

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from core import analyze
from credentials import auth
from execution import executor as binance_executor
from storage import evaluation_store
from credentials import key_store
from api import server as m

FEE_RATE = 0.001     # taker fee the wallet demand carries (R3)
STEP = 0.01          # quote quantum of the symbols used here (executor.demand_quantum)


def _demand(required):
    """R3 — the wallet demand for an UNCOVERED requirement: fee buffer + round UP.

    The money gates compare `ceil((required − reserved) × (1 + fee_rate) / step) × step`
    with the wallet, so a wallet of exactly `required` no longer funds the order.
    """
    if required <= 0:
        return 0.0
    # `round(..., 10)` mirrors `executor._ceil_to_quantum` (float noise would otherwise
    # make 140 × 1.001 round to 140.14000000000001 instead of 140.14).
    return round(math.ceil(round(required * (1.0 + FEE_RATE) / STEP, 9)) * STEP, 10)


@pytest.fixture(autouse=True)
def _awake_by_default(monkeypatch):
    """Sleep hours have been removed from the bot — the fixture keeps its old name and patches nothing."""


def _configured_states(agents):
    """States of the agents this test seeded (roster is 5 per tab, only 2 configured)."""
    return [a["state"] for a in agents if a["has_config"]]


def _seed_db(monkeypatch, tmp_path):
    db = str(tmp_path / "agent_states.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "5", 20, 0.8)
    analyze.set_miniapp_agent_settings(9, "futures", "NiNi", "ETHUSDT", "1", 10, 0.6)
    return {
        "chat_id": 9, "qty": "", "leverage": 0, "tp1_share": 0.8,
        "symbol": "BTCUSDT,ETHUSDT",
    }


def _set_session_flags(enabled: bool, night_resume: bool) -> None:
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_market_settings SET enabled=?, night_resume=?, user_enabled=? "
            "WHERE user_id=9 AND market='futures'",
            (1 if enabled else 0, 1 if night_resume else 0,
             1 if (enabled or night_resume) else 0),
        )
        conn.commit()


def _enable_test_session(monkeypatch, tmp_path) -> None:
    _seed_db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        analyze, "get_auto_scan_glm_quota_state",
        lambda *args, **kwargs: {"allowed": True, "used": 0, "remaining": 1000},
    )
    monkeypatch.setattr(key_store, "get_api_keys", lambda *args, **kwargs: ("key", "secret"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *args, **kwargs: True)
    analyze.set_auto_scan_market_enabled(
        9, 9, "futures", True, "BTCUSDT,ETHUSDT",
        qty="5", leverage=10, tp1_share=0.8,
    )


def test_normal_session_partial_off_keeps_remaining_agent_running(monkeypatch, tmp_path):
    _enable_test_session(monkeypatch, tmp_path)
    _set_session_flags(enabled=True, night_resume=False)

    result = m._update_market_agent_selection(9, "futures", ["BTCUSDT"])

    cfg = analyze.get_auto_scan_market_settings(9, "futures")
    agents = m._read_agent_plans(9, "futures", cfg)
    assert result["enabled"] is True
    assert cfg["enabled"] is True
    assert cfg["night_resume"] is False
    assert cfg["symbol"] == "BTCUSDT"
    assert _configured_states(agents) == ["Đang quét", "Nghỉ ngơi"]


def test_normal_session_all_off_goes_unemployed_and_can_reenable(monkeypatch, tmp_path):
    _enable_test_session(monkeypatch, tmp_path)
    _set_session_flags(enabled=True, night_resume=False)

    off = m._update_market_agent_selection(9, "futures", [])
    cfg = analyze.get_auto_scan_market_settings(9, "futures")
    agents = m._read_agent_plans(9, "futures", cfg)
    assert off["enabled"] is False
    assert cfg["enabled"] is False
    assert _configured_states(agents) == ["Nghỉ ngơi", "Nghỉ ngơi"]

    on = m._update_market_agent_selection(9, "futures", ["ETHUSDT"])
    cfg = analyze.get_auto_scan_market_settings(9, "futures")
    agents = m._read_agent_plans(9, "futures", cfg)
    assert on["enabled"] is True
    assert cfg["enabled"] is True
    assert cfg["symbol"] == "ETHUSDT"
    assert _configured_states(agents) == ["Nghỉ ngơi", "Đang quét"]


def _insert_plan(user_id, symbol, market, plan_id, intent, order_status, entry,
                 direction="LONG", closed=False, agent=None, tp1_share=None,
                 qty=None, leverage=None):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_price,closed_at,agent,tp1_share,qty,leverage) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, symbol, market, direction, "2026-11-01T00:00:00+00:00",
             plan_id, intent, order_status, entry,
             "2026-11-01T01:00:00+00:00" if closed else None,
             agent, tp1_share, qty, leverage),
        )
        conn.commit()


def test_newer_terminal_row_does_not_hide_older_live_plan(monkeypatch, tmp_path):
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-1", "placed", "NEW", 100.0)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-2", "closed", "FILLED", 200.0,
                 closed=True)
    agents = m._read_agent_plans(9, "futures", cfg)
    mimi = next(agent for agent in agents if agent["name"] == "ToTo")
    assert mimi["has_plan"] is True
    assert mimi["plan_id"] == "futu-btc-1"
    assert mimi["entry"] == "100"


def test_partial_entry_fill_already_shows_tracking(monkeypatch, tmp_path):
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-1", "placed", "NEW", 100.0)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET entry_filled=1, executed_qty=0.01 "
            "WHERE plan_id='futu-btc-1'")
        conn.commit()
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args: 0.0)
    agents = m._read_agent_plans(9, "futures", cfg)
    mimi = next(agent for agent in agents if agent["name"] == "ToTo")
    assert mimi["state"] == "Long"
    assert mimi["entry_status"] == "Đã khớp"


def test_last_price_uses_the_plans_own_market(monkeypatch):
    calls = []

    def fake_public_get(base, path, params):
        calls.append((base, path, params.get("symbol")))
        return {"price": "123.45"}

    monkeypatch.setattr(binance_executor, "public_get", fake_public_get)
    assert m._read_last_price("futures", "btcusdt") == pytest.approx(123.45)
    assert calls[-1] == (
        binance_executor.FUTURES_API_BASE, "/fapi/v1/ticker/price", "BTCUSDT")
    assert m._read_last_price("spot", "btcusdt") == pytest.approx(123.45)
    assert calls[-1] == (
        binance_executor.SPOT_API_BASE, "/api/v3/ticker/price", "BTCUSDT")
    assert m._read_last_price("unknown", "BTCUSDT") is None


def test_plan_exposes_price_symbol_for_the_tab(monkeypatch, tmp_path):
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-1", "placed", "NEW", 100.0)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET exchange_symbol='BTCUSDT' "
            "WHERE plan_id='futu-btc-1'")
        conn.commit()
    agents = m._read_agent_plans(9, "futures", cfg)
    mimi = next(agent for agent in agents if agent["name"] == "ToTo")
    assert mimi["price_symbol"] == "BTCUSDT"


def test_detail_statuses_after_tp1_partial(monkeypatch, tmp_path):
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-1", "protected", "FILLED", 100.0)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET entry_filled=1, tp1_filled=1, "
            "sl=90, tp1=110, tp2=120 WHERE plan_id='futu-btc-1'")
        conn.commit()
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args: 10.0)
    agents = m._read_agent_plans(9, "futures", cfg)
    mimi = next(agent for agent in agents if agent["name"] == "ToTo")
    assert mimi["entry_status"] == "Đã khớp"
    assert mimi["sl_status"] == "Chưa khớp"
    assert mimi["tp1_status"] == "Đã khớp"
    assert mimi["tp2_status"] == "Chưa khớp"
    assert mimi["pnl"] == "+10.00 USDT"


def test_spot_plan_shows_realized_pnl(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    analyze.set_miniapp_agent_settings(9, "spot", "MiMi", "BTCUSDT", "5", 0, 0.8)
    _insert_plan(9, "BTCUSDT", "spot", "spot-btc-1", "protected", "FILLED", 100.0,
                 direction="BUY")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET entry_filled=1, realized_pnl=5.0 "
            "WHERE plan_id='spot-btc-1'")
        conn.commit()
    cfg = {"enabled": True, "night_resume": False, "symbol": "BTCUSDT", "chat_id": 9}
    agents = m._read_agent_plans(9, "spot", cfg)
    mimi = next(agent for agent in agents if agent["name"] == "MiMi")
    # Spot rows are stored as BUY but the UI vocabulary is Long/Short.
    assert mimi["state"] == "Long"
    assert mimi["pnl"] == "+5.00 USDT"


def test_agent_last_scan_is_model_result_time(monkeypatch, tmp_path):
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    monkeypatch.setattr(evaluation_store, "DB_PATH", analyze.DB_PATH)
    monkeypatch.setattr(evaluation_store, "EVALUATION_ENABLED", True)
    evaluation_store.init_evaluation_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        for created_at in ("2026-11-03T08:08:00+00:00",
                           "2026-11-03T08:23:00+00:00"):
            conn.execute(
                "INSERT INTO evaluation_cases"
                "(created_at,user_id,chat_id,source,symbol,mode,pipeline_phase,"
                "final_result,tracking_status,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (created_at, 9, 9, "autoscan", "BTCUSDT", "futures",
                 "PLANNER_NO_TRADE", "NO_TRADE", "OPEN", created_at),
            )
        conn.commit()
    agents = m._read_agent_plans(9, "futures", cfg)
    mimi = next(agent for agent in agents if agent["name"] == "ToTo")
    lulu = next(agent for agent in agents if agent["name"] == "NiNi")
    assert mimi["last_scan_at"] == "2026-11-03T08:23:00+00:00"
    assert lulu["last_scan_at"] is None


def test_config_change_while_plan_active_applies_to_next_plan(monkeypatch, tmp_path):
    """A running order keeps its old snapshot; every new setting only applies to the next plan."""
    _seed_db(monkeypatch, tmp_path)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-1", "placed", "NEW", 100.0,
                 agent="ToTo", tp1_share=0.8, qty="5", leverage=20)
    monkeypatch.setattr(m, "_read_api_permissions", lambda uid: {"futures": True, "spot": True})
    monkeypatch.setattr(analyze, "check_binance_symbol", lambda raw, mkt: (True, "SOLUSDT"))
    monkeypatch.setattr(analyze, "auto_scan_min_order_infos",
                        lambda symbol, mkt, leverage=0: [{"usdt_min": 1.0}])
    monkeypatch.setattr(analyze, "get_auto_scan_market_settings",
                        lambda uid, mkt: {"symbol": "BTCUSDT", "chat_id": 9, "enabled": True})
    # No stored key in this test → the balance pre-check is skipped, not crashed.
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: None)

    error, payload = m._save_agent_settings(9, {
        "market": "futures", "agent": "ToTo", "symbol": "SOLUSDT",
        "leverage": 5, "qty": "9", "tp1_percent": 60,
    })
    assert error is None, error
    assert payload["applies_to"] == "next_plan"
    assert payload["active_plan"]["symbol"] == "BTCUSDT"
    assert payload["active_plan"]["tp1_share"] == pytest.approx(0.8)
    assert "lệnh tiếp theo" in payload["notice"]

    # The running plan is not modified in any of its parameters.
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT symbol, agent, tp1_share, qty, leverage "
            "FROM auto_scan_signals WHERE plan_id='futu-btc-1'").fetchone()
    assert row[0] == "BTCUSDT" and row[1] == "ToTo"
    assert row[2] == pytest.approx(0.8)
    assert row[3] == "5" and row[4] == 20

    # The next plan uses the new settings.
    next_cfg = analyze._auto_scan_order_cfg(9, "futures", "SOLUSDT")
    assert next_cfg["agent"] == "ToTo"
    assert next_cfg["qty"] == "9" and next_cfg["leverage"] == 5
    assert next_cfg["tp1_share"] == pytest.approx(0.6)
    assert analyze._auto_scan_agent_has_active_plan(9, "futures", "ToTo") is True

    # The UI still shows the old plan (old coin) on agent ToTo even though the config changed coin.
    agents = m._read_agent_plans(9, "futures",
                                 {"enabled": True, "symbol": "SOLUSDT", "chat_id": 9})
    mimi = next(agent for agent in agents if agent["name"] == "ToTo")
    assert mimi["symbol"] == "SOLUSDT"
    assert mimi["plan_symbol"] == "BTCUSDT"
    assert mimi["has_plan"] is True


def test_agent_with_active_plan_cannot_open_new_symbol(monkeypatch, tmp_path):
    """Changing the coin while the old plan is still open: no extra plan may be opened on the new coin."""
    import asyncio

    _seed_db(monkeypatch, tmp_path)
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "SOLUSDT", "5", 20, 0.8)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-1", "placed", "NEW", 100.0,
                 agent="ToTo", tp1_share=0.8, qty="5", leverage=20)
    plan = {"quyet_dinh": "LONG", "entry_thap": 2690.0, "entry_cao": 2710.0,
            "sl": 2600.0, "tp1": 2750.0}

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=9, mode="futures", symbol="SOLUSDT", direction="LONG",
        plan=plan, plan_id="futu-sol-9-2", current_price=2700.0))

    assert info["status"] == "aborted", info
    assert "đang có plan" in block
    with sqlite3.connect(analyze.DB_PATH) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM auto_scan_signals WHERE plan_id='futu-sol-9-2'").fetchone()[0]
    assert count == 0


def test_agent_config_complete_requires_all_fields():
    assert not m._agent_config_complete(None, "futures")
    base = {"symbol": "BTCUSDT", "qty": "5", "leverage": 20, "tp1_share": 0.8}
    assert m._agent_config_complete(base, "futures")
    # The TP1 ratio is no longer a user setting (the model picks the exit leg per plan), so a
    # missing/NULL value must NOT make the agent look unconfigured.
    assert m._agent_config_complete({**base, "tp1_share": None}, "futures")
    assert not m._agent_config_complete({**base, "leverage": 0}, "futures")
    assert not m._agent_config_complete({**base, "qty": ""}, "futures")
    assert not m._agent_config_complete({**base, "symbol": ""}, "futures")
    assert m._agent_config_complete({**base, "leverage": 0}, "spot")


def test_saving_one_agent_never_changes_another(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols",
               return_value=frozenset({"BTCUSDT", "ETHUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 3.0}]), \
         patch("credentials.key_store.get_api_keys", return_value=None):
        error, result = m._save_agent_settings(9, {
            "market": "futures", "agent": "ToTo", "symbol": "BTC",
            "leverage": "12", "qty": "7", "tp1_percent": "70",
        })
    assert error is None and result is not None
    configs = analyze.get_miniapp_agent_configs(9, "futures")
    assert configs["ToTo"]["qty"] == "7"
    assert configs["ToTo"]["leverage"] == 12
    assert configs["ToTo"]["tp1_share"] == 0.7
    assert configs["NiNi"]["qty"] == "1"
    assert configs["NiNi"]["leverage"] == 10
    assert configs["NiNi"]["tp1_share"] == 0.6


def test_pnl_detail_period_metrics(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    _insert_plan(9, "BTCUSDT", "futures", "pnl-detail-win", "closed", "FILLED",
                 100.0, closed=True)
    _insert_plan(9, "BTCUSDT", "futures", "pnl-detail-loss", "closed", "FILLED",
                 100.0, closed=True)
    now = datetime.now(timezone.utc)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET closed_at=?, realized_pnl=10, "
            "entry_commission=0.5 WHERE plan_id='pnl-detail-win'",
            ((now - timedelta(days=2)).isoformat(),))
        conn.execute(
            "UPDATE auto_scan_signals SET closed_at=?, realized_pnl=-4, "
            "entry_commission=0.2 WHERE plan_id='pnl-detail-loss'",
            ((now - timedelta(days=1)).isoformat(),))
        conn.commit()

    detail = m._read_pnl_detail(9, "futures", 1000.0)

    assert detail["7d"]["pnl"] == pytest.approx(5.3)
    assert detail["7d"]["trades"] == 2
    assert detail["7d"]["win_rate"] == pytest.approx(50.0)
    assert detail["7d"]["drawdown_pct"] == pytest.approx(-0.42, abs=0.01)
    assert detail["all"]["pnl"] == pytest.approx(5.3)
    assert len(detail["7d"]["series"]) == 7
    current_year = datetime.now(timezone(timedelta(hours=7))).year
    assert [point["year"] for point in detail["all"]["points"]] == list(range(2026, current_year + 1))
    assert all(point["value"] == pytest.approx(5.3) for point in detail["all"]["points"])
    assert all(point["pnl"] == 0 for point in detail["all"]["points"][1:])
    assert sorted(point["pnl"] for point in detail["7d"]["points"] if point["pnl"]) == pytest.approx([-4.2, 9.5])
    assert len([point for point in detail["7d"]["points"] if point["pnl"] == 0]) == 5
    assert detail["7d"]["points"][-1]["value"] == pytest.approx(5.3)


def test_pnl_detail_today_points_follow_close_day_and_trade_sequence(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    _insert_plan(9, "BTCUSDT", "futures", "pnl-today-loss", "closed", "FILLED",
                 100.0, direction="LONG", closed=True)
    _insert_plan(9, "BTCUSDT", "futures", "pnl-today-win", "closed", "FILLED",
                 100.0, direction="SHORT", closed=True)
    now = datetime.now(timezone.utc)
    # "Today" is computed in VN time: anchor the loss/win to EXACTLY today (VN time) so
    # the test does not break when it runs close to midnight (20 minutes ago may be yesterday).
    vn = ZoneInfo("Asia/Ho_Chi_Minh")
    now_vn = now.astimezone(vn)
    day_start = now_vn.replace(hour=0, minute=0, second=0, microsecond=0)
    if now_vn - day_start < timedelta(seconds=4):
        now_vn = day_start + timedelta(seconds=4)
    loss_at = (day_start + (now_vn - day_start) / 2).astimezone(timezone.utc)
    win_at = now_vn.astimezone(timezone.utc)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET closed_at=?, realized_pnl=-10, "
            "entry_commission=0, entry_price=100, sl=90, tp1=110, tp2=120 "
            "WHERE plan_id='pnl-today-loss'",
            (loss_at.isoformat(),))
        conn.execute(
            "UPDATE auto_scan_signals SET closed_at=?, realized_pnl=20, "
            "entry_commission=0, entry_price=200, sl=190, tp1=210, tp2=220 "
            "WHERE plan_id='pnl-today-win'",
            (win_at.isoformat(),))
        conn.commit()

    detail = m._read_pnl_detail(9, "futures", 1000.0)
    today = detail["today"]

    assert today["pnl"] == pytest.approx(10.0)
    assert today["trades"] == 2
    assert [point["value"] for point in today["points"]] == pytest.approx([0.0, -10.0, 10.0])
    assert today["points"][1]["trades"][0]["direction"] == "LONG"
    assert today["points"][2]["trades"][0]["direction"] == "SHORT"
    assert len(detail["7d"]["points"]) == 7
    assert detail["7d"]["points"][-1]["value"] == pytest.approx(10.0)


def test_pnl_detail_computes_leverage_long_short_rr_and_volume(monkeypatch, tmp_path):
    """Performance metrics: avg_leverage, long_pct/short_pct, avg_rr, avg_volume across periods."""
    _seed_db(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    # 2 LONG, 1 SHORT; leverages x20, x30, x40; capital 50, 100, 150 USDT (notional = C * L);
    # R/R = 2.0, 3.0, 1.0 → avg_rr = 2.0, avg_volume = 100.0, long_pct = 66.67, short_pct = 33.33.
    trades = (
        ("avg-t1", "LONG", 20, 1.0, 100.0, 95.0, 110.0, None, "1000"),
        ("avg-t2", "LONG", 30, 0.0, 100.0, 95.0, 105.0, 115.0, "3000"),
        ("avg-t3", "SHORT", 40, 1.0, 100.0, 105.0, 95.0, None, "6000"),
    )
    for plan_id, direction, leverage, share, entry_px, sl_px, tp1_px, tp2_px, notional in trades:
        _insert_plan(9, "BTCUSDT", "futures", plan_id, "closed", "FILLED", entry_px,
                     closed=True, leverage=leverage, tp1_share=share)
        with sqlite3.connect(analyze.DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET closed_at=?, realized_pnl=1, direction=?, "
                "sl=?, tp1=?, tp2=?, qty=? WHERE plan_id=?",
                (now.isoformat(), direction, sl_px, tp1_px, tp2_px, notional, plan_id),
            )
            conn.commit()

    detail = m._read_pnl_detail(9, "futures", 1000.0)

    for period in ("today", "7d", "30d", "all"):
        assert detail[period]["trades"] == 3
        assert detail[period]["avg_leverage"] == pytest.approx(30)
        assert detail[period]["long_pct"] == pytest.approx(66.67)
        assert detail[period]["short_pct"] == pytest.approx(33.33)
        assert detail[period]["avg_rr"] == pytest.approx(2.0)
        assert detail[period]["avg_volume"] == pytest.approx(100.0)


def test_pnl_detail_averages_skip_trades_without_the_value(monkeypatch, tmp_path):
    """A trade with an unknown leverage/R:R/volume is skipped, never averaged as 0."""
    _seed_db(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    _insert_plan(9, "BTCUSDT", "futures", "avg-known-1", "closed", "FILLED", 100.0,
                 closed=True, leverage=20, tp1_share=1.0)
    _insert_plan(9, "BTCUSDT", "futures", "avg-known-2", "closed", "FILLED", 100.0,
                 closed=True, leverage=40, tp1_share=1.0)
    # Legacy row: plan written before the columns existed → leverage/sl/tp1/qty stay NULL.
    _insert_plan(9, "BTCUSDT", "futures", "avg-unknown", "closed", "FILLED", 100.0,
                 closed=True)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        for plan_id in ("avg-known-1", "avg-known-2", "avg-unknown"):
            conn.execute(
                "UPDATE auto_scan_signals SET closed_at=?, realized_pnl=1 "
                "WHERE plan_id=?", (now.isoformat(), plan_id))
        conn.execute(
            "UPDATE auto_scan_signals SET sl=95, tp1=110, qty='2000' WHERE plan_id='avg-known-1'")
        conn.execute(
            "UPDATE auto_scan_signals SET sl=90, tp1=130, qty='8000' WHERE plan_id='avg-known-2'")
        conn.execute(
            "UPDATE auto_scan_signals SET sl=NULL, tp1=NULL, tp2=NULL, qty=NULL WHERE plan_id='avg-unknown'")
        conn.commit()

    today = m._read_pnl_detail(9, "futures", 1000.0)["today"]

    assert today["trades"] == 3
    assert today["avg_leverage"] == pytest.approx(30)
    assert today["avg_rr"] == pytest.approx(2.5)
    assert today["avg_volume"] == pytest.approx(150.0)


def test_pnl_detail_spot_period_has_no_leverage_or_long_short(monkeypatch, tmp_path):
    """Spot is unleveraged and BUY-only: `avg_leverage` and `long_pct`/`short_pct` are None."""
    _seed_db(monkeypatch, tmp_path)
    _insert_plan(9, "BTCUSDT", "spot", "spot-avg-1", "closed", "FILLED", 100.0,
                 closed=True, leverage=0, tp1_share=1.0)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET closed_at=?, realized_pnl=2, sl=95, tp1=110, qty='80' "
            "WHERE plan_id='spot-avg-1'", (datetime.now(timezone.utc).isoformat(),))
        conn.commit()

    detail = m._read_pnl_detail(9, "spot", 1000.0)

    assert detail["today"]["trades"] == 1
    for period in ("today", "7d", "30d", "all"):
        assert detail[period]["avg_leverage"] is None
        assert detail[period]["long_pct"] is None
        assert detail[period]["short_pct"] is None
    assert detail["today"]["avg_rr"] == pytest.approx(2.0)
    assert detail["today"]["avg_volume"] == pytest.approx(80.0)


def test_pnl_detail_empty_period_averages_are_none(monkeypatch, tmp_path):
    """No closed trade in the period → all metric boxes fall back to their "-" empty state."""
    _seed_db(monkeypatch, tmp_path)

    detail = m._read_pnl_detail(9, "futures", 1000.0)

    for period in ("today", "7d", "30d", "all"):
        assert detail[period]["trades"] == 0
        assert detail[period]["avg_leverage"] is None
        assert detail[period]["long_pct"] is None
        assert detail[period]["short_pct"] is None
        assert detail[period]["avg_rr"] is None
        assert detail[period]["avg_volume"] is None


def test_agent_pnl_live_includes_unrealized_futures(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-pnl", "placed", "NEW", 100.0,
                 agent="ToTo")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET entry_filled=1, executed_qty=0.01, "
            "realized_pnl=5.0, entry_commission=0.2 WHERE plan_id='futu-btc-pnl'")
        conn.commit()
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args: 3.0)
    monkeypatch.setattr(m, "_read_last_price", lambda *args: 100.0)

    payload = m._read_agent_pnl(
        9, "futures", "BTCUSDT", "BTCUSDT", "LONG", "futu-btc-pnl")

    assert payload["pnl"] == "+7.80 USDT"
    assert payload["pnl_class"] == "pnl-positive"
    assert payload["price"] == 100.0


def test_agent_pnl_is_dash_before_entry_fill(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-wait", "placed", "NEW", 100.0,
                 agent="ToTo")
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args: 999.0)
    monkeypatch.setattr(m, "_read_last_price", lambda *args: 100.0)

    payload = m._read_agent_pnl(
        9, "futures", "BTCUSDT", "BTCUSDT", "LONG", "futu-btc-wait")

    assert payload["pnl"] == "-"
    assert payload["pnl_class"] == ""


def test_lifetime_and_series_pnl_count_entry_fee_once(monkeypatch, tmp_path):
    """realized_pnl is already net of the exit fee; subtract only entry fee."""
    db = str(tmp_path / "pnl.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,realized_pnl,"
            "realized_commission,entry_commission,closed_at,updated_at) "
            "VALUES(7,'ETHUSDT','futures','LONG','2026-10-01T00:00:00+00:00',"
            "'futu-7-1',10.0,0.5,0.2,'2026-10-01T01:00:00+00:00',"
            "'2026-10-01T01:00:00+00:00')"
        )
        conn.commit()

    assert m._read_lifetime_pnl(7, "futures") == pytest.approx(9.8)
    series = m._read_pnl_series(7, "futures")
    assert sum(item["value"] for item in series) == pytest.approx(9.8)


def test_lifetime_pnl_includes_funding_income(monkeypatch, tmp_path):
    db = str(tmp_path / "pnl_funding.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,"
            "realized_pnl,entry_commission,closed_at,updated_at) "
            "VALUES(7,'ETHUSDT','futures','LONG','2026-11-01T00:00:00+00:00',"
            "'futu-7-1','closed',10.0,0.2,'2026-11-01T01:00:00+00:00',"
            "'2026-11-01T01:00:00+00:00')")
        conn.execute(
            "INSERT INTO auto_scan_session_income"
            "(session_id,user_id,symbol,income_type,tran_id,income,asset,income_time) "
            "VALUES(1,7,'ETHUSDT','FUNDING_FEE','t1',1.5,'USDT',1761958800000)")
        conn.commit()
    assert m._read_lifetime_pnl(7, "futures") == pytest.approx(11.3)


def test_lifetime_pnl_is_all_time_not_limited_to_recent_days(monkeypatch, tmp_path):
    db = str(tmp_path / "pnl_all_time.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    rows = [("2026-01-01", 10.0), ("2026-05-01", 20.0), ("2026-10-01", 30.0)]
    with sqlite3.connect(db) as conn:
        for index, (day, pnl) in enumerate(rows):
            conn.execute(
                "INSERT INTO auto_scan_signals"
                "(user_id,symbol,mode,direction,sent_at,plan_id,session_id,"
                "realized_pnl,closed_at,updated_at) "
                "VALUES(7,'ETHUSDT','futures','LONG',?,?,?,?,?,?)",
                (f"{day}T00:00:00+00:00", f"futu-7-{index}", index + 1,
                 pnl, f"{day}T01:00:00+00:00", f"{day}T01:00:00+00:00"),
            )
        conn.commit()
    assert m._read_lifetime_pnl(7, "futures") == pytest.approx(60.0)


def _payload(**overrides):
    payload = {
        "market": "futures",
        "agent": "ToTo",
        "symbol": "BTC",
        "leverage": "20",
        "qty": "10",
        "tp1_percent": "80",
    }
    payload.update(overrides)
    return payload


def _run(payload, *, symbol_ok=True, available=True):
    saved = []

    def record(user_id, market, symbols, qty, leverage, share, chat_id, **kwargs):
        saved.append({
            "user_id": user_id, "market": market, "symbols": symbols,
            "qty": qty, "leverage": leverage, "share": share, "chat_id": chat_id,
            "update_sizing": kwargs.get("update_sizing", True),
        })
        return {}

    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol",
               return_value=(symbol_ok, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols",
               return_value=frozenset({"BTCUSDT"}) if available else None), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "ETHUSDT,BNBUSDT", "chat_id": 7}), \
         patch("core.analyze.get_miniapp_agent_symbols",
               return_value={"ToTo": "ETHUSDT", "LuLu": "BNBUSDT"}), \
         patch("credentials.key_store.get_api_keys", return_value=None), \
         patch("core.analyze.set_miniapp_agent_settings") as set_symbol, \
         patch("core.analyze.save_auto_scan_market_config",
               side_effect=record) as save:
        error, result = m._save_agent_settings(42, payload)
    return error, result, saved, set_symbol, save


def test_agent_defaults_removed_toto_and_koko():
    assert [name for name, _ in m.AGENT_DEFAULTS["futures"]] == [
        "ToTo", "BoBo", "NiNi", "BeBe", "ZoZo"]
    assert [name for name, _ in m.AGENT_DEFAULTS["spot"]] == [
        "MiMi", "KiKi", "LuLu", "NaNa", "CoCo"]
    # No two agents inside one tab may share a coin.
    for market in ("futures", "spot"):
        defaults = [default for _, default in m.AGENT_DEFAULTS[market]]
        assert len(defaults) == len(set(defaults)), market


def test_saving_requires_trade_permission_for_that_market():
    with patch("api.server._read_api_permissions",
               return_value={"futures": False, "spot": True}), \
         patch("api.server._local_key_state", return_value="ok"):
        error, result = m._save_agent_settings(42, _payload())
    assert result is None
    assert "chưa bật quyền giao dịch Futures" in error


def test_saving_without_any_key_says_so():
    """No key must report 'add a key', not wrongly blame 'permission not enabled'."""
    with patch("api.server._read_api_permissions",
               return_value={"futures": False, "spot": False}), \
         patch("api.server._local_key_state", return_value="none"):
        error, result = m._save_agent_settings(42, _payload())
    assert result is None
    assert "Chưa có API key" in error
    assert "chưa bật quyền" not in error


def test_duplicate_coin_within_same_tab_is_rejected():
    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols",
               return_value=frozenset({"BTCUSDT", "ETHUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings", return_value={}), \
         patch("core.analyze.get_miniapp_agent_symbols",
               return_value={"BoBo": "BTCUSDT"}), \
         patch("core.analyze.set_miniapp_agent_settings") as setter, \
         patch("core.analyze.save_auto_scan_market_config"):
        error, result = m._save_agent_settings(42, _payload(symbol="BTC"))
    assert result is None
    assert "đã được agent BoBo" in error
    setter.assert_not_called()


def test_stale_legacy_agent_row_does_not_block_a_roster_coin():
    """A futures/LuLu row left by an old roster must not stop BoBo taking ETH.

    The duplicate check only considers agents that exist in the current tab;
    otherwise a long-gone agent silently freezes a coin for everyone.
    """
    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "ETHUSDT")), \
         patch("core.analyze.get_binance_symbols",
               return_value=frozenset({"BTCUSDT", "ETHUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings", return_value={}), \
         patch("core.analyze.get_miniapp_agent_symbols",
               return_value={"LuLu": "ETHUSDT", "ToTo": "BTCUSDT"}), \
         patch("credentials.key_store.get_api_keys", return_value=None), \
         patch("core.analyze.set_miniapp_agent_settings") as setter, \
         patch("core.analyze.save_auto_scan_market_config"):
        error, result = m._save_agent_settings(
            42, _payload(agent="BoBo", symbol="ETH"))
    assert error is None, error
    assert result is not None
    setter.assert_called_once()


def test_agent_order_cfg_uses_only_its_own_agent_sizing(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    btc = analyze._auto_scan_order_cfg(9, "futures", "BTCUSDT")
    eth = analyze._auto_scan_order_cfg(9, "futures", "ETHUSDT")
    assert (btc["qty"], btc["leverage"], btc["tp1_share"]) == ("5", 20, 0.8)
    assert (eth["qty"], eth["leverage"], eth["tp1_share"]) == ("1", 10, 0.6)


def test_duplicate_symbol_is_rejected_by_db_trigger(monkeypatch, tmp_path):
    _seed_db(monkeypatch, tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        analyze.set_miniapp_agent_settings(
            9, "futures", "NiNi", "BTCUSDT", "2", 5, 0.5)
    configs = analyze.get_miniapp_agent_configs(9, "futures")
    assert configs["ToTo"]["symbol"] == "BTCUSDT"
    assert configs["NiNi"]["symbol"] == "ETHUSDT"
    assert configs["NiNi"]["qty"] == "1"


def test_ambiguous_agent_mapping_never_uses_another_agents_sizing():
    configs = {
        "ToTo": {"agent": "ToTo", "symbol": "BTCUSDT", "qty": "5",
                 "leverage": 20, "tp1_share": 0.8},
        "LuLu": {"agent": "LuLu", "symbol": "BTCUSDT", "qty": "1",
                 "leverage": 10, "tp1_share": 0.6},
    }
    with patch("core.analyze.read_miniapp_agent_configs", return_value=configs), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"qty": "99", "leverage": 30, "tp1_share": 0.9}):
        cfg = analyze._auto_scan_order_cfg(9, "futures", "BTCUSDT")
    assert cfg["qty"] == ""
    assert cfg["leverage"] == 0
    assert cfg["agent_config_ambiguous"] is True


def test_unmapped_symbol_does_not_borrow_session_sizing():
    configs = {
        "ToTo": {"agent": "ToTo", "symbol": "BTCUSDT", "qty": "5",
                 "leverage": 20, "tp1_share": 0.8},
    }
    with patch("core.analyze.read_miniapp_agent_configs", return_value=configs), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"qty": "99", "leverage": 30, "tp1_share": 0.9}):
        cfg = analyze._auto_scan_order_cfg(9, "futures", "ETHUSDT")
    assert cfg["qty"] == ""
    assert cfg["leverage"] == 0
    assert cfg["agent_config_missing"] is True


def test_race_duplicate_from_db_returns_friendly_error():
    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "ETHUSDT", "chat_id": 7}), \
         patch("core.analyze.get_miniapp_agent_symbols", return_value={}), \
         patch("credentials.key_store.get_api_keys", return_value=None), \
         patch("core.analyze.set_miniapp_agent_settings",
               side_effect=sqlite3.IntegrityError("agent_symbol_already_assigned")), \
         patch("core.analyze.save_auto_scan_market_config") as save:
        error, result = m._save_agent_settings(42, _payload())
    assert result is None
    assert "vừa được agent khác" in error
    save.assert_not_called()


def test_valid_futures_settings_are_saved():
    error, result, saved, set_symbol, save = _run(_payload())
    assert error is None
    assert result["symbol"] == "BTCUSDT"
    assert result["qty"] == "10"
    assert result["leverage"] == 20
    set_symbol.assert_called_once_with(
        42, "futures", "ToTo", "BTCUSDT", "10", 20, 0.8)
    save.assert_called_once()
    assert saved[0]["leverage"] == 20
    assert saved[0]["share"] == 0.8
    assert saved[0]["update_sizing"] is False
    assert saved[0]["symbols"] == ["BNBUSDT", "BTCUSDT"]


def test_saving_without_tp1_percent_defaults_to_the_full_tp1_leg():
    """The Mini App no longer sends `tp1_percent` (the model picks the exit leg per plan), so the
    server must fall back to 100 % TP1 instead of refusing the save."""
    payload = _payload()
    payload.pop("tp1_percent")
    error, result, saved, set_symbol, save = _run(payload)
    assert error is None, error
    assert result["symbol"] == "BTCUSDT"
    set_symbol.assert_called_once_with(
        42, "futures", "ToTo", "BTCUSDT", "10", 20, 1.0)
    assert saved[0]["share"] == 1.0


def test_saving_off_agent_does_not_enable_it_in_running_session():
    saved = []

    def record(user_id, market, symbols, qty, leverage, share, chat_id, **kwargs):
        saved.append(symbols)
        return {}

    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "ETHUSDT", "chat_id": 7}), \
         patch("core.analyze.get_miniapp_agent_symbols",
               return_value={"ToTo": "BTCUSDT", "LuLu": "ETHUSDT"}), \
         patch("credentials.key_store.get_api_keys", return_value=None), \
         patch("core.analyze.set_miniapp_agent_settings"), \
         patch("core.analyze.save_auto_scan_market_config", side_effect=record):
        error, result = m._save_agent_settings(42, _payload(symbol="BTC"))
    assert error is None
    assert result["symbol"] == "BTCUSDT"
    assert saved == [["ETHUSDT"]]


def test_leverage_out_of_range_is_rejected():
    for blocked in ("0", "51", "2.5", ""):
        error, result, saved, set_symbol, save = _run(_payload(leverage=blocked))
        assert result is None
        assert "Đòn bẩy" in error
        set_symbol.assert_not_called()
        save.assert_not_called()
        assert saved == []


def test_leverage_up_to_50_is_accepted():
    error, result, saved, set_symbol, save = _run(_payload(leverage="50"))
    assert error is None, error
    assert result is not None
    assert save.called


def test_qty_below_binance_minimum_is_rejected():
    error, result, saved, set_symbol, save = _run(_payload(qty="1"))
    assert result is None
    assert "tối thiểu" in error
    set_symbol.assert_not_called()
    save.assert_not_called()


def test_tp_share_outside_0_100_is_rejected():
    for blocked in ("-1", "101", "abc"):
        error, result, saved, set_symbol, save = _run(_payload(tp1_percent=blocked))
        assert result is None
        assert "Tỷ lệ chốt lời" in error
        save.assert_not_called()


def test_tp_share_zero_and_partial_are_accepted():
    for accepted in ("0", "49"):
        error, result, saved, set_symbol, save = _run(_payload(tp1_percent=accepted))
        assert error is None, error
        assert result is not None
        assert save.called


def test_invalid_coin_is_rejected():
    error, result, saved, set_symbol, save = _run(
        _payload(symbol="NOTACOIN"), symbol_ok=False)
    assert result is None
    assert "không phải cặp USDT hợp lệ" in error
    set_symbol.assert_not_called()
    save.assert_not_called()


def test_spot_ignores_leverage_and_saves_zero():
    error, result, saved, set_symbol, save = _run(
        _payload(market="spot", agent="MiMi", leverage="99"))
    assert error is None
    assert result["leverage"] == 0
    assert saved[0]["leverage"] == 0


def test_agent_defaults_follow_the_same_coin_order_in_both_tabs():
    """BTC, ETH, BNB, XRP, SOL — identical order for Futures and Spot."""
    expected = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "SOLUSDT"]
    for market in ("futures", "spot"):
        assert [symbol for _, symbol in m.AGENT_DEFAULTS[market]] == expected


def test_lowering_agent_count_drops_locked_agent_configs(monkeypatch, tmp_path):
    """Agents past the admin limit fall back to the tab defaults."""
    cfg = _seed_db(monkeypatch, tmp_path)
    # Start from a clean roster: the seed already owns BTC and ETH.
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    for name, symbol in m.AGENT_DEFAULTS["futures"]:
        analyze.set_miniapp_agent_settings(9, "futures", name, symbol, "7", 15, 0.5)
    assert set(analyze.get_miniapp_agent_configs(9, "futures")) == {
        "ToTo", "BoBo", "NiNi", "BeBe", "ZoZo"}

    m._reset_locked_agent_configs(2)

    kept = analyze.get_miniapp_agent_configs(9, "futures")
    assert set(kept) == {"ToTo", "BoBo"}
    assert kept["ToTo"]["qty"] == "7"

    # A locked agent now has no row: qty 0, leverage x1, TP1 0% and its own coin.
    agents = m._read_agent_plans(9, "futures", {**cfg, "enabled": True,
                                                "night_resume": False})
    nini = next(agent for agent in agents if agent["name"] == "NiNi")
    assert nini["has_config"] is False
    assert nini["configured"] is False
    assert nini["symbol"] == "BNBUSDT"
    assert nini["qty"] == ""
    assert nini["leverage"] == 0
    assert nini["tp1_share"] is None


def test_closed_order_holds_its_last_state_until_completed(monkeypatch, tmp_path):
    """Status 0 = not finished yet: the agent keeps Long instead of Scanning.

    That invisible step is what stops an order from snapping back to the
    searching state before its teardown is confirmed.
    """
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    # The unrealised-PNL read needs live keys; these tests only care about state.
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args: 0.0)
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_price,entry_filled,agent,completed,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (9, "BTCUSDT", "futures", "LONG", "2026-11-01T00:00:00+00:00",
             "futu-btc-done", "closed", "closed", 100.0, 1, "ToTo", 0, now),
        )
        conn.commit()

    held = next(a for a in m._read_agent_plans(9, "futures", cfg)
                if a["name"] == "ToTo")
    assert held["state"] == "Long"
    assert held["has_plan"] is True

    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE auto_scan_signals SET completed=1 "
                     "WHERE plan_id='futu-btc-done'")
        conn.commit()

    done = next(a for a in m._read_agent_plans(9, "futures", cfg)
                if a["name"] == "ToTo")
    assert done["state"] == "Đang quét"
    assert done["has_plan"] is False


def test_live_order_counts_only_the_uncovered_remainder(monkeypatch, tmp_path):
    """ToTo needs160 but the exchange is holding100 → the wallet only has to cover the remaining60.

    60 (ToTo) +160 (BoBo) =220: a wallet of220 is enough, 219 blocks — dropping the live order
    entirely (0) would wrongly enable BoBo with a wallet of160.
    """
    _seed_db(monkeypatch, tmp_path)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 36, 0.8)
    analyze.set_miniapp_agent_settings(9, "futures", "BoBo", "ETHUSDT", "100", 36, 0.8)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-live", "placed", "placed",
                 100.0, agent="ToTo", leverage=36)

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))
    # The exchange is holding 100 for ToTo's BTC order (real isolatedWallet).
    monkeypatch.setattr(binance_executor, "futures_isolated_wallets",
                        lambda keys: {"BTCUSDT": 100.0})
    wallet = {"available": 160.0}

    def check_balance(base, keys, symbol, market, total, leverage=1, **kwargs):
        if total > wallet["available"]:
            raise binance_executor.ExecutorError(
                -2019, f"cần {total:.0f}, ví có {wallet['available']:.0f}")
        return {"available": wallet["available"]}

    monkeypatch.setattr(binance_executor, "verify_order_balance", check_balance)

    error = analyze._agent_enable_capital_block(9, "futures", "BTCUSDT,ETHUSDT")
    # BTC holding100/180 → 80 left; BoBo's ETH needs the full180 → total260.
    assert error is not None, "ví160 không đủ cho260 (80 + 180)"
    assert "80" in error and "260" in error

    wallet["available"] = 259.0
    error = analyze._agent_enable_capital_block(9, "futures", "BTCUSDT,ETHUSDT")
    assert error is not None
    assert "260" in error

    wallet["available"] = _demand(260.0)
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT") is None, "ví260 (đã gồm phí) vừa đủ cho260"


def test_multi_agent_capital_sums_only_the_uncovered_parts(monkeypatch, tmp_path):
    """All 5 agents: a live order only contributes the part the exchange does NOT hold.

    ToTo  BTC 100@36x holds 100/180    →  80
    BoBo  ETH 100@36x no order yet     → 180
    NiNi  BNB  50@10x holds  30/ 50    →  20
    BeBe  XRP 100@50x no order yet     → 250
    ZoZo  SOL 200@ 1x holds 200/200    →   0
    Total = 530 → a wallet of 529 blocks, 530 (+fee) lets it through.
    """
    _seed_db(monkeypatch, tmp_path)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    for name, symbol, qty, lev in (
        ("ToTo", "BTCUSDT", "100", 36),
        ("BoBo", "ETHUSDT", "100", 36),
        ("NiNi", "BNBUSDT", "50", 10),
        ("BeBe", "XRPUSDT", "100", 50),
        ("ZoZo", "SOLUSDT", "200", 1),
    ):
        analyze.set_miniapp_agent_settings(
            9, "futures", name, symbol, qty, lev, 0.5)
    # Three of them already hold an order on the exchange.
    for symbol, agent in (("BTCUSDT", "ToTo"), ("BNBUSDT", "NiNi"),
                          ("SOLUSDT", "ZoZo")):
        _insert_plan(9, symbol, "futures", f"futu-{symbol[:3]}-live",
                     "placed", "placed", 100.0, agent=agent)

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))
    # The amount the exchange actually holds for each symbol that has an order.
    monkeypatch.setattr(binance_executor, "futures_isolated_wallets",
                        lambda keys: {"BTCUSDT": 100.0, "BNBUSDT": 30.0,
                                      "SOLUSDT": 200.0})
    wallet = {"available": 530.0}

    def check_balance(base, keys, symbol, market, total, leverage=1, **kwargs):
        if total > wallet["available"] + 1e-9:
            raise binance_executor.ExecutorError(
                -2019, f"cần {total:.0f}, ví có {wallet['available']:.0f}")
        return {"available": wallet["available"]}

    monkeypatch.setattr(binance_executor, "verify_order_balance", check_balance)

    all_symbols = "BTCUSDT,ETHUSDT,BNBUSDT,XRPUSDT,SOLUSDT"
    wallet["available"] = 529.0
    error = analyze._agent_enable_capital_block(9, "futures", all_symbols)
    assert error is not None, "ví 529 không đủ cho 530"
    assert "530" in error

    wallet["available"] = _demand(530.0)
    assert analyze._agent_enable_capital_block(
        9, "futures", all_symbols) is None, "ví 530 (đã gồm phí) đủ cho 530"

    # BNB holds30/50 → 20 left; SOL is already topped up200/200 → 0.
    assert analyze._agent_enable_capital_block(
        9, "futures", "BNBUSDT,SOLUSDT") is None
    wallet["available"] = 19.0
    error = analyze._agent_enable_capital_block(9, "futures", "BNBUSDT,SOLUSDT")
    assert error is not None and "20" in error


def test_enabled_agents_reserve_capital_while_still_searching(monkeypatch, tmp_path):
    """Turning an agent on reserves capital IMMEDIATELY, even when it has no order yet.

    A180 + B240 =420 are deducted from a wallet of490 even though both 2 are Scanning → 70 spare.
    A new agent needs21 → allowed while 70 spare covers it.
    """
    _seed_db(monkeypatch, tmp_path)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    for name, symbol, qty, lev in (
        ("ToTo", "BTCUSDT", "100", 36),   # needs 180
        ("BoBo", "ETHUSDT", "240", 1),    # needs 240
        ("NiNi", "BNBUSDT", "21", 1),     # needs 21
        ("BeBe", "XRPUSDT", "20", 1),     # needs 20
    ):
        analyze.set_miniapp_agent_settings(9, "futures", name, symbol, qty, lev, 0.5)

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))
    wallet = {"available": _demand(490.0)}      # 420 + the taker fee (R3)

    def check_balance(base, keys, symbol, market, total, leverage=1, **kwargs):
        if total > wallet["available"]:
            raise binance_executor.ExecutorError(
                -2019, f"cần {total:.0f}, ví có {wallet['available']:.0f}")
        return {"available": wallet["available"]}

    monkeypatch.setattr(binance_executor, "verify_order_balance", check_balance)

    # Two agents are searching, holding no orders — still reserve420 out of a wallet of490.
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT") is None

    # Adding an agent that needs21 → 420 + 21 = 441 ≤ 490 → allowed.
    error = analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT,BNBUSDT")
    assert error is None, error

    # Replacing it with an agent that needs20 → 420 + 20 = 440 → allowed, inside the wallet.
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT,XRPUSDT") is None


def test_wallet_semantics_before_and_after_an_agent_holds_an_order(
        monkeypatch, tmp_path):
    """Confirms 2 scenarios: a wallet of 260 when A has no order, and 140 when A holds 100.

    A needs 180 (100@20x), B needs 60, B' needs 61.
    No order yet (wallet 260): A180 + B60 = 240 → allowed; + B'61 = 241 → blocked.
    A holds 100 → the remaining 80 must stay in the wallet (NOT 0):
        80 + B60 = 140 ≤ 140 → allowed; 80 + B'61 = 141 > 140 → blocked.
        It also blocks once the wallet drops to 50: 80 + B60 = 140 > 50 → reports the shortfall.
    """
    _seed_db(monkeypatch, tmp_path)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 36, 0.5)
    analyze.set_miniapp_agent_settings(9, "futures", "BoBo", "ETHUSDT", "60", 1, 0.5)
    analyze.set_miniapp_agent_settings(9, "futures", "NiNi", "BNBUSDT", "61", 1, 0.5)

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))
    monkeypatch.setattr(binance_executor, "futures_isolated_wallets",
                        lambda keys: {"BTCUSDT": 100.0})
    wallet = {"available": _demand(240.0)}      # A180 + B60 = 240 + the taker fee (R3)

    def check_balance(base, keys, symbol, market, total, leverage=1, **kwargs):
        if total > wallet["available"]:
            raise binance_executor.ExecutorError(
                -2019, f"cần {total:.0f}, ví có {wallet['available']:.0f}")
        return {"available": wallet["available"]}

    monkeypatch.setattr(binance_executor, "verify_order_balance", check_balance)

    # 1) A has no order, wallet 260: reserve the full 180 for A.
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT") is None
    error = analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,BNBUSDT")
    assert error is not None and "241" in error

    # 2) A holds 100/180 → the remaining 80 must stay in the wallet.
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-hold", "placed", "placed",
                 100.0, agent="ToTo")
    wallet["available"] = _demand(140.0)
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT") is None, "80 + B60 = 140 ≤ 140 phải cho bật"
    # 80 + B'61 = 141 > 140 → blocked (A is no longer counted as 0).
    error = analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,BNBUSDT")
    assert error is not None and "141" in error
    wallet["available"] = _demand(141.0)
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,BNBUSDT") is None, "ví141 (đã gồm phí) đủ cho141"
    # Wallet 50 → 80 + B60 = 140 > 50 → blocked.
    wallet["available"] = 50.0
    error = analyze._agent_enable_capital_block(9, "futures", "BTCUSDT,ETHUSDT")
    assert error is not None and "140" in error


def test_released_order_frees_its_full_requirement_again(monkeypatch, tmp_path):
    """Exit order / no money held anymore → the agent contributes the full 180 again.

    Wallet 150: A has an order → 80 + B61 = 141 ≤ 150 so it is allowed.
    A's order is cancelled (the money is back in the wallet) → 180 + 61 = 241 > 150 blocked.
    """
    _seed_db(monkeypatch, tmp_path)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 36, 0.5)
    analyze.set_miniapp_agent_settings(9, "futures", "BoBo", "ETHUSDT", "61", 1, 0.5)

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))
    wallet = {"available": 150.0}

    def check_balance(base, keys, symbol, market, total, leverage=1, **kwargs):
        if total > wallet["available"]:
            raise binance_executor.ExecutorError(
                -2019, f"cần {total:.0f}, ví có {wallet['available']:.0f}")
        return {"available": wallet["available"]}

    monkeypatch.setattr(binance_executor, "verify_order_balance", check_balance)

    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-released", "placed", "placed",
                 100.0, agent="ToTo")
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT") is None, "80 + 61 = 141 ≤ 150"

    # The order is cancelled → the money returns to the wallet → A must contribute the full 180 again.
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET intent_status='canceled', "
            "order_status='canceled', close_reason='ENTRY_CANCELED' "
            "WHERE plan_id='futu-btc-released'")
        conn.commit()
    error = analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT")
    assert error is not None and "241" in error


def test_confirmed_close_releases_the_agent_immediately(monkeypatch, tmp_path):
    """A confirmed close flips Status to 1 — no stale "Complete" hold.

    The card must go back to Scanning right after the Telegram close
    message, not stay on Short/Long for minutes.
    """
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args: 0.0)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-close", "placed", "placed",
                 100.0, agent="ToTo")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        signal_id = conn.execute(
            "SELECT id FROM auto_scan_signals WHERE plan_id='futu-btc-close'"
        ).fetchone()[0]

    held = next(a for a in m._read_agent_plans(9, "futures", cfg)
                if a["name"] == "ToTo")
    assert held["has_plan"] is True

    analyze._mark_signal_closed(signal_id, "TP1")

    with sqlite3.connect(analyze.DB_PATH) as conn:
        completed = conn.execute(
            "SELECT completed FROM auto_scan_signals WHERE id=?",
            (signal_id,),
        ).fetchone()[0]
    assert completed == 1
    released = next(a for a in m._read_agent_plans(9, "futures", cfg)
                    if a["name"] == "ToTo")
    assert released["has_plan"] is False
    assert released["state"] == "Đang quét"


def test_stale_unconfirmed_close_never_parks_the_agent(monkeypatch, tmp_path):
    """A closed order with Status 0 for over 2 minutes falls back to scanning."""
    cfg = _seed_db(monkeypatch, tmp_path)
    cfg = {**cfg, "enabled": True, "night_resume": False}
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args: 0.0)
    stale = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_price,entry_filled,agent,completed,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (9, "BTCUSDT", "futures", "LONG", "2026-11-01T00:00:00+00:00",
             "futu-btc-stale", "closed", "closed", 100.0, 1, "ToTo", 0, stale),
        )
        conn.commit()

    released = next(a for a in m._read_agent_plans(9, "futures", cfg)
                    if a["name"] == "ToTo")
    assert released["state"] == "Đang quét"
    assert released["has_plan"] is False


def test_insufficient_wallet_blocks_the_save():
    """Wallet < the agent's total required capital → 400, do NOT write the DB (replaces the old warning).

    A9/A11 — the rejection sentence is the ONE server side one
    (`capital_short_message`, the same text `GET /api/capital-preview` paints), so it reads
    "Tổng vốn cần <need> USDT (<coin>=<need>)" instead of the old "Cần ít nhất <total>". The money
    is unchanged: ``_payload()`` is BTC 10 @ x20 on Futures → required = 10 × max(1, 20 × 8 %)
    = 16.00, nothing held (reserved 0) → need = 16.00 + the R3 taker fee → 16.02, and
    `verify_order_balance` is asked for exactly that 16.02.
    """
    from execution.executor import ExecutorError

    asked = {}

    def reject(base, keys, symbol, market, total, leverage=1, **kwargs):
        asked.update(total=total, symbol=symbol, market=market)
        raise ExecutorError(-2019, "insufficient balance")

    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols", return_value=frozenset({"BTCUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "", "chat_id": 7}), \
         patch("core.analyze.get_miniapp_agent_symbols", return_value={}), \
         patch("credentials.key_store.get_api_keys", return_value=("key", "secret")), \
         patch("execution.executor.verify_order_balance", side_effect=reject), \
         patch("core.analyze.set_miniapp_agent_settings") as set_symbol, \
         patch("core.analyze.save_auto_scan_market_config") as save:
        error, result = m._save_agent_settings(42, _payload())
    assert result is None
    # The gate still asks the wallet for the WHOLE uncovered requirement (10 × max(1, 20 × 5%) = 10 + fee).
    assert asked["total"] == pytest.approx(10.01), asked
    assert error == ("Tổng vốn cần 10.01 USDT (BTCUSDT=10.01) — ví hiện tại không đủ. "
                     "Giảm cấu hình agent này hoặc tắt agent khác trước khi lưu."), error
    set_symbol.assert_not_called()
    save.assert_not_called()


def test_balance_check_network_error_is_not_reported_as_insufficient():
    """Only -2019 means "wallet too small"; other codes fail the save generically."""
    from execution.executor import ExecutorError

    def reject(*args, **kwargs):
        raise ExecutorError(-1000, "timeout")

    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols", return_value=frozenset({"BTCUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "", "chat_id": 7}), \
         patch("core.analyze.get_miniapp_agent_symbols", return_value={}), \
         patch("credentials.key_store.get_api_keys", return_value=("key", "secret")), \
         patch("execution.executor.verify_order_balance", side_effect=reject), \
         patch("core.analyze.set_miniapp_agent_settings") as set_symbol, \
         patch("core.analyze.save_auto_scan_market_config") as save:
        error, result = m._save_agent_settings(42, _payload())
    assert result is None
    assert error == "Không kiểm tra được số dư lúc này, thử lại sau."
    assert "Cần ít nhất" not in error
    set_symbol.assert_not_called()
    save.assert_not_called()


def test_balance_check_crash_fails_the_save_closed():
    """An unexpected exception in the balance pre-check must block the save."""
    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols", return_value=frozenset({"BTCUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "", "chat_id": 7}), \
         patch("core.analyze.get_miniapp_agent_symbols", return_value={}), \
         patch("credentials.key_store.get_api_keys",
               side_effect=RuntimeError("db gone")), \
         patch("core.analyze.set_miniapp_agent_settings") as set_symbol, \
         patch("core.analyze.save_auto_scan_market_config") as save:
        error, result = m._save_agent_settings(42, _payload())
    assert result is None
    assert error == "Không kiểm tra được số dư lúc này, thử lại sau."
    set_symbol.assert_not_called()
    save.assert_not_called()


def test_raising_qty_on_a_live_order_only_needs_the_increase(monkeypatch, tmp_path):
    """BTC has an order at x20/$100 → changing to x20/$200: the wallet only covers the INCREASE.

    Order already filled + reserve already topped up → the exchange holds160 (isolatedWallet), the new
    =200 ×1.6 =320 → requirement from the wallet =320 −160 =160. Wallet159 blocks, wallet160 allows saving.
    """
    _seed_db(monkeypatch, tmp_path)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 36, 0.5)
    _insert_plan(9, "BTCUSDT", "futures", "futu-btc-live", "placed", "placed",
                 100.0, agent="ToTo", leverage=36)
    monkeypatch.setattr(binance_executor, "futures_isolated_wallets",
                        lambda keys: {"BTCUSDT": 160.0})

    wallet = {"available": 159.0}
    seen = {}

    def check_balance(base, keys, symbol, market, total, leverage=1, **kwargs):
        seen["total"] = total
        if total > wallet["available"] + 1e-9:
            raise binance_executor.ExecutorError(-2019, f"cần {total:.0f}")
        return {"available": wallet["available"]}

    payload = {"market": "futures", "agent": "ToTo", "symbol": "BTC",
               "qty": "200", "leverage": 36, "tp1_percent": "50"}

    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols", return_value=frozenset({"BTCUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("credentials.key_store.get_api_keys", return_value=("key", "secret")), \
         patch("execution.executor.verify_order_balance",
               side_effect=check_balance), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "BTCUSDT", "chat_id": 9}), \
         patch("core.analyze.get_miniapp_agent_symbols",
               return_value={"ToTo": "BTCUSDT"}):
        error, result = m._save_agent_settings(9, payload)

    assert seen.get("total") == _demand(200.0), f"phải đòi đúng 200 (+phí): {seen}"
    assert error is not None and "200" in error

    wallet["available"] = _demand(200.0)
    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols", return_value=frozenset({"BTCUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("credentials.key_store.get_api_keys", return_value=("key", "secret")), \
         patch("execution.executor.verify_order_balance",
               side_effect=check_balance), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "BTCUSDT", "chat_id": 9}), \
         patch("core.analyze.get_miniapp_agent_symbols",
               return_value={"ToTo": "BTCUSDT"}):
        error, result = m._save_agent_settings(9, payload)

    assert error is None and result is not None, error


def test_agent_balance_lock_uses_required_balance_formula():
    """The lock must use qty x max(1, leverage x 5%), like every other check."""
    futures = [{"name": "ToTo", "state": "Đang quét", "qty": "100", "leverage": 36}]
    # 100 @36x → 180 required (100 × max(1, 36 × 5%)) + the R3 fee buffer; 100 @20x → 100.
    assert m._agent_required_usdt(futures[0], "futures") == pytest.approx(_demand(180.0))
    assert m._apply_agent_balance_lock(futures, 179.0, "futures")[0]["state"] == "Tạm khóa"
    assert m._apply_agent_balance_lock(futures, 181.0, "futures")[0]["state"] == "Đang quét"
    futures_x20 = [{"name": "ToTo", "state": "Đang quét", "qty": "100", "leverage": 20}]
    assert m._agent_required_usdt(futures_x20[0], "futures") == pytest.approx(_demand(100.0))

    # Spot keeps leverage0 → required stays plain qty even with a stale leverage.
    spot = [{"name": "MiMi", "state": "Đang quét", "qty": "100", "leverage": 0}]
    assert m._agent_required_usdt(spot[0], "spot") == pytest.approx(_demand(100.0))
    assert m._apply_agent_balance_lock(spot, 99.0, "spot")[0]["state"] == "Tạm khóa"
    assert m._apply_agent_balance_lock(spot, 101.0, "spot")[0]["state"] == "Đang quét"

    # Signal-only agent (no qty) is never locked by the balance.
    signal = [{"name": "LuLu", "state": "Đang quét", "qty": "", "leverage": 20}]
    assert m._agent_required_usdt(signal[0], "futures") is None
    assert m._apply_agent_balance_lock(signal, 0.0, "futures")[0]["state"] == "Đang quét"


def test_release_user_controlled_plans_also_takes_pending_spot_rows(monkeypatch, tmp_path):
    """Spot recovery writes order_status='pending' — releasing must cover it too."""
    _seed_db(monkeypatch, tmp_path)
    _insert_plan(9, "BTCUSDT", "futures", "futu-release-pending",
                 "entry_accepted", "pending", 100.0, agent="ToTo")

    released = analyze.release_user_controlled_plans(
        9, "futures", ["BTCUSDT"], source="user")

    assert released, "a pending row must be released with the others"
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals "
            "WHERE plan_id='futu-release-pending'").fetchone()
    assert row == ("user_controlled", "user_controlled")


def test_low_balance_scans_as_tam_khoa_not_nghi_ngoi():
    """Short of budget → "On hold" (on strike), not "Resting" (user turned off).

    State is recalculated on every `/api/market` request → once the wallet has funds it returns to "Scanning"
    by itself, no manual toggle needed.
    """
    agents = [
        {"name": "ToTo", "state": "Đang quét", "qty": "100"},
        {"name": "BoBo", "state": "Lệnh chờ", "qty": "500"},
        {"name": "NiNi", "state": "Đang quét", "qty": "5"},
    ]

    out = m._apply_agent_balance_lock(agents, 10.0)
    assert out[0]["state"] == "Tạm khóa", "ví10 < yêu cầu100 → đình công"
    assert out[1]["state"] == "Lệnh chờ", "đang giữ lệnh → không đụng"
    assert out[2]["state"] == "Đang quét", "ví10 ≥5 → vẫn quét"

    # Wallet funded again → returns to Scanning on its own.
    assert m._apply_agent_balance_lock(agents, 1000.0)[0]["state"] == "Đang quét"
    # Wallet unreadable → do not force any state.
    assert m._apply_agent_balance_lock(agents, None)[0]["state"] == "Đang quét"


def test_saving_enabled_agent_checks_total_across_session(monkeypatch, tmp_path):
    """Real case: ToTo160 + BoBo on, wallet400 → raising BoBo to need320.

    BoBo NEW =320 ≤400 → the per-agent check lets it through (the old hole), but the total
    =160 +320 =480 >400 → it MUST be blocked by the TOTAL check, otherwise at scan time
    preflight blocks both2 and no agent scans at all.
    """
    _seed_db(monkeypatch, tmp_path)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 36, 0.5)
    analyze.set_miniapp_agent_settings(9, "futures", "BoBo", "ETHUSDT", "100", 36, 0.5)

    seen = {"calls":0}

    def check_balance(base, keys, symbol, market, total, leverage=1, **kwargs):
        seen["calls"] +=1
        seen["total"] = total
        if total >400 +1e-9:
            raise binance_executor.ExecutorError(
                -2019, f"cần {total:.0f}, ví có400")
        return {"available":400.0}

    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "200", "leverage":36, "tp1_percent": "50"}

    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "ETHUSDT")), \
         patch("core.analyze.get_binance_symbols",
               return_value=frozenset({"BTCUSDT", "ETHUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min":5.0}]), \
         patch("credentials.key_store.get_api_keys", return_value=("key", "secret")), \
         patch("execution.executor.verify_order_balance",
               side_effect=check_balance), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "BTCUSDT,ETHUSDT", "chat_id":9}), \
         patch("core.analyze.get_miniapp_agent_configs",
               return_value={"ToTo": {"agent": "ToTo", "symbol": "BTCUSDT",
                                      "qty": "100", "leverage":36},
                             "BoBo": {"agent": "BoBo", "symbol": "ETHUSDT",
                                      "qty": "100", "leverage":36}}), \
         patch("core.analyze._ENABLE_CHECKS", True), \
         patch("core.analyze._symbols_with_live_order", return_value=set()):
        error, result = m._save_agent_settings(9, payload)

    # Pass1 (per-agent check): new BoBo360 ≤400 → let through.
    # Pass2 (TOTAL check): 180 + 360 = 540 >400 → blocked. `total` is the SUM of the per-symbol
    # demands, so the R3 buffer is added per symbol (180 × 1.001 + 360 × 1.001), not once.
    assert seen.get("total") == pytest.approx(_demand(180.0) + _demand(360.0)), seen
    assert result is None
    assert "Tổng vốn cần 540" in error
    assert "BTCUSDT=180" in error and "ETHUSDT=360" in error
    assert "tắt agent khác" in error


def test_wallet_enough_keeps_the_save(monkeypatch, tmp_path):
    """Wallet funded → nothing blocks, the config is still saved."""
    _seed_db(monkeypatch, tmp_path)
    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "SOLUSDT")), \
         patch("core.analyze.get_binance_symbols",
               return_value=frozenset({"BTCUSDT", "ETHUSDT", "SOLUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("credentials.key_store.get_api_keys", return_value=("key", "secret")), \
         patch("execution.executor.verify_order_balance", return_value={"available": 1000.0}), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "BTCUSDT,ETHUSDT", "chat_id": 9}), \
         patch("core.analyze.get_miniapp_agent_symbols",
               return_value={"ToTo": "BTCUSDT", "NiNi": "ETHUSDT"}):
        error, result = m._save_agent_settings(9, {
            "market": "futures", "agent": "BoBo", "symbol": "SOL",
            "leverage": "10", "qty": "20", "tp1_percent": "50",
        })
    assert error is None, error
    assert result["symbol"] == "SOLUSDT"
    configs = analyze.get_miniapp_agent_configs(9, "futures")
    assert configs["BoBo"]["symbol"] == "SOLUSDT"


def test_min_order_usdt_divides_by_leverage_on_futures():
    """MIN_NOTIONAL is computed on the position notional → futures: USDT needed = minNotional / leverage."""
    filters = {"tick": 0.01, "step": 0.001, "min_notional": 5.0,
               "margin_asset": "USDT", "base_asset": "ETH",
               "min_qty": 0.0, "max_order_lists": None}
    with patch("execution.executor._market_filters", return_value=filters):
        spot = binance_executor.min_order_usdt("ETH", "ETHUSDT", True, price=100.0)
        lev_1 = binance_executor.min_order_usdt(
            "ETH", "ETHUSDT", False, leverage=1, price=100.0)
        lev_20 = binance_executor.min_order_usdt(
            "ETH", "ETHUSDT", False, leverage=20, price=100.0)
    assert spot["usdt_min"] == pytest.approx(5.0)
    assert lev_1["usdt_min"] == pytest.approx(5.0)
    assert lev_20["usdt_min"] == pytest.approx(5.0 / 20)


def test_tp1_share_splits_the_position():
    """share=0 → everything into TP2; share=1 → everything into TP1; share=0.8 → 80/20."""
    qty, step = 1.0, 0.001
    assert binance_executor.split_tp_qty(qty, step, tp1_share=0) == (0.0, qty)
    q1, q2 = binance_executor.split_tp_qty(qty, step, tp1_share=1)
    assert q1 == pytest.approx(qty) and q2 == 0.0
    q1, q2 = binance_executor.split_tp_qty(qty, step, tp1_share=0.8)
    assert q1 == pytest.approx(0.8) and q2 == pytest.approx(0.2)
    # When the plan has no TP2 (q2=0) every part goes into TP1.
    assert binance_executor.split_tp_qty(qty, step, tp1_share=0)[1] == pytest.approx(qty)


def test_same_coin_allowed_in_the_other_tab(monkeypatch, tmp_path):
    """Uniqueness per tab: Futures BTC and Spot BTC are 2 different markets."""
    _seed_db(monkeypatch, tmp_path)  # futures ToTo already holds BTCUSDT

    def symbols_for(user_id, market):
        return {"ToTo": "BTCUSDT"} if market == "futures" else {}

    with patch("api.server._read_api_permissions",
               return_value={"futures": True, "spot": True}), \
         patch("core.analyze.check_binance_symbol", return_value=(True, "BTCUSDT")), \
         patch("core.analyze.get_binance_symbols", return_value=frozenset({"BTCUSDT"})), \
         patch("core.analyze.auto_scan_min_order_infos",
               return_value=[{"usdt_min": 5.0}]), \
         patch("core.analyze.get_auto_scan_market_settings",
               return_value={"symbol": "", "chat_id": 7}), \
         patch("core.analyze.get_miniapp_agent_symbols", side_effect=symbols_for), \
         patch("credentials.key_store.get_api_keys", return_value=None), \
         patch("core.analyze.set_miniapp_agent_settings") as set_symbol, \
         patch("core.analyze.save_auto_scan_market_config"):
        error, result = m._save_agent_settings(
            9, _payload(market="spot", agent="MiMi"))
    assert error is None, error
    set_symbol.assert_called_once()
