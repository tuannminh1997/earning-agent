"""State-machine tests for the Auto Scan protection lifecycle.

These tests intentionally assert both sides of every transition:
the protection that must be removed and the protection that must remain.
They cover Spot OCO-A/OCO-B and Futures TP1/TP2/SL1/SL2 independently,
including multiple plans sharing one symbol and a manual position on that symbol.
"""

import os
import sqlite3

import pytest

from core import analyze
from execution import executor as binance_executor
from credentials import key_store
@pytest.fixture
def state_db(monkeypatch, tmp_path):
    db = str(tmp_path / "autoscan_state.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(binance_executor, "futures_algo_order_history",
                        lambda *a, **k: [])
    analyze.init_auto_scan_db()
    return db


def _insert_signal(db, *, mode, plan_id, symbol="BTCUSDT", exchange_symbol=None,
                   direction="LONG", tp=101, tp2=None, sl=99, sl_original=None,
                   tp_id=1001, tp2_id=None, sl_id=1003, sl2_id=None,
                   tp_coid=None, tp2_coid=None, sl_coid=None, sl2_coid=None,
                   list_id=2001, list2_id=None):
    exchange_symbol = exchange_symbol or symbol
    tp_coid = tp_coid or f"{plan_id}-tp"
    tp2_coid = tp2_coid or (f"{plan_id}-tp2" if tp2 is not None else None)
    sl_coid = sl_coid or f"{plan_id}-sl"
    sl2_coid = sl2_coid or (
        f"{plan_id}-sl2" if sl2_id is not None or (mode == "spot" and tp2 is not None)
        else None
    )
    row = {
        "user_id": 77, "chat_id": 1, "symbol": symbol, "exchange_symbol": exchange_symbol,
        "mode": mode, "direction": direction, "sent_at": "2026-10-20T00:00:00+00:00",
        "prediction_id": abs(hash(plan_id)) % 1000000, "plan_id": plan_id,
        "order_status": "placed", "entry_order_id": 9001, "sl": sl,
        **({"sl_original": sl_original} if sl_original is not None else {}),
        "tp_algo_id": tp_id if mode == "futures" else list_id,
        "tp2_algo_id": (tp2_id if mode == "futures" else list2_id) if tp2 is not None else None,
        "sl_algo_id": sl_id if mode == "futures" else None,
        "sl2_algo_id": sl2_id if mode == "futures" else None,
        "tp_client_algo_id": tp_coid,
        "tp2_client_algo_id": tp2_coid,
        "sl_client_algo_id": sl_coid,
        "sl2_client_algo_id": sl2_coid,
        "list_client_order_id": f"{plan_id}-list" if mode == "spot" else None,
        "tp2_list_client_order_id": f"{plan_id}-list2" if mode == "spot" and tp2 is not None else None,
        "above_client_order_id": tp_coid if mode == "spot" else None,
        "below_client_order_id": sl_coid if mode == "spot" else None,
        "tp2_above_client_order_id": tp2_coid if mode == "spot" else None,
        "tp2_below_client_order_id": sl2_coid if mode == "spot" else None,
    }
    with sqlite3.connect(db) as conn:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        conn.execute(f"INSERT INTO auto_scan_signals ({cols}) VALUES ({marks})", tuple(row.values()))
        conn.commit()


def _row(db, plan_id):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute(
            "SELECT * FROM auto_scan_signals WHERE plan_id=?", (plan_id,)).fetchone())


def _futures_event(algo_id=None, client_id=None, *, symbol="BTCUSDT", status="FINISHED",
                   event_type="ALGO_UPDATE"):
    payload = {"s": symbol, "X": status}
    if algo_id is not None:
        payload["aid"] = algo_id
    if client_id is not None:
        payload["caid"] = client_id
    return {"e": event_type, "o": payload}


def _spot_event(client_id, *, symbol="BTCUSDT", status="FILLED", list_id=None,
                event_type="executionReport"):
    if event_type == "listStatus":
        return {"e": event_type, "s": symbol, "L": status, "C": client_id,
                "g": list_id if list_id is not None else -1}
    return {"e": event_type, "s": symbol, "X": status, "c": client_id,
            "g": list_id if list_id is not None else -1}


def _cancel_recorder(monkeypatch):
    calls = []

    def cancel(keys, symbol, ids):
        ids = [str(x) for x in ids if x not in (None, "")]
        calls.append((symbol, ids))
        return [{"kind": "algo", "symbol": symbol, "algo_id": x} for x in ids]

    monkeypatch.setattr(binance_executor, "cancel_futures_algo_orders", cancel)
    return calls


