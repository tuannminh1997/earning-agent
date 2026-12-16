"""Regression tests for Phase 4 full-repository audit fixes."""

import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from api import readers as api_readers
from api import server as api_server
from core import analyze
from credentials import auth, key_store
from execution import executor as binance_executor
from storage import evaluation_store
from streams import futures_user_stream, spot_user_stream


@pytest.fixture
def phase4_db(monkeypatch, tmp_path):
    db = str(tmp_path / "phase4_regressions.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(key_store, "DB_PATH", db)
    monkeypatch.setattr(evaluation_store, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    auth.init_auth_db()
    key_store.init_key_db()
    analyze.init_prediction_db()
    analyze.init_auto_scan_db()
    evaluation_store.init_evaluation_db()
    return db


def test_default_binance_endpoints_are_live_production():
    """Binance Demo was removed: production hosts are the code defaults."""
    assert "demo" not in binance_executor.FUTURES_API_BASE
    assert "demo" not in binance_executor.SPOT_API_BASE
    assert futures_user_stream._ws_base("https://fapi.binance.com") == "wss://fstream.binance.com/ws/"
    assert spot_user_stream._ws_base("https://api.binance.com") == "wss://stream.binance.com:9443/ws/"


def test_cancel_waiting_entries_hit_tp_uses_single_chosen_tp(phase4_db, monkeypatch):
    """muc_tieu_chot=TP1 (tp1_share=1.0) cancels at TP1 even when TP2 is higher;
    muc_tieu_chot=TP2 (tp1_share=0.0) waits until TP2."""
    with sqlite3.connect(phase4_db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals "
            "(user_id, chat_id, symbol, exchange_symbol, mode, direction, sent_at, "
            "plan_id, order_status, intent_status, entry_filled, executed_qty, "
            "entry_order_id, tp1, tp2, tp1_share) "
            "VALUES "
            "(7, 7, 'BTCUSDT', 'BTCUSDT', 'futures', 'LONG', '2026-12-01T00:00:00+00:00', "
            "'plan-tp1-choice', 'placed', 'entry_accepted', 0, 0, 'E101', 105.0, 120.0, 1.0), "
            "(7, 7, 'ETHUSDT', 'ETHUSDT', 'futures', 'LONG', '2026-12-01T00:00:00+00:00', "
            "'plan-tp2-choice', 'placed', 'entry_accepted', 0, 0, 'E102', 105.0, 120.0, 0.0)"
        )
        conn.commit()

    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    # Live price is 110: above TP1 (105), below TP2 (120).
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, market="futures": 110.0)
    monkeypatch.setattr(
        binance_executor,
        "cancel_futures_entry_remainder",
        lambda keys, sym, oid: {"confirmed": True, "status": "CANCELED", "executed": 0.0},
    )
    monkeypatch.setattr(binance_executor, "cancel_futures_algo_orders", lambda *a, **k: [])

    out = analyze.cancel_waiting_entries_hit_tp(7)

    assert [item["plan_id"] for item in out["cancelled"]] == ["plan-tp1-choice"]
    assert out["waiting"] == 1
    with sqlite3.connect(phase4_db) as conn:
        s1 = conn.execute(
            "SELECT order_status FROM auto_scan_signals WHERE plan_id='plan-tp1-choice'"
        ).fetchone()[0]
        s2 = conn.execute(
            "SELECT order_status FROM auto_scan_signals WHERE plan_id='plan-tp2-choice'"
        ).fetchone()[0]
    assert s1 == "canceled"
    assert s2 == "placed"


def test_reconcile_futures_sl2_hit_records_sl_reason_and_close_price(phase4_db, monkeypatch):
    """Single-TP2/SL2 plan hitting SL2 while TP2 was cancelled must report SL (not TP2) + close_price."""
    with sqlite3.connect(phase4_db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals "
            "(user_id, chat_id, symbol, exchange_symbol, mode, direction, sent_at, "
            "plan_id, order_status, intent_status, entry_filled, entry_order_id, "
            "entry_price, sl, tp1, tp2, tp1_share, tp2_algo_id, sl2_algo_id) "
            "VALUES (7, 7, 'BTCUSDT', 'BTCUSDT', 'futures', 'LONG', '2026-12-01T00:00:00+00:00', "
            "'futu-sl2-only', 'placed', 'placed', 1, 'E200', 100.0, 95.0, 105.0, 115.0, 0.0, '2002', '2004')"
        )
        conn.commit()

    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(
        binance_executor,
        "futures_entry_state",
        lambda *a, **k: {"status": "FILLED", "executed": 1.0},
    )
    # Both algos disappeared from openAlgoOrders (SL2 filled, TP2 cancelled).
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders", lambda *a, **k: [])
    monkeypatch.setattr(
        binance_executor,
        "futures_algo_order_history",
        lambda *a, **k: [
            {"algoId": 2002, "algoStatus": "CANCELED"},
            {"algoId": 2004, "algoStatus": "FINISHED", "actualOrderId": "9904", "actualPrice": "94.8"},
        ],
    )
    monkeypatch.setattr(
        binance_executor,
        "futures_user_trades",
        lambda keys, sym, oid: [
            {"orderId": int(oid), "qty": "1.0", "price": "94.75", "realizedPnl": "-5.25", "commission": "0.05", "commissionAsset": "USDT"}
        ],
    )
    monkeypatch.setattr(binance_executor, "futures_income", lambda *a, **k: [])
    monkeypatch.setattr(binance_executor, "cancel_futures_algo_orders", lambda *a, **k: [])

    res = analyze.reconcile_futures_plan_protection(7)

    assert res["released"] == 1
    with sqlite3.connect(phase4_db) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id='futu-sl2-only'"
        ).fetchone())
    assert row["order_status"] == "closed"
    assert row["close_reason"] == "SL"
    assert row["close_price"] == pytest.approx(94.75)


