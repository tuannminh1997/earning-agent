"""Adversarial protection tests.

These are deliberately hostile tests, not happy-path API mocks.  They model
the process dying, a response being lost after Binance accepted a request,
stale position data, duplicate retries, partial fills, and boundary-sized
positions.  A protection system is only safe if every one of those states is
deterministic and recoverable.
"""

import asyncio
import math
import sqlite3

import pytest

from core import analyze
from execution import executor as binance_executor
from credentials import key_store
@pytest.fixture
def chaos_db(monkeypatch, tmp_path):
    db = str(tmp_path / "chaos.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(binance_executor, "futures_algo_order_history",
                        lambda *a, **k: [])
    analyze.init_auto_scan_db()
    return db


def _insert_futures(db, plan, *, status="entry_accepted", tp2=102.0,
                    tp1_share=None, entry_id=9001):
    if tp1_share is None:
        tp1_share = 0.0 if tp2 is not None else 1.0
    with sqlite3.connect(db) as conn:
        conn.execute(
            """INSERT INTO auto_scan_signals
               (user_id, chat_id, symbol, exchange_symbol, mode, direction,
                sent_at, prediction_id, plan_id, order_status, intent_status,
                entry_order_id, tp1, tp2, sl, tp1_share, qty)
               VALUES (77, 1, 'BTCUSDT', 'BTCUSDT', 'futures', 'LONG',
                       '2026-10-22T00:00:00+00:00', 777, ?, 'placed', ?,
                       ?, 101, ?, 99, ?, 0.01)""",
            (plan, status, entry_id, tp2, tp1_share),
        )
        conn.commit()


def _insert_spot_waiting(db, plan="spot-eth-77-1", *, direction="BUY", tp2=102.0,
                         tp1_share=None, entry_id=7001):
    if tp1_share is None:
        tp1_share = 0.0 if tp2 is not None else 1.0
    with sqlite3.connect(db) as conn:
        conn.execute(
            """INSERT INTO auto_scan_signals
               (user_id, chat_id, symbol, exchange_symbol, mode, direction,
                sent_at, plan_id, order_status, intent_status, entry_order_id,
                tp1, tp2, sl, tp1_share, qty)
               VALUES (77, 1, 'ETHUSDT', 'ETHUSDT', 'spot', ?,
                       '2026-10-22T00:00:00+00:00', ?, 'placed', 'entry_accepted',
                       ?, 101, ?, 99, ?, 0.01)""",
            (direction, plan, entry_id, tp2, tp1_share),
        )
        conn.commit()


def test_tp2_before_entry_cancels_futures_and_returns_to_search(monkeypatch, chaos_db):
    _insert_futures(chaos_db, "futu-tp2-before-long", tp2=102.0)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda *a, **k: 103.0)
    calls = []
    monkeypatch.setattr(
        binance_executor, "cancel_futures_entry_remainder",
        lambda keys, symbol, oid: calls.append((symbol, oid)) or {
            "confirmed": True, "status": "CANCELED", "executed": 0.0})

    result = analyze.cancel_waiting_entries_hit_tp()

    assert result["cancelled"]
    assert calls == [("BTCUSDT", "9001")]
    with sqlite3.connect(chaos_db) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status, close_reason "
            "FROM auto_scan_signals WHERE plan_id='futu-tp2-before-long'"
        ).fetchone()
    assert row == ("canceled", "canceled", "TP2_BEFORE_ENTRY")


def test_tp1_before_entry_cancels_when_plan_has_no_tp2(monkeypatch, chaos_db):
    _insert_futures(chaos_db, "futu-tp1-before-long", tp2=None)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda *a, **k: 102.0)
    monkeypatch.setattr(
        binance_executor, "cancel_futures_entry_remainder",
        lambda *a, **k: {"confirmed": True, "status": "CANCELED", "executed": 0.0})

    result = analyze.cancel_waiting_entries_hit_tp()

    assert result["cancelled"][0]["target_name"] == "TP1"
    with sqlite3.connect(chaos_db) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status, close_reason "
            "FROM auto_scan_signals WHERE plan_id='futu-tp1-before-long'"
        ).fetchone()
    assert row == ("canceled", "canceled", "TP1_BEFORE_ENTRY")


def test_tp2_before_entry_does_not_cancel_when_price_has_not_reached_tp2(monkeypatch, chaos_db):
    _insert_futures(chaos_db, "futu-tp2-not-hit", tp2=110.0)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda *a, **k: 105.0)
    monkeypatch.setattr(
        binance_executor, "cancel_futures_entry_remainder",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not cancel")))

    result = analyze.cancel_waiting_entries_hit_tp()

    assert not result["cancelled"]
    with sqlite3.connect(chaos_db) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals "
            "WHERE plan_id='futu-tp2-not-hit'").fetchone()
    assert row == ("placed", "entry_accepted")