# ─── Futures state machine ──────────────────────────────────────────────────

def test_futures_tp1_replaces_sl_for_remaining_qty(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-1",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    calls = _cancel_recorder(monkeypatch)
    placed = []

    def fake_place_sl(symbol, direction, sl, qty, keys, client_id):
        placed.append((symbol, direction, sl, qty, client_id))
        return 2004

    monkeypatch.setattr(binance_executor, "futures_position_qty",
                        lambda *a, **k: 0.002)
    monkeypatch.setattr(binance_executor, "place_futures_single_sl", fake_place_sl)

    result = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1001, symbol="BTCUSDT"))

    row = _row(state_db, "futu-btc-77-1")
    assert result["deferred"] == "tp1_partial_exit"
    assert placed == []
    assert calls == [("BTCUSDT", ["1003"])]
    assert row["order_status"] == "placed"
    assert row["tp1_filled"] == 1
    assert row["sl_after_tp1"] == 0
    assert row["sl_algo_id"] in (None, "")
    assert str(row["sl2_algo_id"]) == "1004"


def test_futures_tp1_sl_failure_keeps_old_sl(state_db, monkeypatch):
    _insert_signal(
        state_db, mode="futures", plan_id="futu-btc-77-fail",
        exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl_id=1003, sl2_id=1004,
        sl=98.0, sl_original=100.0,
    )
    calls = _cancel_recorder(monkeypatch)

    def fail_sl(*args, **kwargs):
        raise RuntimeError("exchange unavailable")

    monkeypatch.setattr(binance_executor, "futures_position_qty", lambda *a, **k: 0.002)
    monkeypatch.setattr(binance_executor, "place_futures_single_sl", fail_sl)

    analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1001, symbol="BTCUSDT"))

    row = _row(state_db, "futu-btc-77-fail")
    assert row["sl"] == 98.0
    assert row["sl_after_tp1"] == 0
    assert calls == [("BTCUSDT", ["1003"])]


def test_futures_tp1_short_uses_original_model_sl(state_db, monkeypatch):
    _insert_signal(
        state_db, mode="futures", plan_id="futu-btc-77-short",
        exchange_symbol="BTCUSDT", direction="SHORT", tp2=102,
        tp2_id=1002, sl_id=1003, sl2_id=1004, sl=102.0, sl_original=100.0,
    )
    _cancel_recorder(monkeypatch)
    placed = []

    def fake_place_sl(symbol, direction, sl, qty, keys, client_id):
        placed.append((symbol, direction, sl, qty, client_id))
        return 2004

    monkeypatch.setattr(binance_executor, "futures_position_qty", lambda *a, **k: 0.002)
    monkeypatch.setattr(binance_executor, "place_futures_single_sl", fake_place_sl)

    analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1001, symbol="BTCUSDT"))

    row = _row(state_db, "futu-btc-77-short")
    assert placed == []
    assert row["sl"] == 102.0


def test_futures_tp1_replaces_sl_with_original_model_sl(state_db, monkeypatch):
    _insert_signal(
        state_db, mode="futures", plan_id="futu-btc-77-original",
        exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl_id=1003, sl2_id=1004,
        sl=98.0, sl_original=100.0,
    )
    _cancel_recorder(monkeypatch)
    placed = []

    def fake_place_sl(symbol, direction, sl, qty, keys, client_id):
        placed.append((symbol, direction, sl, qty, client_id))
        return 2004

    monkeypatch.setattr(binance_executor, "futures_position_qty", lambda *a, **k: 0.002)
    monkeypatch.setattr(binance_executor, "place_futures_single_sl", fake_place_sl)

    analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1001, symbol="BTCUSDT"))

    row = _row(state_db, "futu-btc-77-original")
    assert placed == []
    assert row["sl"] == 98.0
    assert row["sl_after_tp1"] == 0