def test_ensure_spot_protection_records_sl_fill_and_pnl(phase4_db, monkeypatch):
    """Spot SL fill in ensure_spot_protection records SL reason, close_price, and realized_pnl."""
    with sqlite3.connect(phase4_db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals "
            "(user_id, chat_id, symbol, exchange_symbol, mode, direction, sent_at, "
            "plan_id, order_status, intent_status, entry_filled, entry_order_id, "
            "entry_new_client_order_id, entry_price, sl, tp1, tp1_share, tp_algo_id, list_client_order_id) "
            "VALUES (7, 7, 'ETHUSDT', 'ETHUSDT', 'spot', 'BUY', '1970-01-01T00:00:01+00:00', "
            "'spot-sl-hit', 'placed', 'protected', 1, 'SE10', 'spot-sl-hit-e', 2500.0, 2400.0, 2700.0, 1.0, '501', 'spot-sl-hit-list')"
        )
        conn.commit()

    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(
        binance_executor,
        "spot_order_state",
        lambda *a, **k: {"status": "FILLED", "executed": 0.1},
    )

    def fake_signed(base, api_key, secret, method, path, params):
        coid = str(params.get("origClientOrderId") or "")
        if coid == "spot-sl-hit-tp":
            return {"status": "EXPIRED", "orderId": 701, "orderListId": 501}
        if coid == "spot-sl-hit-sl":
            return {
                "status": "FILLED",
                "orderId": 702,
                "orderListId": 501,
                "executedQty": "0.1",
                "cummulativeQuoteQty": "239.5",
            }
        raise binance_executor.ExecutorError(-2011, "Unknown order")

    monkeypatch.setattr(binance_executor, "signed_request", fake_signed)
    monkeypatch.setattr(
        binance_executor,
        "spot_user_trades",
        lambda keys, sym, start_time=None: [
            {"orderId": "SE10", "time": 1000, "isBuyer": True, "qty": "0.1", "price": "2500", "quoteQty": "250", "commission": "0.25", "commissionAsset": "USDT"},
            {"orderId": "702", "time": 2000, "isBuyer": False, "qty": "0.1", "price": "2395", "quoteQty": "239.5", "commission": "0.2395", "commissionAsset": "USDT"},
        ],
    )

    out = analyze.ensure_spot_protection(7)

    assert out["settled"] == 1
    with sqlite3.connect(phase4_db) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id='spot-sl-hit'"
        ).fetchone())
    assert row["order_status"] == "closed"
    assert row["close_reason"] == "SL"
    assert row["close_price"] == pytest.approx(2395.0)
    assert row["realized_pnl"] == pytest.approx(239.5 - 0.2395 - 250.25)