def test_tp2_before_entry_handles_short_and_spot(monkeypatch, chaos_db):
    _insert_futures(chaos_db, "futu-tp2-before-short", tp2=98.0)
    with sqlite3.connect(chaos_db) as conn:
        conn.execute("UPDATE auto_scan_signals SET direction='SHORT' "
                     "WHERE plan_id='futu-tp2-before-short'")
        conn.commit()
    _insert_spot_waiting(chaos_db, "spot-tp2-before", tp2=102.0)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(
        analyze, "get_current_price_raw",
        lambda symbol, market="futures": 97.0 if market == "futures" else 103.0)
    monkeypatch.setattr(
        binance_executor, "cancel_futures_entry_remainder",
        lambda *a, **k: {"confirmed": True, "status": "CANCELED", "executed": 0.0})
    monkeypatch.setattr(
        binance_executor, "cancel_spot_entry_remainder",
        lambda *a, **k: {"confirmed": True, "status": "CANCELED", "executed": 0.0})

    result = analyze.cancel_waiting_entries_hit_tp()

    cancelled = {item["plan_id"] for item in result["cancelled"]}
    assert cancelled == {"futu-tp2-before-short", "spot-tp2-before"}
    with sqlite3.connect(chaos_db) as conn:
        rows = dict(conn.execute(
            "SELECT plan_id, order_status FROM auto_scan_signals").fetchall())
    assert rows["futu-tp2-before-short"] == "canceled"
    assert rows["spot-tp2-before"] == "canceled"


def test_tp2_before_entry_keeps_plan_if_entry_fills_in_race(monkeypatch, chaos_db):
    _insert_futures(chaos_db, "futu-tp2-fill-race", tp2=102.0)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda *a, **k: 103.0)
    monkeypatch.setattr(
        binance_executor, "cancel_futures_entry_remainder",
        lambda *a, **k: {"confirmed": True, "status": "FILLED", "executed": 0.01})

    result = analyze.cancel_waiting_entries_hit_tp()

    assert not result["cancelled"]
    assert result["filled_race"] == 1
    with sqlite3.connect(chaos_db) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals "
            "WHERE plan_id='futu-tp2-fill-race'").fetchone()
    assert row == ("placed", "entry_accepted")


def _exchange(calls, *, entry_status="FILLED", executed="0.009",
              position="0.009", open_algos=None):
    def fake(base, key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/fapi/v1/order"):
            return {"status": entry_status, "executedQty": executed}
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            return [{"symbol": "BTCUSDT", "positionSide": "BOTH",
                     "positionAmt": position}]
        if method == "GET" and path.endswith("/fapi/v1/openAlgoOrders"):
            return open_algos if open_algos is not None else []
        if method == "DELETE" and path.endswith("/fapi/v1/order"):
            return {"status": "CANCELED"}
        return {}
    return fake


@pytest.mark.parametrize("qty, step, share, expected", [
    (0.0, 0.001, 0.8, (0.0, 0.0)),
    (0.0004, 0.001, 0.8, (0.0, 0.0)),
    (1.0, 0.001, 0.0, (0.0, 1.0)),
    (0.001, 0.001, 0.5, (0.001, 0.0)),
    (0.001, 0.001, 1.0, (0.001, 0.0)),
    (0.009, 0.001, 0.8, (0.007, 0.002)),
    (0.010, 0.001, 0.5, (0.005, 0.005)),
    (1.0, 0.01, 0.999, (0.99, 0.01)),
])
def test_split_tp_qty_extreme_boundaries(qty, step, share, expected):
    assert binance_executor.split_tp_qty(qty, step, share) == expected


@pytest.mark.parametrize("share", [-1, math.nan, math.inf, "bad"])
def test_split_tp_qty_rejects_non_finite_or_out_of_range_share(share):
    with pytest.raises(binance_executor.ExecutorError):
        binance_executor.split_tp_qty(1.0, 0.001, share)


def test_spot_pending_ignores_filled_tp1_and_finds_live_tp2(monkeypatch):
    def fake(base, key, secret, method, path, params):
        cid = params["origClientOrderId"]
        if cid.endswith("-tp"):
            return {"status": "FILLED", "orderListId": 111}
        return {"status": "NEW", "orderListId": 222}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    assert binance_executor.spot_pending_state(
        "base", "k", "s", "BTCUSDT", "spot-chaos"
    ) == {"alive": True, "list_id": 222, "leg": "tp2", "completed": True}


def test_spot_pending_network_error_is_fail_closed(monkeypatch):
    def fake(*args, **kwargs):
        raise binance_executor.ExecutorError(-1000, "timeout")

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    state = binance_executor.spot_pending_state("base", "k", "s", "BTCUSDT", "x")
    assert state["alive"] is True and state["list_id"] is None


def test_spot_duplicate_never_market_sells(monkeypatch):
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: {
        "tick": 0.01, "step": 0.001, "min_qty": 0.001, "min_notional": 5,
        "base_asset": "BTC",
    })
    monkeypatch.setattr(binance_executor, "_free_base_qty", lambda *a, **k: 1.0)
    monkeypatch.setattr(binance_executor, "_ensure_oco_room", lambda *a, **k: None)
    monkeypatch.setattr(
        binance_executor, "_post_oco",
        lambda *a, **kw: (_ for _ in ()).throw(
            binance_executor.ExecutorError(-2010, "duplicate order")
        ),
    )
    sold = []
    monkeypatch.setattr(binance_executor, "_market_sell", lambda *a, **k: sold.append(a) or True)

    result = binance_executor.attach_spot_oco(
        "base", ("k", "s"), "BTCUSDT", 101, 99, "spot-zero", 1.0,
        tp2=102, tp1_share=0.5,
    )
    assert result["already_exists"] is True
    assert result["oco_list_id"] is None
    assert result["tp2_list_client_order_id"] == "spot-zero-list2"
    assert sold == []


