import asyncio
import json
import os
import sqlite3

from core import analyze
from credentials import auth
from execution import executor as binance_executor
import pytest


def _fresh(monkeypatch, tmp_path):
    db = os.path.join(tmp_path, "autoscan.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    return db


def test_enable_disable_creates_new_session_and_keeps_seven_latest(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    analyze.set_auto_scan_market_enabled(7, 99, "spot", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(7, 99, "ETHUSDT", "spot", "BUY", 80, 1, "spot-7-1")
    analyze.set_auto_scan_market_enabled(7, 99, "spot", False, "ETHUSDT")
    analyze.set_auto_scan_market_enabled(7, 99, "spot", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(7, 99, "ETHUSDT", "spot", "BUY", 80, 2, "spot-7-2")
    sessions = analyze.list_auto_scan_sessions(7, "spot")
    assert len(sessions) == 2
    assert sessions[0]["id"] > sessions[1]["id"]
    assert sessions[0]["status"] == "active"


def test_quota_reserve_creates_missing_settings_row(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    first = analyze.reserve_auto_scan_glm_call(7)
    assert first["used"] == 1
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT glm_calls_today, glm_calls_day FROM auto_scan_settings WHERE user_id=7"
        ).fetchone()
    assert row is not None and row[0] == 1
    assert analyze.get_auto_scan_glm_quota_state(7)["used"] >= 1


def test_enabled_session_without_symbols_scans_nothing(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(analyze, "maintain_auto_scan_daily_window", lambda *a, **k: {})
    monkeypatch.setattr(analyze, "_normalize_auto_scan_modes", lambda: ["futures"])
    monkeypatch.setattr(
        analyze, "should_run_auto_scan_now",
        lambda market="futures": (True, {
            "slot": "2026-11-01T00:00:00+00:00",
            "next_slot": "2026-11-01T00:15:00+00:00",
        }),
    )
    monkeypatch.setattr(analyze, "claim_auto_scan_slot", lambda slot, market: True)
    monkeypatch.setattr(analyze, "get_auto_scan_enabled_users", lambda: [
        {"user_id": 7, "chat_id": 99, "symbols": "", "market": "futures"},
    ])
    monkeypatch.setattr(auth, "is_admin", lambda uid: False)
    monkeypatch.setattr(auth, "is_user_whitelisted", lambda uid: True)
    called = []

    async def fake_scan(*args, **kwargs):
        called.append(args)
        return {"send": False}

    monkeypatch.setattr(analyze, "auto_scan_symbol_for_user", fake_scan)
    # A removed global fallback must not be consulted for an empty selection.
    monkeypatch.setattr(analyze, "_auto_scan_symbols_from_env_or_db",
                        lambda market: ["BTCUSDT"], raising=False)
    payload = asyncio.run(analyze._run_auto_scan_cycle(bot=None, force=True))
    assert called == []
    assert payload["checked"] == 0


def test_enabled_session_for_removed_user_is_skipped(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(analyze, "maintain_auto_scan_daily_window", lambda *a, **k: {})
    monkeypatch.setattr(analyze, "_normalize_auto_scan_modes", lambda: ["futures"])
    monkeypatch.setattr(
        analyze, "should_run_auto_scan_now",
        lambda market="futures": (True, {
            "slot": "2026-11-01T00:00:00+00:00",
            "next_slot": "2026-11-01T00:15:00+00:00",
        }),
    )
    monkeypatch.setattr(analyze, "claim_auto_scan_slot", lambda slot, market: True)
    monkeypatch.setattr(analyze, "get_auto_scan_enabled_users", lambda: [
        {"user_id": 7, "chat_id": 99, "symbols": "BTCUSDT", "market": "futures"},
    ])
    monkeypatch.setattr(auth, "is_admin", lambda uid: False)
    monkeypatch.setattr(auth, "is_user_whitelisted", lambda uid: False)
    called = []

    async def fake_scan(*args, **kwargs):
        called.append(args)
        return {"send": False}

    monkeypatch.setattr(analyze, "auto_scan_symbol_for_user", fake_scan)
    payload = asyncio.run(analyze._run_auto_scan_cycle(bot=None, force=True))
    assert called == []
    assert payload["checked"] == 0


def test_realized_pnl_uses_binance_fills_and_is_idempotent(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    analyze.set_auto_scan_market_enabled(8, 88, "futures", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(8, 88, "ETHUSDT", "futures", "SHORT", 80, 3,
                                      "futu-8-1", order_status="placed")
    with sqlite3.connect(db) as conn:
        signal_id = conn.execute("SELECT id FROM auto_scan_signals WHERE plan_id='futu-8-1'").fetchone()[0]

    monkeypatch.setattr(binance_executor, "futures_user_trades", lambda keys, symbol, order_id: [
        {"orderId": int(order_id), "realizedPnl": "12.50", "commission": "0.50"},
    ])
    first = analyze._record_futures_realized_pnl(8, signal_id, "ETHUSDT", "9001", ("k", "s"))
    second = analyze._record_futures_realized_pnl(8, signal_id, "ETHUSDT", "9001", ("k", "s"))
    assert first["net"] == 12.0 and first["recorded"] is True
    assert second["duplicate"] is True
    sessions = analyze.list_auto_scan_sessions(8, "futures")
    assert sessions[0]["profit"] == 12.0
    assert sessions[0]["loss"] == 0
    assert sessions[0]["total"] == 12.0


def test_negative_realized_pnl_is_loss_bucket(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    analyze.set_auto_scan_market_enabled(9, 99, "futures", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(9, 99, "ETHUSDT", "futures", "LONG", 70, 4,
                                      "futu-9-1", order_status="placed")
    with sqlite3.connect(db) as conn:
        signal_id = conn.execute("SELECT id FROM auto_scan_signals WHERE plan_id='futu-9-1'").fetchone()[0]
    monkeypatch.setattr(binance_executor, "futures_user_trades", lambda *args: [
        {"realizedPnl": "-5", "commission": "0.25"},
    ])
    analyze._record_futures_realized_pnl(9, signal_id, "ETHUSDT", "9002", ("k", "s"))
    row = analyze.list_auto_scan_sessions(9, "futures")[0]
    assert row["profit"] == 0
    assert row["loss"] == -5.25
    assert row["total"] == -5.25


def test_entry_commission_is_netted_once_and_fee_record_is_idempotent(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    analyze.set_auto_scan_market_enabled(13, 113, "futures", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(13, 113, "ETHUSDT", "futures", "LONG", 80, 8,
                                      "futu-13-1", order_status="placed")
    with sqlite3.connect(db) as conn:
        signal_id = conn.execute(
            "SELECT id FROM auto_scan_signals WHERE plan_id='futu-13-1'"
        ).fetchone()[0]

    monkeypatch.setattr(binance_executor, "futures_user_trades", lambda *args: [
        {"commission": "0.40", "commissionAsset": "USDT", "price": "2400"},
    ])
    first = analyze._record_futures_entry_commission(
        13, signal_id, "ETHUSDT", "entry-1", ("k", "s")
    )
    second = analyze._record_futures_entry_commission(
        13, signal_id, "ETHUSDT", "entry-1", ("k", "s")
    )
    assert first == {"recorded": True, "commission": 0.4}
    assert second["duplicate"] is True

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE auto_scan_signals SET realized_pnl=10 WHERE id=?", (signal_id,))
        conn.commit()
    row = analyze.list_auto_scan_sessions(13, "futures")[0]
    assert row["profit"] == pytest.approx(9.6)
    assert row["total"] == pytest.approx(9.6)
    assert row["fees"] == pytest.approx(0.4)


def test_funding_is_folded_into_session_profit_loss_and_is_idempotent(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    analyze.set_auto_scan_market_enabled(11, 111, "futures", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(11, 111, "ETHUSDT", "futures", "SHORT", 80, 6,
                                      "futu-11-1", order_status="placed")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        signal_id = conn.execute(
            "SELECT id FROM auto_scan_signals WHERE plan_id='futu-11-1'"
        ).fetchone()[0]

    monkeypatch.setattr(binance_executor, "futures_income", lambda *args, **kwargs: [
        {"incomeType": "FUNDING_FEE", "income": "2.00", "asset": "USDT",
         "tranId": "fund-1", "time": 1000},
        {"incomeType": "FUNDING_FEE", "income": "-0.50", "asset": "USDT",
         "tranId": "fund-2", "time": 2000},
    ])
    first = analyze._record_futures_funding_for_session(11, signal_id, "ETHUSDT", ("k", "s"))
    second = analyze._record_futures_funding_for_session(11, signal_id, "ETHUSDT", ("k", "s"))
    assert first["inserted"] == 2
    assert second["recorded"] is False
    row = analyze.list_auto_scan_sessions(11, "futures")[0]
    assert row["profit"] == pytest.approx(2.0)
    assert row["loss"] == pytest.approx(-0.5)
    assert row["total"] == pytest.approx(1.5)


def test_funding_without_trading_pnl_still_uses_profit_loss_buckets(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    analyze.set_auto_scan_market_enabled(12, 112, "futures", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(12, 112, "ETHUSDT", "futures", "LONG", 80, 7,
                                      "futu-12-1", order_status="placed")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        signal_id = conn.execute(
            "SELECT id FROM auto_scan_signals WHERE plan_id='futu-12-1'"
        ).fetchone()[0]
    monkeypatch.setattr(binance_executor, "futures_income", lambda *args, **kwargs: [
        {"incomeType": "FUNDING_FEE", "income": "-3.25", "asset": "USDT",
         "tranId": "fund-loss", "time": 1000},
    ])
    analyze._record_futures_funding_for_session(12, signal_id, "ETHUSDT", ("k", "s"))
    row = analyze.list_auto_scan_sessions(12, "futures")[0]
    assert row["profit"] == 0
    assert row["loss"] == pytest.approx(-3.25)
    assert row["total"] == pytest.approx(-3.25)


def test_spot_pnl_replays_previous_buys_weighted_average(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    analyze.set_auto_scan_market_enabled(10, 100, "spot", True, "ETHUSDT", qty="20")
    analyze._record_auto_scan_signal(10, 100, "ETHUSDT", "spot", "BUY", 70, 5,
                                      "spot-10-1", order_status="placed")
    with sqlite3.connect(db) as conn:
        signal_id = conn.execute("SELECT id FROM auto_scan_signals WHERE plan_id='spot-10-1'").fetchone()[0]

    # 1 ETH at 2400 + an earlier/manual 1 ETH at 2500 => inventory average 2450.
    monkeypatch.setattr(binance_executor, "spot_user_trades", lambda keys, symbol, order_id=None, start_time=None: [
        {"orderId": 1, "time": 1, "isBuyer": True, "price": "2400", "qty": "1", "quoteQty": "2400", "commission": "0", "commissionAsset": "USDT"},
        {"orderId": 2, "time": 2, "isBuyer": True, "price": "2500", "qty": "1", "quoteQty": "2500", "commission": "0", "commissionAsset": "USDT"},
        {"orderId": 9003, "time": 3, "isBuyer": False, "price": "2450", "qty": "1", "quoteQty": "2450", "commission": "2.45", "commissionAsset": "USDT"},
    ])
    result = analyze._record_spot_realized_pnl(10, signal_id, "ETHUSDT", "1", "9003", ("k", "s"))
    assert result["recorded"] is True
    assert result["net"] == pytest.approx(-2.45)