def test_bnb_fee_conversion_and_pre_plan_spot_inventory_retry(phase4_db, monkeypatch):
    """BNB fees convert via BNBUSDT price, and pre-plan Spot inventory retries full trade history."""
    with sqlite3.connect(phase4_db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals "
            "(user_id, chat_id, symbol, mode, direction, sent_at, plan_id, order_status) "
            "VALUES (7, 7, 'ETHUSDT', 'spot', 'BUY', '1970-01-01T00:00:05+00:00', 'spot-bnb-pre', 'placed')"
        )
        sig_id = conn.execute(
            "SELECT id FROM auto_scan_signals WHERE plan_id='spot-bnb-pre'"
        ).fetchone()[0]
        conn.commit()

    monkeypatch.setattr(analyze, "get_current_price_raw", lambda pair, market="spot": 600.0 if pair == "BNBUSDT" else None)

    def fake_spot_trades(keys, symbol, start_time=None):
        pre_buy = {"orderId": "OLD1", "time": 1000, "isBuyer": True, "qty": "1.0", "price": "2000", "quoteQty": "2000", "commission": "0.001", "commissionAsset": "BNB"}
        plan_buy = {"orderId": "BUY2", "time": 6000, "isBuyer": True, "qty": "1.0", "price": "2200", "quoteQty": "2200", "commission": "0.001", "commissionAsset": "BNB"}
        old_sell = {"orderId": "SELL_OLD", "time": 7000, "isBuyer": False, "qty": "1.0", "price": "2100", "quoteQty": "2100", "commission": "0", "commissionAsset": "USDT"}
        plan_sell = {"orderId": "EXIT2", "time": 8000, "isBuyer": False, "qty": "1.0", "price": "2300", "quoteQty": "2300", "commission": "0.001", "commissionAsset": "BNB"}
        if start_time is not None:
            # Missing pre_buy -> 2.0 sold against 1.0 bought since sent_at!
            return [plan_buy, old_sell, plan_sell]
        return [pre_buy, plan_buy, old_sell, plan_sell]

    monkeypatch.setattr(binance_executor, "spot_user_trades", fake_spot_trades)

    res = analyze._record_spot_realized_pnl(7, sig_id, "ETHUSDT", "BUY2", "EXIT2", ("k", "s"))

    assert res["recorded"] is True
    # Avg cost of 2 ETH = (2000.6 + 2200.6) / 2 = 2100.6; EXIT2 net proceeds = 2300 - 0.6 = 2299.4 -> +198.8
    assert res["net"] == pytest.approx(2299.4 - 2100.6)


