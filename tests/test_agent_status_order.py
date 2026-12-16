"""Card state order: Searching (Scanning) → Waiting (Pending order) → Long/Short
→ (plan fully closed) → Searching. It must not skip steps, and must not go back.

Every assertion drives the real ``api.readers._read_agent_plans`` against real
``auto_scan_signals`` rows, so the matrix below is exactly what the Mini App
receives from /api/market and the 3s /api/agent-status poll.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from api import server as m
from core import analyze
from credentials import auth


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "status_order.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(auth, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 20, 0.8)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM auto_scan_signals")
        conn.commit()
    return path


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _row(**fields) -> None:
    base = {
        "user_id": 9, "symbol": "BTCUSDT", "mode": "futures", "direction": "LONG",
        "sent_at": _iso(datetime.now(timezone.utc)), "plan_id": "plan-1",
        "agent": "ToTo", "qty": "100", "leverage": 20, "tp1_share": 0.8,
        "intent_status": "placed", "order_status": "placed",
        "entry_price": 100.0, "sl": 95.0, "tp1": 110.0, "tp2": 120.0,
        "entry_filled": 0, "completed": 0, "updated_at": _iso(datetime.now(timezone.utc)),
    }
    base.update(fields)
    columns = ", ".join(base)
    marks = ", ".join("?" for _ in base)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            f"INSERT INTO auto_scan_signals ({columns}) VALUES ({marks})",
            tuple(base.values()),
        )
        conn.commit()


def _state() -> str:
    cfg = {"enabled": 1, "user_enabled": 1, "symbol": "BTCUSDT"}
    agents = m._read_agent_plans(9, "futures", cfg, sleep_state=False)
    return next(a for a in agents if a["name"] == "ToTo")["state"]


def test_scan_to_waiting_to_position_to_scan_again(db):
    assert _state() == "Đang quét", "chưa có plan → Tìm kiếm"

    _row()  # LIMIT entry placed, not filled yet
    assert _state() == "Lệnh chờ", "plan vừa đặt chưa khớp → Chờ đợi (không được nhảy Long)"

    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE auto_scan_signals SET entry_filled=1, order_status='FILLED' "
                     "WHERE plan_id='plan-1'")
        conn.commit()
    assert _state() == "Long", "entry khớp → Long"

    # The plan is fully closed (completed=1) → back to Searching.
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE auto_scan_signals SET intent_status='closed', "
                     "order_status='closed', completed=1, close_reason='TP2' "
                     "WHERE plan_id='plan-1'")
        conn.commit()
    assert _state() == "Đang quét", "plan xong → Tìm kiếm"


def test_closed_row_keeps_its_last_state_for_two_minutes_then_releases(db):
    """The invisible "Complete" step: closed but not torn down yet keeps Long/Waiting."""
    _row(entry_filled=1, order_status="placed")
    assert _state() == "Long"

    now = datetime.now(timezone.utc)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET intent_status='closed', order_status='closed', "
            "completed=0, updated_at=? WHERE plan_id='plan-1'",
            (_iso(now),),
        )
        conn.commit()
    assert _state() == "Long", "vừa đóng xong → chưa được nhá sang Tìm kiếm"

    # More than 2 minutes: never stuck in the old state.
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET updated_at=? WHERE plan_id='plan-1'",
            (_iso(now - timedelta(minutes=3)),),
        )
        conn.commit()
    assert _state() == "Đang quét"


def test_user_controlled_plan_never_shows_a_position_state(db):
    """The user turns the agent off → the plan is user-controlled, the card must not show Long."""
    _row(intent_status="user_controlled", order_status="user_controlled",
         entry_filled=1)
    assert _state() == "Đang quét"


def test_balance_lock_only_ever_rests_a_scanning_agent(db):
    """On hold must not replace Pending order/Long, and must not drag down an agent that has a plan."""
    _row(entry_filled=1)
    cfg = {"enabled": 1, "user_enabled": 1, "symbol": "BTCUSDT"}
    agents = m._read_agent_plans(9, "futures", cfg, sleep_state=False)
    locked = m._apply_agent_balance_lock(agents, 1.0, "futures")
    states = {a["name"]: a["state"] for a in locked}
    assert states["ToTo"] == "Long", "đang giữ lệnh thì ví thiếu không đổi trạng thái"


def test_a_newer_closed_plan_never_hides_the_live_one(db):
    """A newer closed row must not hide an older plan that is still live (no jump back to Searching)."""
    _row(plan_id="old-live", entry_filled=1)
    _row(plan_id="new-closed", intent_status="closed", order_status="closed",
         completed=1)
    assert _state() == "Long"
