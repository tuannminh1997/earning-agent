"""Agent intent guard: non-user enable/disable cannot override the Mini App choice."""

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from core import analyze
from credentials import auth
from api import server as m


TZ7 = timezone(timedelta(hours=7))


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "agent_guard.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(analyze, "AGENT_GUARD_ENABLED", True)
    analyze.init_auto_scan_db()
    return path


def _sleep(monkeypatch):
    monkeypatch.setattr(analyze, "get_sleep_window_hours", lambda: (0, 7))


def _insert(*, user_enabled: int, enabled: int, night: int = 0, quota: int = 0,
            symbol: str = "BTCUSDT", user_id: int = 9, market: str = "futures"):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auto_scan_settings"
            "(user_id, chat_id, enabled, quota_resume, glm_calls_today, glm_calls_day, updated_at) "
            "VALUES(?, ?, ?, ?, 0, '', '2026-11-05T00:00:00+00:00')",
            (user_id, user_id, 1 if user_enabled else 0, quota),
        )
        conn.execute(
            "INSERT OR REPLACE INTO auto_scan_market_settings"
            "(user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, "
            "qty, leverage, tp1_share, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, '5', 10, 0.8, '2026-11-05T00:00:00+00:00')",
            (user_id, market, user_id, enabled, user_enabled, symbol, night),
        )
        conn.commit()


def _cfg(user_id: int = 9):
    return analyze.get_auto_scan_market_settings(user_id, "futures")


def test_guard_restores_non_user_disable_awake(db):
    _insert(user_enabled=1, enabled=0)
    result = analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 10, 0, tzinfo=TZ7))

    assert result["restored"] == 1
    cfg = _cfg()
    assert cfg["enabled"] is True and cfg["user_enabled"] is True
    audit = analyze.get_agent_guard_alerts(9, "futures")
    assert audit and audit[0]["event"] == "guard_restore"


def test_guard_never_restores_manual_off(db):
    _insert(user_enabled=0, enabled=0)
    result = analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 10, 0, tzinfo=TZ7))

    assert result["restored"] == 0
    cfg = _cfg()
    assert cfg["enabled"] is False and cfg["user_enabled"] is False


def test_guard_disables_non_user_enable_awake(db):
    _insert(user_enabled=0, enabled=1)
    result = analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 10, 0, tzinfo=TZ7))

    assert result["enforced_off"] == 1
    cfg = _cfg()
    assert cfg["enabled"] is False and cfg["user_enabled"] is False
    assert analyze.get_auto_scan_enabled_users() == []
    audit = analyze.get_agent_guard_alerts(9, "futures")
    assert audit and audit[0]["event"] == "guard_enforce_off"


def test_guard_disables_non_user_enable_during_sleep(db, monkeypatch):
    _sleep(monkeypatch)
    _insert(user_enabled=0, enabled=1)
    result = analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 1, 0, tzinfo=TZ7))

    assert result["enforced_off"] == 1
    assert _cfg()["enabled"] is False
    assert analyze.get_auto_scan_enabled_users() == []


def test_guard_sleeps_user_enabled_agent_without_losing_intent(db, monkeypatch):
    _sleep(monkeypatch)
    _insert(user_enabled=1, enabled=1, night=0)
    result = analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 1, 0, tzinfo=TZ7))

    assert result["enforced_off"] == 1
    cfg = _cfg()
    assert cfg["enabled"] is False
    assert cfg["night_resume"] is True
    assert cfg["user_enabled"] is True


def test_guard_ignores_stale_user_wide_quota_flag(db):
    _insert(user_enabled=1, enabled=1, quota=1)
    result = analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 10, 0, tzinfo=TZ7))

    assert result["restored"] == 0
    assert _cfg()["enabled"] is True
    assert analyze.get_auto_scan_enabled_users() != []