def test_agent_count_enforced_server_side_and_scrubs_active_symbols(phase4_db, monkeypatch):
    """Locked agents beyond get_agent_count() cannot be saved via API and are scrubbed on count drop."""
    monkeypatch.setattr(api_server, "_read_api_permissions", lambda uid: {"futures": True, "spot": True})
    monkeypatch.setattr(api_server, "_local_key_state", lambda uid: "ok")
    monkeypatch.setattr(
        analyze,
        "get_binance_symbols",
        lambda market, refresh=False: frozenset({"BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "SOLUSDT"}),
    )
    analyze.set_miniapp_agent_settings(7, "futures", "ToTo", "BTCUSDT", "50", 20, 1.0)
    analyze.set_miniapp_agent_settings(7, "futures", "BoBo", "ETHUSDT", "50", 20, 1.0)
    analyze.set_miniapp_agent_settings(7, "futures", "NiNi", "BNBUSDT", "50", 20, 1.0)
    analyze.set_auto_scan_session_symbols(7, 7, "futures", ["BTCUSDT", "ETHUSDT", "BNBUSDT"], enable_intent=True)

    count = analyze.set_agent_count(2)
    api_server._reset_locked_agent_configs(count)

    cfg = analyze.get_auto_scan_market_settings(7, "futures")
    assert cfg["symbol"] == "BTCUSDT,ETHUSDT"

    err, payload = api_server._save_agent_settings(7, {
        "market": "futures", "agent": "NiNi", "symbol": "BNB", "leverage": 20, "qty": 50,
    })
    assert payload is None
    assert err == "Agent chưa được kích hoạt."


def test_capital_preview_cache_key_distinguishes_agents():
    k1 = api_server._capital_preview_cache_key(7, "futures", "ToTo", "BTCUSDT", "100", "20")
    k2 = api_server._capital_preview_cache_key(7, "futures", "BoBo", "BTCUSDT", "100", "20")
    assert k1 != k2


def test_remove_whitelist_user_stops_streams_with_existing_keys(phase4_db, monkeypatch):
    auth.add_whitelist_user(55, "alice")
    key_store.save_api_keys(55, "APIKEY" + "a" * 24, "SECRET" + "b" * 24)
    stopped: list[tuple] = []
    monkeypatch.setattr(
        futures_user_stream,
        "stop_futures_user_stream",
        lambda uid, keys=None: stopped.append(("futures", uid, keys)),
    )
    monkeypatch.setattr(
        spot_user_stream,
        "stop_spot_user_stream",
        lambda uid, keys=None: stopped.append(("spot", uid, keys)),
    )

    auth.remove_whitelist_user(55)

    assert len(stopped) == 2
    assert stopped[0][0] == "futures" and stopped[0][1] == 55 and stopped[0][2] is not None
    assert stopped[1][0] == "spot" and stopped[1][1] == 55 and stopped[1][2] is not None
    assert key_store.get_api_keys(55) is None


def test_pnl_detail_folds_funding_and_pnl_series_handles_vn_offset(phase4_db):
    vn = timezone(timedelta(hours=7))
    today_vn = datetime.now(vn).replace(hour=1, minute=30, second=0, microsecond=0)
    ts_ms = int(today_vn.timestamp() * 1000)
    with sqlite3.connect(phase4_db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals "
            "(user_id, chat_id, symbol, mode, direction, sent_at, closed_at, plan_id, "
            "order_status, intent_status, realized_pnl, entry_commission) "
            "VALUES (7, 7, 'BTCUSDT', 'futures', 'LONG', ?, ?, 'p-vn-1', 'closed', 'closed', 10.0, 0.5)",
            (today_vn.isoformat(), today_vn.isoformat()),
        )
        conn.execute(
            "INSERT INTO auto_scan_session_income "
            "(session_id, user_id, symbol, income_type, tran_id, income, asset, income_time) "
            "VALUES (1, 7, 'BTCUSDT', 'FUNDING_FEE', 'f-1', -1.5, 'USDT', ?)",
            (ts_ms,),
        )
        conn.commit()

    detail = api_readers._read_pnl_detail(7, "futures", 1000.0)
    series = api_readers._read_pnl_series(7, "futures", limit=7)

    # 10.0 - 0.5 - 1.5 = 8.0 across today, 7d, all, and _read_pnl_series!
    assert detail["today"]["pnl"] == pytest.approx(8.0)
    assert detail["7d"]["pnl"] == pytest.approx(8.0)
    assert detail["all"]["pnl"] == pytest.approx(8.0)
    assert series == [{"day": today_vn.date().isoformat(), "value": 8.0}]


def test_evaluation_store_tracks_spot_buy_and_enforces_entry_deadline(phase4_db, monkeypatch):
    created = datetime.now(timezone.utc) - timedelta(hours=31)
    case_id = evaluation_store.save_evaluation_case(
        created_at=created,
        user_id=7,
        chat_id=7,
        source="autoscan",
        symbol="ETHUSDT",
        mode="spot",
        pipeline_phase="final",
        final_result="BUY",
        current_price=2500.0,
        planner_direction="BUY",
        entry_low=2480.0,
        entry_high=2490.0,
        sl=2400.0,
        tp1=2650.0,
        market_packet="pkt",
        planner_output="{}",
        public_output="ok",
    )

    # Candle touching entry ONLY AFTER the 24h Spot entry_deadline must NOT fill the plan.
    c1_ms = int((created + timedelta(hours=1)).timestamp() * 1000)
    late_ms = int((created + timedelta(hours=28)).timestamp() * 1000)
    monkeypatch.setattr(
        evaluation_store,
        "_fetch_klines",
        lambda sym, interval, start_ms, end_ms, mode: [
            [c1_ms, "2510", "2520", "2500", "2515"],
            [late_ms, "2485", "2660", "2480", "2655"],
        ],
    )

    evaluation_store.update_evaluation_tracking()

    with sqlite3.connect(phase4_db) as conn:
        outcome, status = conn.execute(
            "SELECT outcome, tracking_status FROM evaluation_cases WHERE id=?",
            (case_id,),
        ).fetchone()
    assert outcome == "EXPIRED_NO_ENTRY"
    assert status == "CLOSED"


def test_stream_dedup_keys_distinguish_same_millisecond_status_changes():
    e_new = {"e": "ORDER_TRADE_UPDATE", "E": 1700000000123, "o": {"i": 99, "X": "NEW", "x": "NEW"}}
    e_fill = {"e": "ORDER_TRADE_UPDATE", "E": 1700000000123, "o": {"i": 99, "X": "FILLED", "x": "TRADE", "t": 555}}
    assert futures_user_stream._dedup_key(e_new) != futures_user_stream._dedup_key(e_fill)

    s_new = {"e": "executionReport", "i": 88, "X": "NEW", "x": "NEW", "E": 1700000000123}
    s_fill = {"e": "executionReport", "i": 88, "X": "FILLED", "x": "TRADE", "t": 444, "E": 1700000000123}
    assert spot_user_stream._dedup_key(s_new) != spot_user_stream._dedup_key(s_fill)
