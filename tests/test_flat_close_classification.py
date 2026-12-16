"""Flat-position close classification + real PnL (manual close on the exchange).

Bug context: when the user closed a SHORT manually on Binance, the plan's TP/SL algos were
merely CANCELED, the protection loop saw a flat position and wrote
`close_reason = RECOVERY_POSITION_FLAT` with no `close_price`/`realized_pnl`. The close message
then showed only the entry fee (−0.02 USDT) while Binance showed +2.x USDT.
"""

import sqlite3

import pytest

from core import analyze
from execution import executor as binance_executor
from trading.pnl import resolve_futures_flat_close


@pytest.fixture
def flat_db(monkeypatch, tmp_path):
    db = str(tmp_path / "flat_close.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, exchange_symbol, mode, "
            "direction, sent_at, plan_id, order_status, intent_status, entry_filled, entry_order_id, "
            "entry_price, entry_commission, sl, tp1, tp2, qty, tp_algo_id, sl_algo_id, "
            "tp_client_algo_id, sl_client_algo_id) "
            "VALUES (9, 9, 'BTCUSDT', 'BTCUSDT', 'futures', 'SHORT', '2026-12-14T23:05:44+00:00', "
            "'flat-plan-1', 'placed', 'placed', 1, 'E1', 45500, 0.0182, 46890, 43600, 42750, '100', "
            "'A1', 'A2', 'flat-plan-1-tp', 'flat-plan-1-sl')"
        )
        conn.commit()
    return db


def _row(db, plan_id="flat-plan-1"):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id=?", (plan_id,)).fetchone())


def test_manual_close_is_classified_and_its_real_pnl_recorded(flat_db, monkeypatch):
    entry_fill = {"orderId": "E1", "time": 1000, "side": "SELL", "positionSide": "SHORT",
                  "price": "45500", "qty": "0.002", "realizedPnl": "0",
                  "commission": "0.0182", "commissionAsset": "USDT"}
    exit_fill = {"orderId": "X1", "time": 2000, "side": "BUY", "positionSide": "SHORT",
                 "price": "44171.5", "qty": "0.002", "realizedPnl": "2.657",
                 "commission": "0.04417", "commissionAsset": "USDT"}

    def fake_trades(keys, symbol, order_id=None):
        if order_id in (None, ""):
            return [entry_fill, exit_fill]
        return {"E1": [entry_fill], "X1": [exit_fill]}.get(str(order_id), [])

    monkeypatch.setattr(binance_executor, "futures_user_trades", fake_trades)
    monkeypatch.setattr(binance_executor, "futures_algo_order_history", lambda *a, **k: [
        {"algoId": "A1", "clientAlgoId": "flat-plan-1-tp", "orderType": "TAKE_PROFIT_MARKET",
         "algoStatus": "CANCELED", "actualOrderId": ""},
        {"algoId": "A2", "clientAlgoId": "flat-plan-1-sl", "orderType": "STOP_MARKET",
         "algoStatus": "CANCELED", "actualOrderId": ""},
    ])

    row = _row(flat_db)
    resolved = resolve_futures_flat_close(
        9, row["id"], "BTCUSDT", "SHORT", ("k", "s"),
        entry_order_id="E1", plan_id="flat-plan-1", algo_ids=("A1", "A2"))

    assert resolved["reason"] == "MANUAL"
    assert resolved["close_price"] == pytest.approx(44171.5)
    assert resolved["recorded"] is True
    after = _row(flat_db)
    assert after["realized_pnl"] == pytest.approx(2.657 - 0.04417)
    assert "X1" in after["pnl_order_ids"]


