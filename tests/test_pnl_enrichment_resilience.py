"""PNL enrichment is an enrichment — never a way to lose the rest of the payload.

The plan row loop in ``api.readers._read_agent_plans`` adds live unrealized PNL to
rows that already carry their state/legs from the database. Anything that goes
wrong in that enrichment (a dead Binance call, an unexpected value that breaks the
formatting) must leave the row AND the rest of the loop working: when it escaped,
every other card fell back to the default state while its position was still open.
"""

import sqlite3

import pytest

from api import server as m
from core import analyze
from credentials import auth


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "pnl_resilience.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(auth, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "5", 20, 0.8)
    analyze.set_miniapp_agent_settings(9, "futures", "BoBo", "ETHUSDT", "1", 10, 0.6)
    return path


def _cfg() -> dict:
    return {
        "chat_id": 9, "qty": "", "leverage": 0, "tp1_share": 0.8,
        "symbol": "BTCUSDT,ETHUSDT", "enabled": True, "night_resume": False,
    }


def _insert_filled_plan(user_id, symbol, plan_id, agent, realized=0.0):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_price,entry_filled,executed_qty,realized_pnl,"
            "entry_commission,sl,tp1,tp2,agent) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, symbol, "futures", "LONG", "2026-11-01T00:00:00+00:00",
             plan_id, "placed", "NEW", 100.0, 1, 0.01, realized, 0.0,
             90.0, 110.0, 120.0, agent),
        )
        conn.commit()


def _two_open_plans():
    _insert_filled_plan(9, "BTCUSDT", "futu-btc-1", "ToTo")
    _insert_filled_plan(9, "ETHUSDT", "futu-eth-1", "BoBo")


def _rows_by_name(agents):
    return {agent["name"]: agent for agent in agents if agent["has_plan"]}


def test_plan_loop_keeps_every_row_when_the_pnl_read_raises(db, monkeypatch, capsys):
    _two_open_plans()

    def boom(*args, **kwargs):
        raise RuntimeError("binance positionRisk down")

    monkeypatch.setattr(m, "_read_futures_unrealized", boom)

    agents = m._read_agent_plans(9, "futures", _cfg())

    rows = _rows_by_name(agents)
    # Both plans still surface, with their real state and legs from the database.
    assert sorted(rows) == ["BoBo", "ToTo"]
    for row in rows.values():
        assert row["state"] == "Long"
        assert row["entry_status"] == "Đã khớp"
        assert row["entry"] == "100"
        # The enrichment that failed degrades to the neutral placeholder.
        assert row["pnl"] == "-"
    out = capsys.readouterr().out
    assert "[PNL] enrichment failed plan=futu-btc-1" in out
    assert "[PNL] enrichment failed plan=futu-eth-1" in out


def test_plan_loop_survives_a_pnl_value_that_breaks_the_formatting(db, monkeypatch, capsys):
    _two_open_plans()
    # A number that cannot be added to `realized` — the failure happens INSIDE the
    # enrichment, not in the exchange call, and must not abort the loop either.
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args, **kwargs: "n/a")

    rows = _rows_by_name(m._read_agent_plans(9, "futures", _cfg()))

    assert sorted(rows) == ["BoBo", "ToTo"]
    assert all(row["pnl"] == "-" for row in rows.values())
    assert all(row["state"] == "Long" for row in rows.values())
    assert "[PNL] enrichment failed plan=" in capsys.readouterr().out


def test_plan_loop_still_reports_the_live_pnl_when_the_read_works(db, monkeypatch):
    _two_open_plans()
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *args, **kwargs: 10.0)

    rows = _rows_by_name(m._read_agent_plans(9, "futures", _cfg()))

    # The guard must not swallow the normal path: +10 unrealized, no fee deducted.
    assert rows["ToTo"]["pnl"] == "+10.00 USDT"
    assert rows["BoBo"]["pnl"] == "+10.00 USDT"


def test_agent_detail_payload_survives_a_raising_pnl_read(db, monkeypatch, capsys):
    _insert_filled_plan(9, "BTCUSDT", "futu-btc-1", "ToTo", realized=5.0)
    monkeypatch.setattr(m, "_read_last_price", lambda *args: 105.0)

    def boom(*args, **kwargs):
        raise RuntimeError("binance positionRisk down")

    monkeypatch.setattr(m, "_read_futures_unrealized", boom)

    payload = m._read_agent_pnl(
        9, "futures", "BTCUSDT", "BTCUSDT", "LONG", "futu-btc-1")

    # Legs, price and the realized-only figure still reach the detail modal.
    assert payload["entry_status"] == "Đã khớp"
    assert payload["sl_status"] == "Chưa khớp"
    assert payload["price"] == 105.0
    assert payload["pnl"] == "+5.00 USDT"
    assert "[PNL] enrichment failed plan=futu-btc-1" in capsys.readouterr().out