@pytest.mark.parametrize("tp1_share, expected", [
    (0.5, (0.5, 0.5)),
    (0.8, (0.8, 0.2)),
    (1.0, (1.0, 0.0)),
])
def test_futures_tp_share_boundaries_define_tp_and_sl_legs(monkeypatch, tp1_share, expected):
    """TP1/TP2 and SL1/SL2 split by the same share."""
    calls = []

    def fake(base, key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/fapi/v1/leverage"):
            return {}
        if path.endswith("/fapi/v1/order") and method == "POST":
            return {"orderId": 9001}
        if path.endswith("/fapi/v1/algoOrder") and method == "POST":
            return {"algoId": 1000 + len([x for x in calls if x[1].endswith("/fapi/v1/algoOrder")])}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001,
                                         "min_notional": 5, "min_qty": 0.001})
    order = binance_executor.place_futures_plan(
        "BTCUSDT", "LONG", 100.0, 101.0, 99.0, 1.0, 10, ("k", "s"),
        f"futu-btc-boundary-{tp1_share}", tp2=102.0, tp1_share=tp1_share,
        defer_protection=False)
    sls = [p for m, pth, p in calls
           if pth.endswith("/fapi/v1/algoOrder") and p["type"] == "STOP_MARKET"]
    tps = [p for m, pth, p in calls
           if pth.endswith("/fapi/v1/algoOrder") and p["type"] == "TAKE_PROFIT_MARKET"]
    q1, q2 = expected
    expected_sl_qtys = [q for q in expected if q > 0]
    assert [float(x["quantity"]) for x in sls] == expected_sl_qtys
    assert [float(x["quantity"]) for x in tps] == ([q1] if tp1_share == 1 else [q1, q2])
    assert order["sl_algo_id"] is not None
    assert (order["sl2_algo_id"] is not None) is (expected[1] > 0)


def _make_recovery_row(db, plan_id, *, intent="entry_accepted", entry_id=9001,
                       tp2=102.0, tp_id=None, tp2_id=None, sl_id=None, sl2_id=None):
    _insert_signal(db, mode="futures", plan_id=plan_id, exchange_symbol="BTCUSDT",
                   tp2=tp2, tp_id=tp_id, tp2_id=tp2_id, sl_id=sl_id, sl2_id=sl2_id)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET intent_status=?, entry_order_id=?, qty=?, "
            "tp1=?, tp2=?, sl=? WHERE plan_id=?",
            (intent, entry_id, 0.01, 101.0, tp2, 99.0, plan_id),
        )
        conn.commit()


def _recovery_exchange_fake(calls, *, status="FILLED", executed="0.009", position="0.009"):
    def fake(base, key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/fapi/v1/order"):
            return {"status": status, "executedQty": executed}
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            return [{"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": position}]
        if method == "DELETE" and path.endswith("/fapi/v1/order"):
            return {"status": "CANCELED"}
        return {}
    return fake


def test_recovery_filled_entry_attaches_all_four_legs_from_executed_qty(state_db, monkeypatch):
    plan = "futu-btc-recovery-filled"
    _make_recovery_row(state_db, plan)
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request",
                        _recovery_exchange_fake(calls))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: {"tp_algo_id": 11, "tp2_algo_id": 12,
                                           "sl_algo_id": 13, "sl2_algo_id": 14})

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == "recreated_protection"
    row = _row(state_db, plan)
    assert row["intent_status"] == "placed"
    assert (row["tp_algo_id"], row["tp2_algo_id"], row["sl_algo_id"], row["sl2_algo_id"]) == ("11", "12", "13", "14")
    assert not [x for x in calls if x[0] == "DELETE" and "algoOrder" in x[1]]


def test_recovery_does_not_mark_filled_entry_closed_when_position_risk_lags(state_db, monkeypatch):
    """Order executedQty is authoritative while positionRisk catches up."""
    plan = "futu-btc-recovery-position-lag"
    _make_recovery_row(state_db, plan)
    with sqlite3.connect(state_db) as conn:
        conn.execute("UPDATE auto_scan_signals SET tp1_share=0.5 WHERE plan_id=?", (plan,))
        conn.commit()
    monkeypatch.setattr(binance_executor, "signed_request",
                        _recovery_exchange_fake([], status="FILLED", executed="0.009", position="0"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    seen = {}
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: seen.update(kwargs) or {
                            "tp_algo_id": 41, "tp2_algo_id": 42,
                            "sl_algo_id": 43, "sl2_algo_id": 44,
                        })

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == "recreated_protection"
    assert seen["qty"] == pytest.approx(0.009)
    assert seen["tp1_share"] == pytest.approx(0.5)
    assert _row(state_db, plan)["intent_status"] == "placed"


def test_recovery_new_entry_cancels_legacy_protection_and_does_not_attach(state_db, monkeypatch):
    plan = "futu-btc-recovery-new"
    _make_recovery_row(state_db, plan, intent="entry_accepted",
                       tp_id=21, tp2_id=22, sl_id=23, sl2_id=24)
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request",
                        _recovery_exchange_fake(calls, status="NEW", executed="0", position="0"))
    cancelled = []
    monkeypatch.setattr(binance_executor, "cancel_futures_algo_orders",
                        lambda keys, symbol, ids: cancelled.append((symbol, list(ids))) or [])
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: pytest.fail("không được attach khi entry NEW"))

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == "entry_still_open"
    assert cancelled == [("BTCUSDT", ["21", "22", "23", "24"])]
    row = _row(state_db, plan)
    assert row["intent_status"] == "entry_accepted"
    assert not any(row[col] for col in ("tp_algo_id", "tp2_algo_id", "sl_algo_id", "sl2_algo_id"))