def test_tp_hit_is_classified_and_marks_the_leg_filled(flat_db, monkeypatch):
    exit_fill = {"orderId": "T1", "time": 2000, "side": "BUY", "positionSide": "SHORT",
                 "price": "43590", "qty": "0.002", "realizedPnl": "3.8",
                 "commission": "0.04", "commissionAsset": "USDT"}

    def fake_trades(keys, symbol, order_id=None):
        return [exit_fill] if str(order_id) == "T1" else []

    monkeypatch.setattr(binance_executor, "futures_user_trades", fake_trades)
    monkeypatch.setattr(binance_executor, "futures_algo_order_history", lambda *a, **k: [
        {"algoId": "A1", "clientAlgoId": "flat-plan-1-tp", "orderType": "TAKE_PROFIT_MARKET",
         "algoStatus": "FINISHED", "actualOrderId": "T1"},
        {"algoId": "A2", "clientAlgoId": "flat-plan-1-sl", "orderType": "STOP_MARKET",
         "algoStatus": "CANCELED", "actualOrderId": ""},
    ])

    row = _row(flat_db)
    resolved = resolve_futures_flat_close(
        9, row["id"], "BTCUSDT", "SHORT", ("k", "s"),
        entry_order_id="E1", plan_id="flat-plan-1", algo_ids=("A1", "A2"))

    assert resolved["reason"] == "TP1"
    assert resolved["close_price"] == pytest.approx(43590)
    after = _row(flat_db)
    assert after["tp1_filled"] == 1
    assert after["realized_pnl"] == pytest.approx(3.8 - 0.04)


def test_an_old_plan_tp_that_closed_this_plan_is_classified_as_orphan(flat_db, monkeypatch):
    """Real incident: `futu-btc-...-49-tp2` (old deleted plan) fired and closed plan #2."""
    entry_fill = {"orderId": "E1", "time": 1000, "side": "SELL", "positionSide": "SHORT",
                  "price": "45500", "qty": "0.002", "realizedPnl": "0",
                  "commission": "0.0182", "commissionAsset": "USDT"}
    exit_fill = {"orderId": "X1", "time": 2000, "side": "BUY", "positionSide": "SHORT",
                 "price": "44171.5", "qty": "0.002", "realizedPnl": "2.657",
                 "commission": "0.04417", "commissionAsset": "USDT"}

    def fake_trades(keys, symbol, order_id=None):
        if order_id in (None, ""):
            return [entry_fill, exit_fill]
        return {"E1": [entry_fill], "X1": [exit_fill]}.get(str(order_id), [])

    monkeypatch.setattr(binance_executor, "futures_user_trades", fake_trades)
    monkeypatch.setattr(binance_executor, "futures_algo_order_history", lambda *a, **k: [
        {"algoId": "A1", "clientAlgoId": "flat-plan-1-tp", "orderType": "TAKE_PROFIT_MARKET",
         "algoStatus": "CANCELED", "actualOrderId": ""},
        {"algoId": "A2", "clientAlgoId": "flat-plan-1-sl", "orderType": "STOP_MARKET",
         "algoStatus": "CANCELED", "actualOrderId": ""},
        {"algoId": "OLD", "clientAlgoId": "futu-btc-5920124635-49-tp2",
         "orderType": "TAKE_PROFIT_MARKET", "algoStatus": "FINISHED",
         "actualOrderId": "X1", "triggerPrice": "44165.20"},
    ])

    row = _row(flat_db)
    resolved = resolve_futures_flat_close(
        9, row["id"], "BTCUSDT", "SHORT", ("k", "s"),
        entry_order_id="E1", plan_id="flat-plan-1", algo_ids=("A1", "A2"))

    assert resolved["reason"] == "ORPHAN_TP"
    assert resolved["close_price"] == pytest.approx(44171.5)
    assert resolved["recorded"] is True
    after = _row(flat_db)
    assert after["realized_pnl"] == pytest.approx(2.657 - 0.04417)


def test_stale_futures_algos_of_old_plans_are_canceled_and_live_ones_kept(flat_db, monkeypatch):
    from trading.protection import cancel_stale_futures_algos

    canceled: list[str] = []

    def fake_cancel(keys, symbol, ids):
        canceled.extend(ids)
        return [{"algo_id": algo_id} for algo_id in ids]

    monkeypatch.setattr(binance_executor, "open_futures_algo_orders", lambda keys, symbol: [
        {"algoId": "A1", "clientAlgoId": "flat-plan-1-tp"},          # live plan → keep
        {"algoId": "OLD", "clientAlgoId": "futu-btc-5920124635-49-tp2"},  # old plan → cancel
        {"algoId": "N", "clientAlgoId": "my-manual-tp"},             # not bot-shaped → keep
    ])
    monkeypatch.setattr(binance_executor, "cancel_futures_algo_orders", fake_cancel)

    stale = cancel_stale_futures_algos(9, "BTCUSDT", ("k", "s"))
    assert stale == ["OLD"]
    assert canceled == ["OLD"]


