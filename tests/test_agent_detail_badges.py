import sqlite3

from core import analyze
from credentials import auth
from api import server as m
import pytest


@pytest.fixture(autouse=True)
def _db(monkeypatch, tmp_path):
    db = str(tmp_path / "detail_badge.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    monkeypatch.setattr(m, "_read_last_price", lambda market, symbol: 100.0)
    yield


def _insert(tp1_share, tp2=110.0, tp1=105.0):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM auto_scan_signals")
        conn.execute(
            """INSERT INTO auto_scan_signals
               (user_id, chat_id, symbol, mode, direction, sent_at, plan_id,
                order_status, intent_status, entry_filled, executed_qty,
                entry_price, sl, tp1, tp2, tp1_share)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (7, 7, "BTCUSDT", "spot", "BUY", "2026-11-10T00:00:00+00:00", "spot-7-1",
             "placed", "protected", 1, 1.0, 100.0, 95.0, tp1, tp2, tp1_share),
        )
        conn.commit()


def _read():
    return m._read_agent_pnl(7, "spot", "BTCUSDT", "BTCUSDT", "BUY")


def test_share_zero_marks_tp1_not_applicable():
    _insert(0.0)
    out = _read()
    assert out["tp1_status"] == "Không áp dụng"
    assert out["tp1_na"] is True
    assert out["tp2_na"] is False
    assert out["tp2_status"] in ("Chưa khớp", "Đã khớp", "Đã hủy")
    assert out["tp1"] == "105" and out["tp2"] == "110", "giá trị TP vẫn phải hiển thị"


def test_share_one_hundred_marks_tp2_not_applicable():
    _insert(1.0)
    out = _read()
    assert out["tp2_status"] == "Không áp dụng"
    assert out["tp2_na"] is True
    assert out["tp1_na"] is False
    assert out["tp1_status"] in ("Chưa khớp", "Đã khớp", "Đã hủy")
    assert out["tp2"] == "110", "giá trị TP2 vẫn phải hiển thị"


def test_partial_share_keeps_both_labels():
    _insert(0.6)
    out = _read()
    assert out["tp1_na"] is False and out["tp2_na"] is False
    assert out["tp1_status"] != "Không áp dụng"
    assert out["tp2_status"] != "Không áp dụng"


def test_plan_without_tp2_marks_tp2_not_applicable():
    _insert(0.6, tp2=None)
    out = _read()
    assert out["tp2_status"] == "Không áp dụng"
    assert out["tp2_na"] is True
    assert out["has_tp2"] is False
    assert out["tp1_na"] is False
    assert out["tp1_status"] != "Không áp dụng"