def test_set_enabled_refuses_non_user_enable_when_agent_off(db, monkeypatch):
    monkeypatch.setattr(
        analyze, "get_auto_scan_glm_quota_state",
        lambda user_id: {"allowed": True, "used": 0, "remaining": 100},
    )
    _insert(user_enabled=0, enabled=0)
    result = analyze.set_auto_scan_market_enabled(
        9, 9, "futures", True, "BTCUSDT", source="auto",
    )

    assert result["enabled"] is False
    assert result["user_action_required"] is True
    cfg = _cfg()
    assert cfg["enabled"] is False and cfg["user_enabled"] is False


def test_set_enabled_from_user_keeps_intent_and_runtime(db, monkeypatch):
    monkeypatch.setattr(
        analyze, "get_auto_scan_glm_quota_state",
        lambda user_id: {"allowed": True, "used": 0, "remaining": 100},
    )
    _insert(user_enabled=0, enabled=0)
    result = analyze.set_auto_scan_market_enabled(
        9, 9, "futures", True, "BTCUSDT", source="user",
    )

    assert result["enabled"] is True
    cfg = _cfg()
    assert cfg["enabled"] is True and cfg["user_enabled"] is True


def test_auto_enabled_row_is_not_scanned(db):
    _insert(user_enabled=0, enabled=1)
    assert analyze.get_auto_scan_enabled_users() == []


def test_auto_enabled_row_cannot_place_order(db):
    _insert(user_enabled=0, enabled=1)
    analyze.set_miniapp_agent_settings(
        9, "futures", "ToTo", "BTCUSDT", "5", 10, 0.8,
    )
    plan = {
        "quyet_dinh": "LONG", "entry_thap": 100.0, "entry_cao": 101.0,
        "sl": 95.0, "tp1": 110.0, "tp2": 115.0,
    }
    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=9, mode="futures", symbol="BTCUSDT", direction="LONG",
        plan=plan, plan_id="futu-btc-9-guard", current_price=100.5,
    ))

    assert info["status"] == "aborted"
    assert "Agent đã bị tắt" in block
    with sqlite3.connect(analyze.DB_PATH) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM auto_scan_signals WHERE plan_id='futu-btc-9-guard'"
        ).fetchone()[0] == 0


def test_auto_enabled_row_shows_unemployed_even_if_enabled_flag_drifts(db):
    _insert(user_enabled=0, enabled=1)
    cfg = _cfg()
    agents = m._read_agent_plans(9, "futures", cfg)
    assert all(agent["state"] == "Nghỉ ngơi" for agent in agents)


def test_agent_scan_time_records_reviewer_result(db):
    stamp = datetime(2026, 11, 5, 8, 16, tzinfo=timezone.utc)
    analyze.record_agent_scan_time(
        9, "futures", "ToTo", "BTCUSDT", stamp, source="reviewer")
    times = analyze.get_agent_scan_times(9, "futures")
    assert times["ToTo"] == stamp.isoformat()


def test_reviewer_scan_time_overwrites_planner_time(db):
    planner_at = datetime(2026, 11, 5, 8, 10, tzinfo=timezone.utc)
    reviewer_at = datetime(2026, 11, 5, 8, 16, tzinfo=timezone.utc)
    analyze.record_agent_scan_time(
        9, "futures", "ToTo", "BTCUSDT", planner_at, source="planner")
    analyze.record_agent_scan_time(
        9, "futures", "ToTo", "BTCUSDT", reviewer_at, source="reviewer")
    assert analyze.get_agent_scan_times(9, "futures")["ToTo"] == reviewer_at.isoformat()


def test_last_scan_uses_agent_scan_state(db):
    stamp = datetime(2026, 11, 5, 8, 16, tzinfo=timezone.utc)
    analyze.set_miniapp_agent_settings(
        9, "futures", "ToTo", "BTCUSDT", "5", 10, 0.8)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_market_settings"
            "(user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, "
            "qty, leverage, tp1_share, updated_at) "
            "VALUES(9, 'futures', 9, 1, 1, 'BTCUSDT', 0, '5', 10, 0.8, "
            "'2026-11-05T00:00:00+00:00')"
        )
        conn.commit()
    analyze.record_agent_scan_time(
        9, "futures", "ToTo", "BTCUSDT", stamp, source="reviewer")

    agents = m._read_agent_plans(
        9, "futures", analyze.get_auto_scan_market_settings(9, "futures"),
        sleep_state=False,
    )
    assert next(agent for agent in agents if agent["name"] == "ToTo")["last_scan_at"] == stamp.isoformat()


