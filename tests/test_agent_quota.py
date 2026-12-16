"""Per-agent Planner quota: 100/day each, one exhausted agent never stops another."""

import sqlite3

import pytest

from core import analyze


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "agent_quota.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(analyze, "AUTOSCAN_AGENT_QUOTA_PER_DAY", 3)
    analyze.init_auto_scan_db()
    return path


def test_quota_is_per_agent_and_does_not_block_other_agent(db):
    for _ in range(3):
        assert analyze.reserve_agent_quota_call(9, "futures", "ToTo")["allowed"] is True

    exhausted = analyze.reserve_agent_quota_call(9, "futures", "ToTo")
    assert exhausted["allowed"] is False
    assert exhausted["used"] == 3

    other = analyze.reserve_agent_quota_call(9, "futures", "LuLu")
    assert other["allowed"] is True
    assert other["used"] == 1

    paused = analyze.get_agent_quota_paused_map(9, "futures")
    assert paused == {"ToTo": True, "LuLu": False}


def test_refund_reopens_agent_quota(db):
    for _ in range(3):
        analyze.reserve_agent_quota_call(9, "spot", "FiFi")
    assert analyze.get_agent_quota_state(9, "spot", "FiFi")["allowed"] is False

    analyze.refund_agent_quota_call(9, "spot", "FiFi")
    state = analyze.get_agent_quota_state(9, "spot", "FiFi")
    assert state["allowed"] is True
    assert state["used"] == 2


def test_agent_state_rests_only_the_exhausted_agent(db):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_market_settings"
            "(user_id, market, chat_id, enabled, user_enabled, symbol, night_resume, "
            "qty, leverage, tp1_share, updated_at) "
            "VALUES(9, 'futures', 9, 1, 1, 'BTCUSDT,ETHUSDT', 0, '5', 10, 0.8, "
            "'2026-11-05T00:00:00+00:00')"
        )
        conn.commit()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "5", 10, 0.8)
    analyze.set_miniapp_agent_settings(9, "futures", "NiNi", "ETHUSDT", "5", 10, 0.8)
    for _ in range(3):
        analyze.reserve_agent_quota_call(9, "futures", "ToTo")

    from api import server as m
    agents = m._read_agent_plans(
        9, "futures", analyze.get_auto_scan_market_settings(9, "futures"),
        sleep_state=False,
    )
    states = {agent["name"]: agent["state"] for agent in agents}
    assert states["ToTo"] == "Nghỉ ngơi"
    assert states["NiNi"] == "Đang quét"