def test_unattributed_flat_keeps_the_fallback_reason(flat_db, monkeypatch):
    monkeypatch.setattr(binance_executor, "futures_user_trades", lambda *a, **k: [])
    monkeypatch.setattr(binance_executor, "futures_algo_order_history", lambda *a, **k: [])
    row = _row(flat_db)
    resolved = resolve_futures_flat_close(
        9, row["id"], "BTCUSDT", "SHORT", ("k", "s"),
        entry_order_id="E1", plan_id="flat-plan-1", algo_ids=())
    assert resolved["reason"] is None
    assert resolved["close_price"] is None


def test_close_message_uses_the_real_reason_not_a_generic_flat_label():
    from scheduler.miniapp_telegram import format_plan_close_notification

    manual = format_plan_close_notification({
        "close_reason": "MANUAL", "pnl": 2.59, "direction": "SHORT",
        "symbol": "BTCUSDT", "agent": "ToTo", "entry": 45500, "exit": 44171.5,
    })
    assert "Đóng plan — đóng tay trên sàn" in manual
    assert "📈 PnL: +2.59 USDT" in manual

    sl = format_plan_close_notification({
        "close_reason": "SL", "pnl": -1.5, "direction": "LONG",
        "symbol": "BTCUSDT", "agent": "ToTo", "entry": 100, "exit": 95,
    })
    assert "Đóng plan — SL khớp" in sl

    orphan = format_plan_close_notification({
        "close_reason": "ORPHAN_TP", "pnl": 2.59, "direction": "SHORT",
        "symbol": "BTCUSDT", "agent": "ToTo", "entry": 45500, "exit": 44171.5,
    })
    assert "Đóng plan — TP của lệnh cũ khớp" in orphan


@pytest.fixture
def spot_db(monkeypatch, tmp_path):
    db = str(tmp_path / "spot_close.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, exchange_symbol, mode, "
            "direction, sent_at, plan_id, order_status, intent_status, entry_filled, "
            "entry_order_id, entry_new_client_order_id, entry_price, sl, tp1, tp2, tp1_share, "
            "qty, tp_client_algo_id, list_client_order_id, tp2_list_client_order_id) "
            "VALUES (9, 9, 'ETHUSDT', 'ETHUSDT', 'spot', 'BUY', '1970-01-01T00:00:01+00:00', "
            "'spot-eth-9-1', 'placed', 'protected', 1, 'SE1', 'spot-eth-9-1-e', 2700, 2650, 2800, "
            "NULL, 1.0, 0.01, 'spot-eth-9-1-tp', 'spot-eth-9-1-list', NULL)"
        )
        conn.commit()
    return db


def _spot_manual_trades(monkeypatch):
    from execution import executor as binance_executor

    entry_fill = {"orderId": "SE1", "time": 1000, "isBuyer": True, "qty": "0.01",
                  "price": "2700", "quoteQty": "27", "commission": "0.027",
                  "commissionAsset": "USDT"}
    exit_fill = {"orderId": "SX1", "time": 2000, "isBuyer": False, "qty": "0.01",
                 "price": "2750", "quoteQty": "27.5", "commission": "0.0275",
                 "commissionAsset": "USDT"}

    def fake_trades(keys, symbol, order_id=None, start_time=None):
        if order_id not in (None, ""):
            return {"SE1": [entry_fill], "SX1": [exit_fill]}.get(str(order_id), [])
        return [entry_fill, exit_fill]

    monkeypatch.setattr(binance_executor, "spot_user_trades", fake_trades)
    return entry_fill, exit_fill


def test_spot_manual_sell_is_classified_and_its_real_pnl_recorded(spot_db, monkeypatch):
    from trading.pnl import resolve_spot_flat_close
    from execution import executor as binance_executor

    _spot_manual_trades(monkeypatch)
    monkeypatch.setattr(binance_executor, "spot_order_state_by_id",
                        lambda *a, **k: {"client_order_id": "manual-app-order"})

    with sqlite3.connect(spot_db) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id='spot-eth-9-1'").fetchone())
    resolved = resolve_spot_flat_close(
        9, row["id"], "ETHUSDT", ("k", "s"), entry_order_id="SE1",
        plan_id="spot-eth-9-1", qty=0.01)

    assert resolved["reason"] == "MANUAL"
    assert resolved["close_price"] == pytest.approx(2750)
    assert resolved["recorded"] is True
    with sqlite3.connect(spot_db) as conn:
        conn.row_factory = sqlite3.Row
        after = dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id='spot-eth-9-1'").fetchone())
    assert after["realized_pnl"] == pytest.approx(27.5 - 0.0275 - (27 + 0.027))
    assert "SX1" in after["pnl_order_ids"]