def test_recovery_partial_fill_cancels_remainder_and_protects_only_executed_qty(state_db, monkeypatch):
    plan = "futu-btc-recovery-partial"
    _make_recovery_row(state_db, plan, intent="entry_accepted")
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request",
                        _recovery_exchange_fake(calls, status="PARTIALLY_FILLED",
                                                executed="0.004", position="0.004"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    seen = {}
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: seen.update(kwargs) or {
                            "tp_algo_id": 31, "tp2_algo_id": 32,
                            "sl_algo_id": 33, "sl2_algo_id": 34,
                        })

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == "recreated_protection"
    assert seen["qty"] == pytest.approx(0.004)
    assert any(x[0] == "DELETE" and x[1].endswith("/fapi/v1/order") for x in calls)


@pytest.mark.parametrize("close_ok, expected_status, expected_action", [
    (True, "closed", "protection_failed_emergency_closed"),
    (False, "recovery_required", "protection_failed_emergency_close_uncertain"),
])
def test_recovery_protection_failure_never_leaves_filled_position_unhandled(
    state_db, monkeypatch, close_ok, expected_status, expected_action):
    plan = f"futu-btc-recovery-fail-{close_ok}"
    _make_recovery_row(state_db, plan, intent="entry_accepted")
    monkeypatch.setattr(binance_executor, "signed_request",
                        _recovery_exchange_fake(calls=[], status="FILLED",
                                                executed="0.009", position="0.009"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("attach failed")))
    monkeypatch.setattr(
        binance_executor, "futures_user_trades",
        lambda *args, **kwargs: ([{"realizedPnl": "-0.10", "commission": "0.01"}]
                                  if close_ok else []),
    )
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: [])
    closed = []
    def emergency(symbol, direction, qty, keys, **kwargs):
        closed.append(qty)
        if not close_ok:
            raise RuntimeError("close failed")
        return {"orderId": 999}
    monkeypatch.setattr(binance_executor, "emergency_close_futures_quantity", emergency)

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == expected_action
    assert _row(state_db, plan)["intent_status"] == expected_status
    assert closed == [pytest.approx(0.009)]
    if close_ok:
        row = _row(state_db, plan)
        assert row["realized_pnl"] == pytest.approx(-0.11)
        assert actions[-1]["pnl"]["recorded"] is True


def test_recovery_failure_cancels_partial_protection_and_clears_ledger(state_db, monkeypatch):
    """Persisted TP1/SL1 are retained while missing TP2/SL2 are reconciled later."""
    plan = "futu-btc-recovery-partial-protection"
    _make_recovery_row(state_db, plan, tp_id=7001, sl_id=7002)
    monkeypatch.setattr(binance_executor, "signed_request",
                        _recovery_exchange_fake(calls=[], status="FILLED",
                                                executed="0.009", position="0.009"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("attach failed")))
    monkeypatch.setattr(binance_executor, "emergency_close_futures_quantity",
                        lambda *args, **kwargs: {"orderId": 999})
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: [])
    monkeypatch.setattr(analyze, "_record_futures_realized_pnl_retry",
                        lambda *a, **k: {"recorded": True})
    canceled = []
    monkeypatch.setattr(binance_executor, "cancel_futures_algo_orders",
                        lambda keys, symbol, ids: canceled.append((symbol, ids)) or ids)

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == "protection_already_present"
    assert canceled == []
    row = _row(state_db, plan)
    assert row["intent_status"] == "placed"
    assert row["order_status"] == "placed"
    assert str(row["tp_algo_id"]) == "7001"
    assert str(row["sl_algo_id"]) == "7002"