def test_reviewer_timestamp_only_when_reviewer_enabled():
    assert analyze._reviewer_finished_at({"enabled": False}) is None
    assert analyze._reviewer_finished_at({"enabled": True}) is not None


def test_agent_detail_pnl_returns_live_statuses(db, monkeypatch):
    monkeypatch.setattr(auth, "DB_PATH", analyze.DB_PATH)
    monkeypatch.setattr(m, "_read_last_price", lambda *args, **kwargs: 105.0)
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args, **kwargs: 1.5)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,entry_low,entry_high,"
            "entry_price,sl,tp1,tp2,entry_filled,tp1_filled,tp2_filled,sl_filled,"
            "order_status,intent_status,close_reason) "
            "VALUES(9,'BTCUSDT','futures','LONG','2026-11-05T00:00:00+00:00',"
            "'futu-btc-detail',100,101,100,95,110,NULL,1,1,0,0,'placed','placed','TP1')"
        )
        conn.commit()

    payload = m._read_agent_pnl(
        9, "futures", "BTCUSDT", "BTCUSDT", "LONG", "futu-btc-detail")

    assert payload["price_text"] == "105"
    assert payload["entry"] == "100"
    assert payload["tp1"] == "110"
    assert payload["entry_status"] == "Đã khớp"
    assert payload["tp1_status"] == "Đã khớp"
    assert payload["sl_status"] == "Đã hủy"
    assert payload["tp2_status"] == "Không áp dụng", "plan không có TP2 → TP2 gắn nhãn Không áp dụng"


def test_rearmed_sl_is_pending_until_hit(db, monkeypatch):
    monkeypatch.setattr(auth, "DB_PATH", analyze.DB_PATH)
    monkeypatch.setattr(m, "_read_last_price", lambda *args, **kwargs: 105.0)
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args, **kwargs: 1.0)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,entry_low,entry_high,"
            "entry_price,sl,tp1,tp2,entry_filled,tp1_filled,tp2_filled,sl_filled,"
            "sl_after_tp1,order_status,intent_status) "
            "VALUES(9,'BTCUSDT','futures','LONG','2026-11-05T00:00:00+00:00',"
            "'futu-btc-rearm',100,101,100,102,110,115,1,1,0,0,1,'placed','placed')"
        )
        conn.commit()

    payload = m._read_agent_pnl(
        9, "futures", "BTCUSDT", "BTCUSDT", "LONG", "futu-btc-rearm")
    assert payload["tp1_status"] == "Đã khớp"
    assert payload["sl_status"] == "Chưa khớp"

    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET sl_filled=1 WHERE plan_id='futu-btc-rearm'"
        )
        conn.commit()
    payload = m._read_agent_pnl(
        9, "futures", "BTCUSDT", "BTCUSDT", "LONG", "futu-btc-rearm")
    assert payload["sl_status"] == "Đã khớp"


def test_mark_closed_never_overwrites_user_controlled(db):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id, symbol, mode, direction, sent_at, plan_id, "
            "intent_status, order_status) VALUES(9, 'BTCUSDT', 'futures', "
            "'LONG', '2026-11-05T00:00:00+00:00', 'futu-btc-9-uc', "
            "'user_controlled', 'user_controlled')"
        )
        signal_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()

    analyze._mark_signal_closed(signal_id, "TP1", 101.0)

    with sqlite3.connect(analyze.DB_PATH) as conn:
        status = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals WHERE id=?",
            (signal_id,),
        ).fetchone()
    assert status == ("user_controlled", "user_controlled")