def test_spot_old_plan_oco_sell_is_classified_as_orphan(spot_db, monkeypatch):
    from trading.pnl import resolve_spot_flat_close
    from execution import executor as binance_executor

    _spot_manual_trades(monkeypatch)
    monkeypatch.setattr(binance_executor, "spot_order_state_by_id",
                        lambda *a, **k: {"client_order_id": "spot-eth-9-49-tp"})

    with sqlite3.connect(spot_db) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id='spot-eth-9-1'").fetchone())
    resolved = resolve_spot_flat_close(
        9, row["id"], "ETHUSDT", ("k", "s"), entry_order_id="SE1",
        plan_id="spot-eth-9-1", qty=0.01)

    assert resolved["reason"] == "ORPHAN_TP"
    assert resolved["close_price"] == pytest.approx(2750)


def test_stale_spot_ocos_of_old_plans_are_canceled_and_live_ones_kept(spot_db, monkeypatch):
    from trading.protection import cancel_stale_spot_ocos
    from execution import executor as binance_executor

    canceled: list[str] = []

    def fake_cancel(base, api_key, secret, symbol, order_list_id=None,
                    list_client_order_id=None):
        canceled.append(list_client_order_id)
        return {"status": "CANCELED"}

    monkeypatch.setattr(binance_executor, "open_spot_oco_lists", lambda keys, symbol: [
        {"orderListId": 11, "listClientOrderId": "spot-eth-9-1-list"},   # live plan → keep
        {"orderListId": 12, "listClientOrderId": "spot-eth-9-49-list2"},  # old plan → cancel
        {"orderListId": 13, "listClientOrderId": "user-manual-list"},   # non-bot → keep
    ])
    monkeypatch.setattr(binance_executor, "spot_cancel_oco", fake_cancel)

    stale = cancel_stale_spot_ocos(9, "ETHUSDT", ("k", "s"))
    assert stale == ["spot-eth-9-49-list2"]
    assert canceled == ["spot-eth-9-49-list2"]


def test_ensure_spot_protection_closes_plan_when_coins_were_sold_manually(
        spot_db, monkeypatch):
    from credentials import key_store
    from execution import executor as binance_executor

    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    _spot_manual_trades(monkeypatch)
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a, **k: {"status": "FILLED", "executed": 0.01})
    monkeypatch.setattr(binance_executor, "spot_pending_state",
                        lambda *a, **k: {"alive": False, "list_id": None})
    monkeypatch.setattr(binance_executor, "spot_protection_state",
                        lambda *a, **k: {"alive": False, "filled": [],
                                          "missing": ["tp1", "sl1"], "unknown": False,
                                          "complete": False})
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *a, **k: {"status": "GONE"})
    monkeypatch.setattr(
        binance_executor, "attach_spot_oco",
        lambda *a, **k: (_ for _ in ()).throw(
            binance_executor.ExecutorError(-4164, "không đủ coin để gắn TP/SL")))
    monkeypatch.setattr(binance_executor, "spot_base_availability",
                        lambda keys, symbol: {"free": 0.0, "min_qty": 0.001, "base_asset": "ETH"})
    monkeypatch.setattr(binance_executor, "spot_order_state_by_id",
                        lambda *a, **k: {"client_order_id": "manual-app-order"})

    payload = analyze.ensure_spot_protection(9)

    assert payload["settled"] == 1, payload
    with sqlite3.connect(spot_db) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id='spot-eth-9-1'").fetchone())
    assert row["order_status"] == "closed"
    assert row["close_reason"] == "MANUAL"
    assert row["close_price"] == pytest.approx(2750)
    assert row["realized_pnl"] == pytest.approx(27.5 - 0.0275 - (27 + 0.027))