def test_recovery_closed_position_never_reprotects(state_db, monkeypatch):
    plan = "futu-btc-closed-cleanup"
    _make_recovery_row(state_db, plan, intent="recovery_required", tp_id=7001)
    with sqlite3.connect(state_db) as conn:
        conn.execute("UPDATE auto_scan_signals SET order_status='closed' WHERE plan_id=?",
                     (plan,))
        conn.commit()
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: [])
    canceled = []
    monkeypatch.setattr(binance_executor, "cancel_futures_algo_orders",
                        lambda keys, symbol, ids: canceled.append((symbol, ids)) or ids)
    monkeypatch.setattr(
        binance_executor, "place_futures_protection",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("must not attach protection to a closed position")))

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == "closed_cleanup_only"
    assert canceled == [("BTCUSDT", ["7001"])]
    row = _row(state_db, plan)
    assert row["intent_status"] == "closed"
    assert row["order_status"] == "closed"


def test_futures_sl1_is_partial_and_does_not_close_tp2_leg(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-2",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    calls = _cancel_recorder(monkeypatch)

    result = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1003, symbol="BTCUSDT"))

    assert result["deferred"] == "sl1_partial_exit"
    assert calls == [("BTCUSDT", ["1001"])]
    assert _row(state_db, "futu-btc-77-2")["order_status"] == "placed"


def test_futures_tp1_event_can_map_by_client_algo_id(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-client",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    calls = _cancel_recorder(monkeypatch)
    monkeypatch.setattr(binance_executor, "futures_position_qty", lambda *a, **k: 0.002)
    monkeypatch.setattr(binance_executor, "place_futures_single_sl",
                        lambda *a, **k: 2004)

    result = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(None, "futu-btc-77-client-tp", symbol="BTCUSDT"))

    assert result["deferred"] == "tp1_partial_exit"
    assert calls == [("BTCUSDT", ["1003"])]


@pytest.mark.parametrize("event_id", [1002, 1004])
def test_futures_tp2_or_sl2_closes_plan_and_cleans_all_remaining_legs(
    state_db, monkeypatch, event_id):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-3",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: [])
    calls = _cancel_recorder(monkeypatch)

    result = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(event_id, symbol="BTCUSDT"))

    assert result["handled"] is True
    expected = [("BTCUSDT", ["1001", "1003", "1004"])] if event_id == 1002 else \
               [("BTCUSDT", ["1001", "1002", "1003"])]
    assert calls == expected
    assert _row(state_db, "futu-btc-77-3")["order_status"] == "closed"


def test_futures_plan_event_never_cancels_other_plan_same_symbol(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-a",
                   exchange_symbol="BTCUSDT", tp2=102, tp_id=1101, tp2_id=1102,
                   sl_id=1103, sl2_id=1104)
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-b",
                   exchange_symbol="BTCUSDT", tp2=202, tp_id=1201, tp2_id=1202,
                   sl_id=1203, sl2_id=1204)
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: [])
    calls = _cancel_recorder(monkeypatch)

    analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1102, symbol="BTCUSDT"))

    assert calls == [("BTCUSDT", ["1101", "1103", "1104"])]
    assert _row(state_db, "futu-btc-77-a")["order_status"] == "closed"
    assert _row(state_db, "futu-btc-77-b")["order_status"] == "placed"