def test_futures_recovery_uses_executed_qty_when_position_risk_is_stale(chaos_db, monkeypatch):
    plan = "futu-chaos-position-lag"
    _insert_futures(chaos_db, plan, tp1_share=0.5)
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request",
                        _exchange(calls, position="0"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    seen = {}
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kw: seen.update(kw) or {
                            "tp_algo_id": 1, "tp2_algo_id": 2,
                            "sl_algo_id": 3, "sl2_algo_id": 4,
                        })

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")
    assert actions[-1]["action"] == "recreated_protection"
    assert seen["qty"] == pytest.approx(0.009)
    assert seen["tp1_share"] == pytest.approx(0.5)


def test_manual_gui_cancel_is_rearmed(chaos_db, monkeypatch):
    """Policy: protection canceled manually is rebuilt; only Entry cancellation ends the plan."""
    plan = "futu-chaos-manual-cancel"
    _insert_futures(chaos_db, plan, status="placed")
    with sqlite3.connect(chaos_db) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET tp_algo_id=11, tp2_algo_id=12, "
            "sl_algo_id=13, sl2_algo_id=14 WHERE plan_id=?", (plan,)
        )
        conn.commit()
    history = [{"algoId": n, "algoStatus": "CANCELED"} for n in (11, 12, 13, 14)]
    monkeypatch.setattr(binance_executor, "signed_request",
                        _exchange([], open_algos=[]))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    monkeypatch.setattr(binance_executor, "futures_algo_order_history",
                        lambda *a, **k: history)
    seen = {}
    monkeypatch.setattr(
        binance_executor, "place_futures_protection",
        lambda **kw: seen.update(kw) or {
            "tp_algo_id": 21, "tp2_algo_id": 22,
            "sl_algo_id": 23, "sl2_algo_id": 24,
        })

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")
    assert actions[-1]["action"] == "recreated_protection"
    assert seen["qty"] == pytest.approx(0.009)
    with sqlite3.connect(chaos_db) as conn:
        row = conn.execute(
            "SELECT intent_status, tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id "
            "FROM auto_scan_signals WHERE plan_id=?", (plan,)
        ).fetchone()
    assert row == ("placed", "21", "22", "23", "24")


def test_futures_recovery_cancels_partial_remainder_before_protection(chaos_db, monkeypatch):
    plan = "futu-chaos-partial"
    _insert_futures(chaos_db, plan, status="entry_accepted")
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request",
                        _exchange(calls, entry_status="PARTIALLY_FILLED",
                                  executed="0.004", position="0.004"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kw: {"tp_algo_id": 1, "tp2_algo_id": 2,
                                      "sl_algo_id": 3, "sl2_algo_id": 4})
    analyze.recover_intent_ledger(77, ("k", "s"), "futures")
    delete_entry = next(i for i, x in enumerate(calls)
                        if x[0] == "DELETE" and x[1].endswith("/fapi/v1/order"))
    # The entry remainder must be canceled before protection POSTs are allowed.
    assert not any(x[0] == "POST" and x[1].endswith("/fapi/v1/algoOrder")
                   for x in calls[:delete_entry])


