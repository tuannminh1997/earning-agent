"""Changing an agent's coin must not keep the OLD coin's requirement.

Owner report: a Spot agent holding 10 USDT of BTC was edited to 10 USDT of XAUT and the popup
demanded 20 USDT — the old coin's requirement followed the agent. The old coin is no longer the
agent's commitment; it may only stay in the capital scope while the exchange still holds a LIVE
order/position for it (that money is real). Once flat, nothing is owed.

The rule lives in `core.analyze_capital.capital_save_plan`, which is shared by BOTH the save gate
and the drawer preview, so the same fix covers Spot and Futures.
"""

from __future__ import annotations

import sqlite3

import pytest

from core import analyze


@pytest.fixture
def db(monkeypatch, tmp_path):
    """Clean DB (auto_scan_signals + miniapp_agent_settings) for each test.

    ``core.analyze_capital`` imports ``DB_PATH`` from ``core.analyze_config`` by value, so both
    modules have to be redirected or the capital layer would keep reading the real database.
    """
    path = str(tmp_path / "coin_change_scope.db")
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


def _session(user_id, market, symbols, *, user_enabled=1):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auto_scan_market_settings"
            "(user_id,market,chat_id,enabled,symbol,night_resume,qty,leverage,tp1_share,"
            " user_enabled,selection_epoch,updated_at) "
            "VALUES (?,?,?,?,?,0,'',0,0.8,?,1,'2026-11-01T00:00:00+00:00')",
            (user_id, market, user_id, 1, symbols, user_enabled),
        )
        conn.commit()


def _live_symbol_plan(user_id, market, symbol, agent="ToTo"):
    """A LIVE plan row for ``symbol`` (still on the exchange)."""
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,mode,direction,sent_at,plan_id,intent_status,"
            " order_status,entry_price,agent,tp1_share,qty,leverage,entry_filled,"
            " executed_qty,margin_funded) "
            "VALUES (?,?,?,?,'LONG','2026-11-01T00:00:00+00:00',?,'placed','NEW',100.0,?,0.8,"
            " '10',1,0,NULL,0)",
            (user_id, symbol, symbol, market, f"{market}-{symbol}-1", agent),
        )
        conn.commit()


def test_spot_coin_change_drops_the_old_coin(db, monkeypatch):
    """Spot BTC 10 → XAUT 10 with no live order: the scope is XAUT only (need 10, not 20)."""
    _agent(9, "spot", "ToTo", "BTCUSDT", "10")
    _session(9, "spot", "BTCUSDT")
    plan = analyze.capital_save_plan(9, "spot", "ToTo", "XAUTUSDT", "10", 0,
                                     old_symbol="BTCUSDT")
    assert plan["scope"] == ["XAUTUSDT"], plan
    assert plan["required"] == pytest.approx(10.0), plan
    assert plan["need"] == pytest.approx(10.0, abs=0.05), plan


def test_spot_coin_change_keeps_the_old_coin_while_it_has_a_live_plan(db, monkeypatch):
    """Spot BTC 10 → XAUT 10 while the BTC plan is still live AND both coins are in the tab.

    Money really held on the old coin is never dropped: while the tab still lists BTC (the agent
    has not been switched off) plus the live plan row, the scope keeps both coins.
    """
    _agent(9, "spot", "ToTo", "BTCUSDT", "10")
    _session(9, "spot", "BTCUSDT,XAUTUSDT")
    _live_symbol_plan(9, "spot", "BTCUSDT")
    plan = analyze.capital_save_plan(9, "spot", "ToTo", "XAUTUSDT", "10", 0,
                                     old_symbol="BTCUSDT")
    assert "BTCUSDT" in plan["scope"], plan
    assert plan["required"] == pytest.approx(20.0), plan


def test_old_coin_with_a_live_plan_stays_even_when_it_leaves_the_tab(db, monkeypatch):
    """The live-plan evidence alone keeps the old coin in the scope (money is really held).

    With the agent moved to XAUT the old coin's plan is no longer "owned by an enabled agent", so
    the ledger-only path would drop it; the explicit ``old_symbol`` check must still keep it.
    """
    _agent(9, "spot", "ToTo", "BTCUSDT", "10")
    _session(9, "spot", "XAUTUSDT")
    _live_symbol_plan(9, "spot", "BTCUSDT")
    plan = analyze.capital_save_plan(9, "spot", "ToTo", "XAUTUSDT", "10", 0,
                                     old_symbol="BTCUSDT")
    assert "BTCUSDT" in plan["scope"], plan
    assert plan["required"] == pytest.approx(20.0), plan


def test_futures_coin_change_drops_the_old_coin(db, monkeypatch):
    """Same rule on Futures: BTC 100 @x20 → ETH 100 @x20 with no live BTC plan ⇒ 100, not 200.

    The tab session is updated together with the config (that is what the save does), so only the
    candidate coin remains.
    """
    _agent(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _session(9, "futures", "ETHUSDT")
    plan = analyze.capital_save_plan(9, "futures", "ToTo", "ETHUSDT", "100", 20,
                                     old_symbol="BTCUSDT")
    assert plan["scope"] == ["ETHUSDT"], plan
    assert plan["required"] == pytest.approx(100.0), plan


def test_futures_coin_change_keeps_the_old_coin_while_its_position_is_live(db, monkeypatch):
    """Futures BTC 100 @x20 → ETH 100 @x20 with the BTC position still open ⇒ both counted."""
    _agent(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _session(9, "futures", "BTCUSDT")
    _live_symbol_plan(9, "futures", "BTCUSDT")
    plan = analyze.capital_save_plan(9, "futures", "ToTo", "ETHUSDT", "100", 20,
                                     old_symbol="BTCUSDT")
    assert "BTCUSDT" in plan["scope"], plan
    assert plan["required"] == pytest.approx(200.0), plan


def test_same_coin_resave_is_untouched(db, monkeypatch):
    """Editing qty on the SAME coin keeps its own requirement (regression guard)."""
    _agent(9, "spot", "ToTo", "BTCUSDT", "10")
    _session(9, "spot", "BTCUSDT")
    plan = analyze.capital_save_plan(9, "spot", "ToTo", "BTCUSDT", "30", 0,
                                     old_symbol="BTCUSDT")
    assert plan["scope"] == ["BTCUSDT"], plan
    assert plan["required"] == pytest.approx(30.0), plan


def test_closing_plan_does_not_keep_old_coin_in_scope(db, monkeypatch):
    """A7: an unwinding plan (`intent_status='recovery_required', order_status='closing'`) is not held."""
    _agent(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _session(9, "futures", "ETHUSDT")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,mode,direction,sent_at,plan_id,intent_status,"
            " order_status,entry_price,agent,tp1_share,qty,leverage,entry_filled,"
            " executed_qty,margin_funded) "
            "VALUES (9,'BTCUSDT','BTCUSDT','futures','LONG','2026-11-01T00:00:00+00:00',"
            " 'futu-btc-closing','recovery_required','closing',100.0,'ToTo',1.0,'2000',20,1,0.0,0)"
        )
        conn.commit()
    plan = analyze.capital_save_plan(9, "futures", "ToTo", "ETHUSDT", "100", 20,
                                     old_symbol="BTCUSDT")
    assert plan["scope"] == ["ETHUSDT"], plan
    assert plan["required"] == pytest.approx(100.0), plan