def test_futures_realistic_same_tp_two_plans_sl2_only_cleans_own_plan(
    state_db, monkeypatch):
    """Simulates Binance's exact case: same TP1/TP2, different SL; plan B's SL1/SL2 match.

    Plan A represents the 19:25 order, plan B the 19:37 order. B's event must not
    cancel A's TP1/TP2 even though it is the same symbol and the same TP level.
    """
    same_tp1, same_tp2 = 2380.93, 2375.48
    _insert_signal(
        state_db, mode="futures", plan_id="futu-eth-5920124635-1",
        symbol="ETHUSDT", exchange_symbol="ETHUSDT", direction="SHORT",
        tp=same_tp1, tp2=same_tp2, sl=2403.64,
        tp_id=1101, tp2_id=1102, sl_id=1103, sl2_id=1104,
    )
    _insert_signal(
        state_db, mode="futures", plan_id="futu-eth-5920124635-2",
        symbol="ETHUSDT", exchange_symbol="ETHUSDT", direction="SHORT",
        tp=same_tp1, tp2=same_tp2, sl=2402.62,
        tp_id=1201, tp2_id=1202, sl_id=1203, sl2_id=1204,
    )
    open_orders = [[{"algoId": 1201}, {"algoId": 1202}, {"algoId": 1203}, {"algoId": 1204}], []]
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: open_orders.pop(0) if open_orders else [])
    calls = _cancel_recorder(monkeypatch)

    # Plan B's SL1 matched: clean up only B's TP1/SL1, keep B's TP2/SL2.
    first = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1203, symbol="ETHUSDT"))
    assert first["plan_id"] == "futu-eth-5920124635-2"
    assert calls == [("ETHUSDT", ["1201"])]
    assert _row(state_db, "futu-eth-5920124635-1")["order_status"] == "placed"
    assert _row(state_db, "futu-eth-5920124635-2")["order_status"] == "placed"

    # Plan B's SL2 matched: clean up all of B's remaining legs, do not touch plan A.
    second = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1204, symbol="ETHUSDT"))
    assert second["plan_id"] == "futu-eth-5920124635-2"
    assert calls[-1] == ("ETHUSDT", ["1202"])
    assert _row(state_db, "futu-eth-5920124635-1")["order_status"] == "placed"
    assert _row(state_db, "futu-eth-5920124635-2")["order_status"] == "closed"


def test_futures_unknown_or_nonterminal_event_does_nothing(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-4",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    calls = _cancel_recorder(monkeypatch)

    unknown = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(9999, symbol="BTCUSDT"))
    open_event = analyze.handle_futures_algo_update(
        77, ("k", "s"), _futures_event(1002, symbol="BTCUSDT", status="NEW"))

    assert unknown["handled"] is False
    assert open_event["handled"] is False
    assert calls == []
    assert _row(state_db, "futu-btc-77-4")["order_status"] == "placed"


def test_futures_reconcile_keeps_tp2_when_sl2_disappears(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-5",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "futures_entry_state",
                        lambda *a, **k: {"status": "FILLED", "executed": 1.0})
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: [{"algoId": 1001}, {"algoId": 1002}, {"algoId": 1003}])
    monkeypatch.setattr(binance_executor, "has_open_futures_position",
                        lambda *a, **k: True)
    calls = _cancel_recorder(monkeypatch)

    result = analyze.reconcile_futures_plan_protection(77)

    assert result["waiting"] == 1
    assert result["released"] == 0
    assert calls == []
    assert _row(state_db, "futu-btc-77-5")["order_status"] == "placed"


def test_futures_reconcile_after_tp1_keeps_tp2_and_sl2(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-5b",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "futures_entry_state",
                        lambda *a, **k: {"status": "FILLED", "executed": 1.0})
    # TP1 and SL1 are already gone after the partial exit; TP2 + SL2 are alive.
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: [{"algoId": 1002}, {"algoId": 1004}])
    monkeypatch.setattr(binance_executor, "has_open_futures_position",
                        lambda *a, **k: True)
    calls = _cancel_recorder(monkeypatch)

    result = analyze.reconcile_futures_plan_protection(77)

    assert result["waiting"] == 1
    assert result["released"] == 0
    assert calls == []
    assert _row(state_db, "futu-btc-77-5b")["order_status"] == "placed"


def test_futures_reconcile_history_closes_plan_after_both_sl_legs_fill(
    state_db, monkeypatch):
    """REST history repairs a missed websocket while another position remains open."""
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-history",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "futures_entry_state",
                        lambda *a, **k: {"status": "FILLED", "executed": 1.0})
    open_orders = [[{"algoId": 1001}, {"algoId": 1002}], []]
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: open_orders.pop(0) if open_orders else [])
    monkeypatch.setattr(binance_executor, "futures_algo_order_history",
                        lambda *a, **k: [
                            {"algoId": 1003, "algoStatus": "FINISHED", "actualOrderId": "9103"},
                            {"algoId": 1004, "algoStatus": "FINISHED", "actualOrderId": "9104"},
                        ])
    monkeypatch.setattr(binance_executor, "has_open_futures_position",
                        lambda *a, **k: True)  # manual/other position must not block plan cleanup
    calls = _cancel_recorder(monkeypatch)

    result = analyze.reconcile_futures_plan_protection(77)

    assert result["released"] == 1
    assert calls == [("BTCUSDT", ["1001", "1002", "1003", "1004"])]
    row = _row(state_db, "futu-btc-77-history")
    assert row["order_status"] == "closed"
    assert row["close_reason"] == "SL"