def test_futures_recovery_does_not_attach_when_partial_cancel_is_unconfirmed(
    chaos_db, monkeypatch
):
    """A network failure during cancel must not count as having cancelled the remaining entry."""
    plan = "futu-chaos-partial-cancel-unknown"
    _insert_futures(chaos_db, plan, status="entry_accepted")
    calls = []

    def exchange(base, key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/fapi/v1/order"):
            return {"status": "PARTIALLY_FILLED", "executedQty": "0.004"}
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            return [{"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "0.004"}]
        if method == "DELETE" and path.endswith("/fapi/v1/order"):
            raise RuntimeError("network timeout")
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", exchange)
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: pytest.fail("không được attach khi chưa xác nhận hủy remainder"))

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert actions[-1]["action"] == "partial_entry_cancel_unconfirmed"
    with sqlite3.connect(chaos_db) as conn:
        assert conn.execute(
            "SELECT intent_status FROM auto_scan_signals WHERE plan_id=?", (plan,)
        ).fetchone()[0] == "recovery_required"


def test_futures_recovery_uses_filled_quantity_after_cancel_race(chaos_db, monkeypatch):
    """If the partial turns FILLED while cancelling, protection uses the newest qty."""
    plan = "futu-chaos-partial-race-filled"
    _insert_futures(chaos_db, plan, status="entry_accepted")
    calls = []
    first_order_read = True

    def exchange(base, key, secret, method, path, params):
        nonlocal first_order_read
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/fapi/v1/order"):
            if first_order_read:
                first_order_read = False
                return {"status": "PARTIALLY_FILLED", "executedQty": "0.004"}
            return {"status": "FILLED", "executedQty": "0.009"}
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            return [{"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "0.009"}]
        if method == "DELETE" and path.endswith("/fapi/v1/order"):
            return {"status": "FILLED", "executedQty": "0.009"}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", exchange)
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    seen = {}
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: seen.update(kwargs) or {
                            "tp_algo_id": 1, "tp2_algo_id": 2, "sl_algo_id": 3, "sl2_algo_id": 4,
                        })

    analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert seen["qty"] == pytest.approx(0.009)


@pytest.mark.parametrize("legacy_status", ["partially_filled", None])
def test_futures_recovery_does_not_drop_legacy_active_intents(
    chaos_db, monkeypatch, legacy_status
):
    """Partial/NULL legacy intents must still be reconciled after a restart."""
    plan = f"futu-chaos-legacy-{legacy_status or 'null'}"
    _insert_futures(chaos_db, plan, status=legacy_status)
    monkeypatch.setattr(binance_executor, "signed_request",
                        _exchange([], entry_status="FILLED", executed="0.009", position="0.009"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kwargs: {
                            "tp_algo_id": 1, "tp2_algo_id": 2,
                            "sl_algo_id": 3, "sl2_algo_id": 4,
                        })

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    assert any(item["action"] == "recreated_protection" for item in actions)


def test_futures_protection_reuses_open_algos_after_restart(monkeypatch):
    existing = [
        {"clientAlgoId": "futu-restart-tp", "algoId": 11},
        {"clientAlgoId": "futu-restart-tp2", "algoId": 12},
        {"clientAlgoId": "futu-restart-sl", "algoId": 13},
        {"clientAlgoId": "futu-restart-sl2", "algoId": 14},
    ]
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request",
                        _exchange(calls, open_algos=existing))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5})

    result = binance_executor.place_futures_protection(
        "BTCUSDT", "LONG", 101, 99, 0.009, ("k", "s"), "futu-restart",
        tp2=102, tp1_share=0.8,
    )
    assert (result["tp_algo_id"], result["tp2_algo_id"],
            result["sl_algo_id"], result["sl2_algo_id"]) == (11, 12, 13, 14)
    assert not [x for x in calls if x[0] == "POST" and x[1].endswith("/fapi/v1/algoOrder")]


def test_recovery_entry_missing_never_creates_protection(chaos_db, monkeypatch):
    plan = "futu-chaos-entry-missing"
    _insert_futures(chaos_db, plan)

    def fake(base, key, secret, method, path, params):
        if method == "GET" and path.endswith("/fapi/v1/order"):
            raise binance_executor.ExecutorError(-2011, "unknown order")
        pytest.fail("không được gọi position/protection khi entry không tồn tại")

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "place_futures_protection",
                        lambda **kw: pytest.fail("không được tạo protection"))
    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")
    assert actions[-1]["action"] in {
        "entry_not_found_marked_canceled", "entry_gone_marked_canceled",
    }
    with sqlite3.connect(chaos_db) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status, close_reason "
            "FROM auto_scan_signals WHERE plan_id=?", (plan,)
        ).fetchone()
    assert row == ("canceled", "canceled", "ENTRY_CANCELED")


def test_shutdown_drains_background_watchers(monkeypatch):
    async def scenario():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def worker():
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        task = analyze._spawn_background(worker(), "chaos-shutdown")
        await started.wait()
        monkeypatch.setattr("streams.futures_user_stream.stop_all_user_streams", lambda: None)
        monkeypatch.setattr("streams.spot_user_stream.stop_all_user_streams", lambda: None)
        await analyze.shutdown_background_tasks()
        return task.done(), cancelled.is_set()

    assert asyncio.run(scenario()) == (True, True)
