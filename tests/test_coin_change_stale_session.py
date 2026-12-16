"""Reproduce the REAL save flow: the session still lists the OLD coin when the gate runs.

`api.server._save_agent_settings` order:
    1. existing  = _roster_symbols(...)          -> old_symbol = BTCUSDT
    2. capital_save_plan(..., symbol=BUSDT, old_symbol=BTCUSDT)   <-- GATE HERE
    3. set_miniapp_agent_settings(...)
    4. save_auto_scan_market_config(..., merged)  <-- session updated LAST

So at gate time the session's symbol list STILL CONTAINS the old coin. Layer 2 of
`capital_save_plan` reads that stale list and adds BTCUSDT back, so the union becomes
{BTCUSDT, BUSDT} and the popup demands 180 + 180 = 360 for a single agent edit.

The existing test_coin_change_scope.py models step 4 as already done, which is why it passes
while production still shows the double requirement.
"""

from __future__ import annotations

import sqlite3

import pytest

from core import analyze


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "stale_session.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    capitalize = pytest.importorskip("core.analyze_capital")
    monkeypatch.setattr(capitalize, "DB_PATH", path)
    analyze.init_auto_scan_db()
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    return path


def _agent(user_id, market, agent, symbol, qty, leverage=20):
    analyze.set_miniapp_agent_settings(user_id, market, agent, symbol, qty, leverage, 0.8)


def _session(user_id, market, symbols):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auto_scan_market_settings"
            "(user_id,market,chat_id,enabled,symbol,night_resume,qty,leverage,tp1_share,"
            " user_enabled,selection_epoch,updated_at) "
            "VALUES (?,?,?,?,?,0,'',0,0.8,1,1,'2026-11-01T00:00:00+00:00')",
            (user_id, market, user_id, 1, symbols),
        )
        conn.commit()


def test_futures_coin_change_with_the_STALE_session_still_present(db):
    """THE PRODUCTION CASE: session still says BTCUSDT while saving BUSDT.

    The agent is being moved OFF BTCUSDT, so BTCUSDT must leave the scope with it — the save
    itself is what removes it from the session one step later. Expected: BUSDT alone, 180.
    """
    _agent(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _session(9, "futures", "BTCUSDT")          # not yet updated — exactly like production

    plan = analyze.capital_save_plan(
        9, "futures", "ToTo", "BUSDT", "100", 20, old_symbol="BTCUSDT")

    assert "BTCUSDT" not in plan["scope"], (
        "the OLD coin is still in the scope although the agent is being moved off it: "
        f"{plan['scope']} -> required={plan['required']}"
    )
    assert plan["scope"] == ["BUSDT"], plan
    assert plan["required"] == pytest.approx(100.0), plan
    # 100 + the taker-fee buffer, rounded up to the printed cent.
    assert plan["need"] == pytest.approx(100.10, abs=0.05), plan


def test_spot_coin_change_with_the_STALE_session_still_present(db):
    """Same shape on Spot: BTC 10 → XAUT 10 must ask 10, never 20."""
    _agent(9, "spot", "ToTo", "BTCUSDT", "10", 0)
    _session(9, "spot", "BTCUSDT")

    plan = analyze.capital_save_plan(
        9, "spot", "ToTo", "XAUTUSDT", "10", 0, old_symbol="BTCUSDT")

    assert plan["scope"] == ["XAUTUSDT"], plan
    assert plan["required"] == pytest.approx(10.0), plan


def test_another_agents_coin_is_still_counted(db, monkeypatch):
    """The fix must only drop THIS agent's old coin — a different agent's coin still counts."""
    capitalize = pytest.importorskip("core.analyze_capital")
    # Two agents allowed, so LuLu is inside the admin quota and her coin must be counted.
    monkeypatch.setattr(capitalize, "_agents_allowed_by_admin", lambda market: ["ToTo", "LuLu"])
    _agent(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _agent(9, "futures", "LuLu", "ETHUSDT", "100", 20)
    _session(9, "futures", "BTCUSDT,ETHUSDT")

    plan = analyze.capital_save_plan(
        9, "futures", "ToTo", "BUSDT", "100", 20, old_symbol="BTCUSDT")

    assert "BUSDT" in plan["scope"], plan
    assert "ETHUSDT" in plan["scope"], f"another agent's coin must stay: {plan}"
    assert "BTCUSDT" not in plan["scope"], plan
    assert plan["required"] == pytest.approx(100.0 + 100.0), plan


def test_old_coin_kept_when_it_really_still_holds_money(db):
    """A live plan on the old coin keeps it: that money is genuinely committed."""
    _agent(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _session(9, "futures", "BTCUSDT")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,mode,direction,sent_at,plan_id,intent_status,"
            " order_status,entry_price,agent,tp1_share,qty,leverage,entry_filled,"
            " executed_qty,margin_funded) "
            "VALUES (9,'BTCUSDT','BTCUSDT','futures','LONG','2026-11-01T00:00:00+00:00',"
            " 'futures-BTCUSDT-1','placed','NEW',100.0,'ToTo',0.8,'100',20,0,NULL,0)",
        )
        conn.commit()

    plan = analyze.capital_save_plan(
        9, "futures", "ToTo", "BUSDT", "100", 20, old_symbol="BTCUSDT")

    assert "BTCUSDT" in plan["scope"], f"money is still held on the old coin: {plan}"