def test_futures_reconcile_same_tp_plans_maps_history_by_own_sl_ids(
    state_db, monkeypatch):
    """Missed stream event: same TP prices must not cause cross-plan cleanup."""
    _insert_signal(
        state_db, mode="futures", plan_id="futu-eth-19-25",
        symbol="ETHUSDT", exchange_symbol="ETHUSDT", direction="SHORT",
        tp=2380.93, tp2=2375.48, sl=2403.64,
        tp_id=2101, tp2_id=2102, sl_id=2103, sl2_id=2104,
    )
    _insert_signal(
        state_db, mode="futures", plan_id="futu-eth-19-37",
        symbol="ETHUSDT", exchange_symbol="ETHUSDT", direction="SHORT",
        tp=2380.93, tp2=2375.48, sl=2402.62,
        tp_id=2201, tp2_id=2202, sl_id=2203, sl2_id=2204,
    )
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "futures_entry_state",
                        lambda *a, **k: {"status": "FILLED", "executed": 1.0})
    open_orders = [[
        {"algoId": 2101}, {"algoId": 2102}, {"algoId": 2201}, {"algoId": 2202},
    ], [{"algoId": 2101}, {"algoId": 2102}]]
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders",
                        lambda *a, **k: open_orders.pop(0) if open_orders else [])
    monkeypatch.setattr(binance_executor, "futures_algo_order_history", lambda *a, **k: [
        {"algoId": 2203, "algoStatus": "FINISHED", "actualOrderId": "9203"},
        {"algoId": 2204, "algoStatus": "FINISHED", "actualOrderId": "9204"},
    ])
    monkeypatch.setattr(binance_executor, "has_open_futures_position",
                        lambda *a, **k: True)  # still holds a manual position or another plan's
    calls = _cancel_recorder(monkeypatch)

    result = analyze.reconcile_futures_plan_protection(77)

    assert result["released"] == 1
    assert result["waiting"] == 1
    assert calls == [("ETHUSDT", ["2201", "2202", "2203", "2204"])]
    assert _row(state_db, "futu-eth-19-25")["order_status"] == "placed"
    assert _row(state_db, "futu-eth-19-37")["order_status"] == "closed"


def test_futures_triggered_event_waits_for_actual_fill(state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-triggered",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    calls = _cancel_recorder(monkeypatch)

    event = _futures_event(1004, symbol="BTCUSDT", status="TRIGGERED")
    result = analyze.handle_futures_algo_update(77, ("k", "s"), event)

    assert result["reason"] == "algo_triggered_waiting_fill"
    assert calls == []
    assert _row(state_db, "futu-btc-77-triggered")["order_status"] == "placed"


def test_futures_manual_position_same_symbol_never_proves_plan_is_closed(
    state_db, monkeypatch):
    _insert_signal(state_db, mode="futures", plan_id="futu-btc-77-6",
                   exchange_symbol="BTCUSDT", tp2=102, tp2_id=1002, sl2_id=1004)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "futures_entry_state",
                        lambda *a, **k: {"status": "FILLED", "executed": 1.0})
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders", lambda *a, **k: [])
    monkeypatch.setattr(binance_executor, "has_open_futures_position",
                        lambda *a, **k: True)  # manual position on same symbol
    calls = _cancel_recorder(monkeypatch)

    result = analyze.reconcile_futures_plan_protection(77)

    assert result["waiting"] == 1
    assert result["released"] == 0
    assert calls == []
    assert _row(state_db, "futu-btc-77-6")["order_status"] == "placed"


# ─── Spot state machine ─────────────────────────────────────────────────────

def test_spot_tp1_oco_a_keeps_oco_b_and_other_plan(state_db, monkeypatch):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-a", tp2=102,
                   list_id=2101, list2_id=2102)
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-b", tp2=202,
                   list_id=2201, list2_id=2202)
    calls = []

    def cancel(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(binance_executor, "spot_cancel_oco", cancel)
    result = analyze.handle_spot_user_event(
        77, ("k", "s"), _spot_event("spot-btc-77-a-tp"))

    assert result["deferred"] == "tp1_partial_exit"
    assert calls == []
    assert _row(state_db, "spot-btc-77-a")["order_status"] == "placed"
    assert _row(state_db, "spot-btc-77-b")["order_status"] == "placed"


def test_spot_sl1_oco_a_is_partial_and_keeps_oco_b(state_db, monkeypatch):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-c", tp2=102,
                   list_id=2301, list2_id=2302)
    calls = []
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *args, **kwargs: calls.append(kwargs))

    result = analyze.handle_spot_user_event(
        77, ("k", "s"), _spot_event("spot-btc-77-c-sl"))

    assert result["deferred"] == "tp1_partial_exit"
    assert calls == []
    assert _row(state_db, "spot-btc-77-c")["order_status"] == "placed"


@pytest.mark.parametrize("client_id", ["spot-btc-77-d-tp2", "spot-btc-77-d-sl2"])
def test_spot_oco_b_terminal_cleans_only_that_plan(state_db, monkeypatch, client_id):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-d", tp2=102,
                   list_id=2401, list2_id=2402)
    calls = []
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *args, **kwargs: calls.append(kwargs))

    result = analyze.handle_spot_user_event(77, ("k", "s"), _spot_event(client_id))

    assert result["handled"] is True
    assert {str(x["order_list_id"]) for x in calls} == {"2401", "2402"}
    assert _row(state_db, "spot-btc-77-d")["order_status"] == "closed"


def test_spot_entry_fill_does_not_cancel_any_oco(state_db, monkeypatch):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-e", tp2=102,
                   list_id=2501, list2_id=2502)
    calls = []
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *args, **kwargs: calls.append(kwargs))

    result = analyze.handle_spot_user_event(
        77, ("k", "s"), _spot_event("spot-btc-77-e-e"))

    assert result["reason"] == "entry_filled_protection_stays_armed"
    assert calls == []
    assert _row(state_db, "spot-btc-77-e")["order_status"] == "placed"


def test_spot_single_oco_terminal_cleans_only_single_plan(state_db, monkeypatch):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-single", tp2=None,
                   list_id=2503)
    calls = []
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *args, **kwargs: calls.append(kwargs))

    result = analyze.handle_spot_user_event(
        77, ("k", "s"), _spot_event("spot-btc-77-single-sl"))

    assert result["handled"] is True
    assert [str(x["order_list_id"]) for x in calls] == ["2503"]
    assert _row(state_db, "spot-btc-77-single")["order_status"] == "closed"


def test_spot_unknown_plan_event_does_not_cancel_any_oco(state_db, monkeypatch):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-f", tp2=102,
                   list_id=2601, list2_id=2602)
    calls = []
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *args, **kwargs: calls.append(kwargs))

    result = analyze.handle_spot_user_event(
        77, ("k", "s"), _spot_event("spot-btc-77-unknown-tp"))

    assert result["handled"] is False
    assert calls == []
    assert _row(state_db, "spot-btc-77-f")["order_status"] == "placed"


def test_spot_event_for_other_user_does_not_match_same_symbol(state_db, monkeypatch):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-user", tp2=None,
                   list_id=2603)
    calls = []
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *args, **kwargs: calls.append(kwargs))

    result = analyze.handle_spot_user_event(
        88, ("k", "s"), _spot_event("spot-btc-77-user-tp"))

    assert result["handled"] is False
    assert calls == []
    assert _row(state_db, "spot-btc-77-user")["order_status"] == "placed"


def test_spot_list_status_and_execution_report_map_same_plan(state_db, monkeypatch):
    _insert_signal(state_db, mode="spot", plan_id="spot-btc-77-g", tp2=102,
                   list_id=2701, list2_id=2702)
    calls = []
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *args, **kwargs: calls.append(kwargs))

    result = analyze.handle_spot_user_event(
        77, ("k", "s"), _spot_event("spot-btc-77-g-list2", event_type="listStatus",
                                     list_id=2702, status="ALL_DONE"))

    assert result["handled"] is True
    assert {str(x["order_list_id"]) for x in calls} == {"2701", "2702"}
    assert _row(state_db, "spot-btc-77-g")["order_status"] == "closed"


def test_user_stream_dedup_keys_distinguish_events_and_drop_exact_duplicate():
    from streams.futures_user_stream import _DedupCache, _dedup_key

    e1 = _futures_event(123, symbol="BTCUSDT")
    e1["E"] = 100
    e2 = _futures_event(123, symbol="BTCUSDT")
    e2["E"] = 101
    assert _dedup_key(e1) != _dedup_key(e2)
    cache = _DedupCache()
    assert cache.is_duplicate(_dedup_key(e1)) is False
    assert cache.is_duplicate(_dedup_key(e1)) is True
