"""Regression: the money/ledger safety fixes from the 4.0 version bump.

Each test corresponds to a bug that was fixed — if someone removes the fix again, this test goes red.
"""
import os
import sqlite3
import tempfile

import pytest

from core import analyze
from execution import executor as binance_executor
from credentials import key_store
_TMP = tempfile.mkdtemp()
_DB = os.path.join(_TMP, "v4_test.db")


def _analyze(monkeypatch):
    monkeypatch.setattr(analyze, "DB_PATH", _DB)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(binance_executor, "futures_algo_order_history",
                        lambda *a, **k: [])
    return analyze


# ─── Network-error orders must not skip cleanup ─────────────────────────────────

def test_network_error_becomes_executor_error(monkeypatch):
    """Timeout/reset used to exit crudely → the `except ExecutorError` blocks skipped cleanup → naked position."""
    import requests
    from execution import market as binance_market

    def boom(*a, **k):
        raise requests.Timeout("timed out")

    # signed_request() lives in execution.market and calls requests.request; patching
    # ``execution.executor.requests`` was a no-op, so this test used to depend on the
    # REAL network failing (it only passed because the URL was unreachable).
    monkeypatch.setattr(binance_market.requests, "request", boom)

    for method in ("GET", "POST"):
        try:
            binance_executor.signed_request("https://x", "k", "s", method, "/p", {})
            assert False, "phải ném ExecutorError"
        except binance_executor.ExecutorError as exc:
            assert exc.code == -1000


def test_network_error_during_entry_cancels_soft(monkeypatch):
    """Connection lost exactly while sending the entry → the order may have reached the exchange → cancel best-effort."""
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "POST" and path.endswith("/fapi/v1/order"):
            raise binance_executor.ExecutorError(-1000, "lỗi mạng")
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/fapi/v1/leverage"):
            return {}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5,
                         "min_qty": 0.00001, "base_asset": "BTC"},
    )

    with pytest.raises(binance_executor.ExecutorError):
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"), "futu-eth-1",
            defer_protection=False)

    cancels = [p for m, path, p in calls if m == "DELETE"]
    assert cancels, "phải thử hủy lệnh entry theo clientOrderId"
    assert cancels[0]["origClientOrderId"] == "futu-eth-1-e"


def test_partial_fill_cancels_remainder_before_close(monkeypatch):
    """Partially filled: the remaining entry must be cancelled BEFORE closing, otherwise it fills more afterwards."""
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/algoOrder"):
            raise binance_executor.ExecutorError(-2021, "would immediately trigger")
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": True}
        if method == "GET" and path.endswith("/fapi/v1/order"):
            return {"status": "PARTIALLY_FILLED", "executedQty": "0.004"}
        if method == "POST" and path.endswith("/fapi/v1/order"):
            return {"orderId": 555}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5,
                         "min_qty": 0.00001, "base_asset": "BTC"},
    )

    with pytest.raises(binance_executor.ExecutorError) as exc_info:
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"), "futu-eth-1",
            defer_protection=False)
    assert "ĐÓNG NGAY" in exc_info.value.msg

    idx_delete = next(i for i, (m, p, _) in enumerate(calls)
                      if m == "DELETE" and p.endswith("/fapi/v1/order"))
    idx_close = next(i for i, (m, p, prm) in enumerate(calls)
                     if m == "POST" and p.endswith("/fapi/v1/order") and prm.get("type") == "MARKET")
    assert idx_delete < idx_close, "phải hủy phần entry còn lại trước khi đóng position"
    assert float(calls[idx_close][2]["quantity"]) == 0.004


def test_orphan_tp_algo_cancelled_when_sl_fails(monkeypatch):
    """TP placed but SL failed → the TP algo must be removed, otherwise it stays ARMED and closes the order later."""
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/algoOrder"):
            if params.get("type") == "STOP_MARKET":
                raise binance_executor.ExecutorError(-2021, "reject")
            return {"algoId": 111}
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if method == "GET" and path.endswith("/fapi/v1/order"):
            return {"status": "NEW", "executedQty": "0"}
        if method == "POST" and path.endswith("/fapi/v1/order"):
            return {"orderId": 555}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5,
                         "min_qty": 0.00001, "base_asset": "BTC"},
    )

    with pytest.raises(binance_executor.ExecutorError):
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"), "futu-eth-1",
            defer_protection=False)

    removed = [p["algoId"] for m, path, p in calls
               if m == "DELETE" and path.endswith("/fapi/v1/algoOrder")]
    assert removed == [111], "phải gỡ TP algo đã tạo được"


def test_spot_entry_resp_none_guards(monkeypatch):
    """6 attempts hit duplicate clientOrderId and no response comes back → this used to raise AttributeError."""
    def fake(base, api_key, secret, method, path, params):
        if method == "POST" and path.endswith(("order", "otoco")):
            raise binance_executor.ExecutorError(-2010, "Duplicate order sent.")
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    for kwargs in ({}, {"tp2": 2800.0}):
        with pytest.raises(binance_executor.ExecutorError) as exc_info:
            binance_executor.place_spot_plan("ETHUSDT", 2700.0, 2750.0, 2680.0, 0.01,
                                             ("k", "s"), "spot-eth-1", **kwargs)
        assert exc_info.value.code == -2010, f"nhanh {kwargs} khong bao -2010"


def test_spot_market_entry_without_fill_is_aborted(monkeypatch):
    """Not filled must NOT be cancelled — futures also keeps a GTC entry hanging waiting for price to reach the zone.

    This is the branch WITH tp2 (single entry, OCO attached after the fill). It used to cancel spot after 30s
    → a plan whose zone was never touched never entered the order (very different from futu).
    """
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request",
                        _spot_fake(calls, entry_status="NEW"))
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    with pytest.raises(binance_executor.ExecutorError):
        binance_executor.place_spot_plan(
            "ETHUSDT", 2700.0, 2750.0, 2680.0, 0.01, ("k", "s"), "spot-eth-1",
            fill_timeout=0, poll_seconds=0, tp2=2800.0)
    deletes = [c for c in calls if c[0] == "DELETE"]
    assert deletes, "market entry khong khop phai best-effort cancel"
    assert not any(p.endswith("/orderList/otoco") for _, p, _ in calls)


def test_spot_notional_checked(monkeypatch):
    """Spot used to ignore MIN_NOTIONAL → orders below the minimum were rejected by the exchange."""
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 100},
    )
    with pytest.raises(binance_executor.ExecutorError) as exc_info:
        binance_executor.place_spot_plan("ETHUSDT", 10.0, 12.0, 9.0, 0.01,
                                         ("k", "s"), "spot-eth-1")
    assert exc_info.value.code == -4164


# ─── Ledger not wrongly deleted while the order is still live on the exchange ─────────────────────

def test_rollback_keeps_row_with_placed_orders(monkeypatch):
    """Telegram send fails → the placed-order row must not be DELETEd: it is the only record of the orderId."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.execute(
        "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
        " prediction_id, plan_id, order_status) VALUES (7,1,'ETHUSDT','futures','LONG',"
        " '2026-10-06T00:00:00+00:00', 9001, 'futu-eth-1', 'placed')"
    )
    conn.execute(
        "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
        " prediction_id, plan_id, order_status) VALUES (7,1,'BTCUSDT','futures','SHORT',"
        " '2026-10-06T00:00:00+00:00', 9002, 'futu-btc-1', 'pending')"
    )
    conn.commit()
    conn.close()

    a._rollback_auto_scan_signal(9001)   # order placed → KEEP
    a._rollback_auto_scan_signal(9002)   # not placed → can be deleted

    rows = {r["prediction_id"]: r["order_status"] for r in a.list_session_signals(7, "futures")}
    assert rows.get(9001) == "send_failed", "dòng có lệnh trên sàn phải được giữ lại"
    assert 9002 not in rows, "dòng chưa đặt lệnh mới được rollback"


def test_update_signal_orders_scoped_by_prediction_id(monkeypatch):
    """plan_id is 'futu-eth-1' for every user → an unscoped update overwrites the orderId into another user."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    for uid, pid in ((7, 9101), (8, 9102)):
        conn.execute(
            "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
            " prediction_id, plan_id, order_status) VALUES (?,1,'ETHUSDT','futures','LONG',"
            " '2026-10-06T00:00:00+00:00', ?, 'futu-eth-1', 'pending')",
            (uid, pid),
        )
    conn.commit()
    conn.close()

    updated = a.update_signal_orders("futu-eth-1", prediction_id=9101, entry_order_id=4242)
    assert updated == 1, "chỉ được update đúng 1 dòng"

    conn = sqlite3.connect(a.DB_PATH)
    conn.row_factory = sqlite3.Row
    got = {r["prediction_id"]: r["entry_order_id"]
           for r in conn.execute("SELECT prediction_id, entry_order_id FROM auto_scan_signals")}
    conn.close()
    assert got[9101] == "4242"
    assert got[9102] is None, "không được ghi đè orderId sang dòng của user khác"


def test_delete_session_signals_can_keep_placed(monkeypatch):
    """Missing key → /off* cannot cancel the order; deleting the placed row would lose the only path back to the orderId."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.execute(
        "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
        " prediction_id, plan_id, order_status) VALUES (7,1,'ETHUSDT','futures','LONG',"
        " '2026-10-06T00:00:00+00:00', 9201, 'futu-eth-1', 'placed')"
    )
    conn.execute(
        "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
        " prediction_id, plan_id, order_status) VALUES (7,1,'ETHUSDT','futures','LONG',"
        " '2026-10-06T00:00:00+00:00', 9202, 'futu-eth-2', 'pending')"
    )
    conn.commit()
    conn.close()

    deleted = a.delete_session_signals(7, "futures", keep_placed=True)
    assert deleted == 1
    remaining = a.list_session_signals(7, "futures")
    assert [r["prediction_id"] for r in remaining] == [9201]


# ─── Prune does not delete still-open orders ────────────────────────────────────────

def test_prune_never_deletes_open_predictions(monkeypatch):
    """Prune used to delete PENDING_ENTRY/ENTRY_FILLED too → the auto-check job could no longer see the position."""
    a = _analyze(monkeypatch)
    a.init_prediction_db()
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM predictions")
    # 10 terminal rows (enough to fill the limit) + the OLDEST open order (smallest id).
    for i in range(10):
        conn.execute(
            "INSERT INTO predictions (user_id, chat_id, symbol, mode, created_at, direction, result)"
            " VALUES (5,5,'BTCUSDT','futures',?,'LONG','WIN')",
            (f"2026-10-{i + 1:02d}T00:00:00+00:00",),
        )
    conn.execute(
        "INSERT INTO predictions (user_id, chat_id, symbol, mode, created_at, direction, result)"
        " VALUES (5,5,'ETHUSDT','futures','2026-01-01T00:00:00+00:00','LONG','ENTRY_FILLED')"
    )
    conn.commit()
    conn.close()

    a.prune_prediction_history(5)

    conn = sqlite3.connect(a.DB_PATH)
    open_rows = conn.execute(
        "SELECT COUNT(*) FROM predictions WHERE result IN ('PENDING_ENTRY','ENTRY_FILLED')"
    ).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    conn.close()
    assert open_rows == 1, "lệnh đang mở phải sống sót qua prune"
    assert total == 11, "prune chỉ cắt 10 dòng terminal cũ nhất"


# ─── Sleep window ─────────────────────────────────────────────────────────────

def test_sleep_equals_wake_is_not_permanent_sleep(monkeypatch):
    """sleep == wake used to make the expression always true → autoscan disabled forever, with no warning."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    monkeypatch.setattr(a, "AUTOSCAN_SLEEP_HOUR_VN", 0)
    monkeypatch.setattr(a, "AUTOSCAN_WAKE_HOUR_VN", 0)

    from datetime import datetime, timedelta, timezone
    w = a.maintain_auto_scan_daily_window(
        datetime(2026, 10, 6, 3, 0, tzinfo=timezone(timedelta(hours=7))), allow_wipe=False)
    assert w["in_sleep_window"] is False, "không cấu hình nghĩa là KHÔNG có cửa sổ ngủ"


# ─── Spot OCO endpoint + atomic slot claim ────────────────────────────────

_FILTERS = {"tick": 0.01, "step": 0.001, "min_notional": 5,
            "min_qty": 0.00001, "base_asset": "BTC"}


def _spot_fake(calls, *, oco_result=None, oco_error=None, legacy_result=None,
               legacy_error=None, btc_free="1.00000000", otoco_error=None,
               entry_status="FILLED", pending_dead=False):
    """Fake signed_request for the spot flow (entry + OCO)."""

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("/api/v3/account"):
            # _free_base_qty / spot_fee_rate doc day — phai tra ve du lieu.
            return {"balances": [{"asset": "BTC", "free": btc_free, "locked": "0"}],
                    "commissionRates": {"maker": "0.001", "taker": "0.001"}}
        if path.endswith("/orderList/otoco"):
            if otoco_error is not None:
                raise otoco_error
            return {"orderListId": 4242,
                    "orderReports": [
                        {"type": "LIMIT", "side": "BUY", "orderId": 7,
                         "clientOrderId": params.get("workingClientOrderId")},
                        {"type": "LIMIT_MAKER", "side": "SELL", "orderId": 8,
                         "clientOrderId": params.get("pendingAboveClientOrderId")},
                        {"type": "STOP_LOSS", "side": "SELL", "orderId": 9,
                         "clientOrderId": params.get("pendingBelowClientOrderId")},
                    ]}
        if path.endswith("/api/v3/orderList/oco"):
            if oco_error is not None:
                raise oco_error
            if oco_result is not None:
                return oco_result
            # Mac dinh nhu phan hoi that cua exchange (orderListId + 2 leg).
            return {"orderListId": 4242,
                    "orders": [
                        {"clientOrderId": params.get("aboveClientOrderId"), "orderId": 9001},
                        {"clientOrderId": params.get("belowClientOrderId"), "orderId": 9002},
                    ]}
        if path.endswith("/api/v3/order/oco"):
            if legacy_error is not None:
                raise legacy_error
            return legacy_result or {}
        if path.endswith("/api/v3/order") and method == "POST":
            if params.get("type") == "MARKET":
                return {"orderId": 7, "clientOrderId": "spot-eth-1-e",
                        "status": entry_status,
                        "executedQty": "0.01" if entry_status == "FILLED" else "0"}
            return {"orderId": 7, "clientOrderId": "spot-eth-1-e"}
        if path.endswith("/api/v3/order") and method == "GET":
            if pending_dead and str(params.get("origClientOrderId") or "").endswith("-tp"):
                raise binance_executor.ExecutorError(-2011, "Order does not exist.")
            return {"status": entry_status,
                    "executedQty": "0.01" if entry_status == "FILLED" else "0"}
        return {}

    return fake


def _futu_fake(calls):
    """Fake signed_request cho place_futures_plan (khong loi)."""

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/fapi/v1/leverage"):
            return {}
        if path.endswith("/fapi/v1/algoOrder"):
            return {"algoId": 1000 + len(calls)}
        if path.endswith("/fapi/v1/order") and method == "POST":
            return {"orderId": 555}
        if path.endswith("/fapi/v1/order") and method == "GET":
            return {"status": "NEW", "executedQty": "0"}
        return {}

    return fake


def test_spot_market_entry_then_oco(monkeypatch):
    """NO tp2 → OTOCO: entry + TP + SL sent in the SAME single request (task 2).

    It used to place the entry and then attach the OCO in a background task; OTOCO lets the exchange attach it on the fill
    → survives restarts in parallel, no more naked-position problem when the bot dies midway.
    """
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request", _spot_fake(calls))
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    result = binance_executor.place_spot_plan(
        "ETHUSDT", 2700.0, 2750.0, 2680.0, 0.01, ("k", "s"), "spot-eth-1",
        fill_timeout=0, poll_seconds=0)

    market = [prm for m, p, prm in calls
              if m == "POST" and p.endswith("/api/v3/order")]
    oco = [prm for m, p, prm in calls if p.endswith("/orderList/oco")]
    assert len(market) == 1 and market[0]["type"] == "MARKET"
    assert len(oco) == 1
    assert oco[0]["abovePrice"] == "2750"
    assert oco[0]["belowStopPrice"] == "2680"
    assert result["market_entry"] is True
    assert result["protected"] is True


def test_spot_market_oco_uses_executed_qty(monkeypatch):
    """PHI spot tinh vao coin: pendingQuantity = qty DAY bi exchange bo qua IM LANG.

    Da gap that tren demo: mua 0.01 khi chi con bui 9.2e-6 → khop xong `lenh treo: 0`,
    position tran ma khong co loi nao. Phai kep bang free_before + qty*(1-phi).
    """
    calls = []
    monkeypatch.setattr(
        binance_executor, "signed_request",
        _spot_fake(calls, btc_free="0.00900000"),
    )
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    result = binance_executor.place_spot_plan(
        "ETHUSDT", 2700.0, 2750.0, 2680.0, 0.01, ("k", "s"), "spot-eth-1",
        fill_timeout=0, poll_seconds=0)

    prm = next(prm for m, p, prm in calls if p.endswith("/orderList/oco"))
    assert prm["quantity"] == "0.009"
    assert result["protected"] is True


def test_spot_market_entry_is_protected_by_oco(monkeypatch):
    """Da khop ma exchange bo qua pending → PHAI bao protected=False de safety net chay."""
    calls = []
    monkeypatch.setattr(
        binance_executor, "signed_request",
        _spot_fake(calls, entry_status="FILLED"),
    )
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    result = binance_executor.place_spot_plan(
        "ETHUSDT", 2700.0, 2750.0, 2680.0, 0.01, ("k", "s"), "spot-eth-1",
        fill_timeout=1, poll_seconds=0)

    assert result["filled"] is True
    assert result["protected"] is True
    assert any(p.endswith("/orderList/oco") for _, p, _ in calls)


def test_post_oco_uses_new_endpoint(monkeypatch):
    """POST /api/v3/order/oco bi deprecated 2024-04-02; con dung la TP/SL spot treo chet."""
    calls = []
    monkeypatch.setattr(
        binance_executor, "signed_request",
        _spot_fake(calls, oco_result={
            "orderListId": 555,
            "orders": [
                {"clientOrderId": "p-tp", "orderId": 9001},
                {"clientOrderId": "p-sl", "orderId": 9002},
            ],
        }),
    )

    out = binance_executor._post_oco(
        "https://x", "k", "s", "ETHUSDT",
        tp_price=2750.0, sl_price=2680.0, tp_coid="p-tp", sl_coid="p-sl",
        qty_sell=0.01, flt=dict(_FILTERS))

    oco = [(m, p, prm) for m, p, prm in calls if p.endswith("/api/v3/orderList/oco")]
    assert len(oco) == 1, "phai goi dung 1 lan OCO"
    prm = oco[0][2]
    assert prm["aboveType"] == "LIMIT_MAKER"
    assert prm["belowType"] == "STOP_LOSS"
    assert prm["abovePrice"] == "2750" and prm["belowStopPrice"] == "2680"
    # Khong gui tham so khong ton tai (truoc do gui timeInForce + newClientOrderId).
    assert "timeInForce" not in prm and "newClientOrderId" not in prm
    assert out["oco_list_id"] == 555
    assert out["tp_leg_order_id"] == 9001
    assert out["sl_leg_order_id"] == 9002


def test_post_oco_falls_back_to_legacy_only_on_404(monkeypatch):
    """Host cu chua co endpoint moi → thu lai endpoint deprecated 1 lan."""
    calls = []
    monkeypatch.setattr(
        binance_executor, "signed_request",
        _spot_fake(calls,
                   oco_error=binance_executor.ExecutorError(404, "Not Found"),
                   legacy_result={"orderListId": 777, "orders": []}),
    )

    out = binance_executor._post_oco(
        "https://x", "k", "s", "ETHUSDT",
        tp_price=2750.0, sl_price=2680.0, tp_coid="p-tp", sl_coid="p-sl",
        qty_sell=0.01, flt=dict(_FILTERS))

    oco_paths = [p for _, p, _ in calls if p.endswith("/oco")]
    assert oco_paths == ["/api/v3/orderList/oco", "/api/v3/order/oco"]
    legacy = next(prm for _, p, prm in calls if p == "/api/v3/order/oco")
    assert legacy["limitClientOrderId"] == "p-tp"
    assert legacy["stopClientOrderId"] == "p-sl"
    assert "timeInForce" not in legacy
    assert out["oco_list_id"] == 777


def test_post_oco_no_fallback_on_business_error(monkeypatch):
    """Loi nghiep vu (-2011...) KHONG duoc fallback: luc do co the sinh OCO trung."""
    calls = []
    monkeypatch.setattr(
        binance_executor, "signed_request",
        _spot_fake(calls, oco_error=binance_executor.ExecutorError(-2011, "Order does not exist.")),
    )

    with pytest.raises(binance_executor.ExecutorError):
        binance_executor._post_oco(
            "https://x", "k", "s", "ETHUSDT",
            tp_price=2750.0, sl_price=2680.0, tp_coid="p-tp", sl_coid="p-sl",
            qty_sell=0.01, flt=dict(_FILTERS))

    oco_paths = [p for _, p, _ in calls if p.endswith("/oco")]
    assert oco_paths == ["/api/v3/orderList/oco"], "khong duoc thu endpoint cu khi loi nghiep vu"


def test_attach_spot_oco_sells_when_oco_fails(monkeypatch):
    """Gan OCO that bai → PHAI ban ngay thi truong, khong de position tran."""
    calls = []
    monkeypatch.setattr(
        binance_executor, "signed_request",
        _spot_fake(calls, oco_error=binance_executor.ExecutorError(-2011, "Order does not exist.")),
    )
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    with pytest.raises(binance_executor.ExecutorError) as exc_info:
        binance_executor.attach_spot_oco("https://x", ("k", "s"), "ETHUSDT",
                                         2750.0, 2680.0, "spot-eth-1", 0.01)
    assert "ĐÃ BÁN NGAY" in exc_info.value.msg

    market_sells = [prm for m, p, prm in calls
                    if m == "POST" and p.endswith("/api/v3/order") and prm.get("type") == "MARKET"]
    assert len(market_sells) == 1, "phai ban ngay 1 lenh market"
    # Khong duoc gui lenh endpoint cu.
    assert not any(p == "/api/v3/order/oco" for _, p, _ in calls)


def test_attach_spot_oco_two_legs_when_tp2(monkeypatch):
    """Co tp2 → 2 OCO rieng: 70% o tp1, 30% o tp2, ca 2 deu kem SL (task 1)."""
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request", _spot_fake(calls))
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    out = binance_executor.attach_spot_oco("https://x", ("k", "s"), "ETHUSDT",
                                           2750.0, 2680.0, "spot-eth-1", 0.01, tp2=2800.0)

    oco = [prm for m, p, prm in calls if p.endswith("/api/v3/orderList/oco")]
    assert len(oco) == 2, "phai co 2 OCO khi co tp2"
    expected_q1, expected_q2 = binance_executor.split_tp_qty(0.01, 0.001)
    assert oco[0]["quantity"] == binance_executor._fmt(expected_q1) and oco[0]["abovePrice"] == "2750"
    assert oco[1]["quantity"] == binance_executor._fmt(expected_q2) and oco[1]["abovePrice"] == "2800"
    # Ca 2 deu co SL cung gia; coid khac nhau de khong chan nhau.
    assert oco[0]["belowStopPrice"] == "2680" and oco[1]["belowStopPrice"] == "2680"
    assert oco[0]["aboveClientOrderId"] == "spot-eth-1-tp"
    assert oco[1]["aboveClientOrderId"] == "spot-eth-1-tp2"
    assert oco[0]["belowClientOrderId"] == "spot-eth-1-sl"
    assert oco[1]["belowClientOrderId"] == "spot-eth-1-sl2"
    # Tong 2 OCO = toan bo so ban duoc (khong ro ra).
    assert abs(float(oco[0]["quantity"]) + float(oco[1]["quantity"]) - 0.01) < 1e-12
    assert out["tp2_oco_list_id"] == 4242
    assert out["qty_tp1"] == expected_q1 and out["qty_tp2"] == expected_q2


def test_attach_spot_oco_zero_tp1_share_only_posts_tp2(monkeypatch):
    """tp1_share=0 → skip OCO-A, the whole qty sits on OCO-B at tp2."""
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request", _spot_fake(calls))
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(_FILTERS))

    out = binance_executor.attach_spot_oco("https://x", ("k", "s"), "ETHUSDT",
                                           2750.0, 2680.0, "spot-eth-1", 0.01,
                                           tp2=2800.0, tp1_share=0.0)

    oco = [prm for m, p, prm in calls if p.endswith("/api/v3/orderList/oco")]
    assert len(oco) == 1, "tp1_share=0 thi chi duoc tao OCO-B"
    assert oco[0]["abovePrice"] == "2800"
    assert oco[0]["quantity"] == binance_executor._fmt(0.01)
    assert oco[0]["aboveClientOrderId"] == "spot-eth-1-tp2"
    assert out.get("oco_list_id") is None
    assert out["qty_tp1"] == 0.0 and out["qty_tp2"] == 0.01


def test_split_tp_qty_respects_step_and_sum(monkeypatch):
    """Tach 70/30 phai la boi stepSize (khong thi exchange tra -1111) va tong dung qty."""
    # step 0.001: the result is a multiple of step thanks to the default utility split.
    q1, q2 = binance_executor.split_tp_qty(0.023, 0.001)
    assert q1 + q2 == 0.023
    assert q1 == binance_executor._floor_to(0.023 * binance_executor.DEFAULT_TP1_SHARE, 0.001)
    # qty khong phai boi step -> tu floor
    q1, q2 = binance_executor.split_tp_qty(0.0075, 0.001)
    assert q1 + q2 == 0.007
    # qua nho de chia -> don het vao TP1
    assert binance_executor.split_tp_qty(0.001, 0.001) == (0.001, 0.0)
    # tong luon bang qty da floor
    for qty, step in ((1.0, 0.01), (5.0, 0.0001), (0.02, 0.001), (0.00002, 1e-05)):
        q1, q2 = binance_executor.split_tp_qty(qty, step)
        assert abs(q1 + q2 - binance_executor._floor_to(qty, step)) < 1e-12
        assert binance_executor._floor_to(q1, step) == q1
        assert binance_executor._floor_to(q2, step) == q2


def test_futures_max_leverage_reads_coin_specific_brackets(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "signed_request",
        lambda *args, **kwargs: {"data": [{"symbol": "ETHUSDT", "brackets": [
            {"initialLeverage": 75}, {"initialLeverage": 25}
        ]}]},
    )
    assert binance_executor.futures_max_leverage("https://fapi.test", "k", "s", "ETHUSDT") == 75


def test_futures_tp_split_70_30_when_tp2_present(monkeypatch):
    """A plan with tp2 → TP1/TP2 and SL1/SL2 are split in the same ratio."""
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request", _futu_fake(calls))
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001,
                                         "min_notional": 5, "min_qty": 0.001,
                                         "base_asset": "ETH"})

    result = binance_executor.place_futures_plan(
        "ETHUSDT", "LONG", 2700.0, 2750.0, 2600.0, 0.01, 20, ("k", "s"),
        "futu-eth-1", tp2=2800.0, defer_protection=False)

    algos = [prm for m, p, prm in calls if p.endswith("/fapi/v1/algoOrder")]
    tp_algos = [x for x in algos if x["type"] == "TAKE_PROFIT_MARKET"]
    sl_algos = [x for x in algos if x["type"] == "STOP_MARKET"]
    assert len(tp_algos) == 2, "phai co 2 lenh TP khi co tp2"
    assert len(sl_algos) == 2, "phai co SL1 va SL2 cho hai tranche"
    expected_q1, expected_q2 = binance_executor.split_tp_qty(0.01, 0.001)
    assert float(tp_algos[0]["quantity"]) == expected_q1
    assert float(tp_algos[1]["quantity"]) == expected_q2
    assert abs(float(tp_algos[0]["quantity"]) + float(tp_algos[1]["quantity"]) - 0.01) < 1e-12
    assert [float(x["quantity"]) for x in sl_algos] == [expected_q1, expected_q2]
    assert tp_algos[0]["triggerPrice"] == "2750"
    assert tp_algos[1]["triggerPrice"] == "2800"
    assert sl_algos[0]["triggerPrice"] == "2600"
    assert sl_algos[1]["triggerPrice"] == "2600"
    assert tp_algos[0]["clientAlgoId"] == "futu-eth-1-tp"
    assert tp_algos[1]["clientAlgoId"] == "futu-eth-1-tp2"
    assert sl_algos[0]["clientAlgoId"] == "futu-eth-1-sl"
    assert sl_algos[1]["clientAlgoId"] == "futu-eth-1-sl2"
    assert result["tp2_algo_id"] is not None
    assert result["sl2_algo_id"] is not None
    assert result["qty_tp1"] == expected_q1 and result["qty_tp2"] == expected_q2


def test_futures_tp1_full_qty_when_no_tp2(monkeypatch):
    """KHONG co tp2 → TP1 phai la TOAN BO qty (khong duoc chia 70% roi bo 30% lai troi)."""
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request", _futu_fake(calls))
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001,
                                         "min_notional": 5, "min_qty": 0.001,
                                         "base_asset": "ETH"})

    result = binance_executor.place_futures_plan(
        "ETHUSDT", "LONG", 2700.0, 2750.0, 2600.0, 0.01, 20, ("k", "s"), "futu-eth-1",
        defer_protection=False)

    algos = [prm for m, p, prm in calls if p.endswith("/fapi/v1/algoOrder")]
    tp_algos = [x for x in algos if x["type"] == "TAKE_PROFIT_MARKET"]
    sl_algos = [x for x in algos if x["type"] == "STOP_MARKET"]
    assert len(tp_algos) == 1, "khong co tp2 thi chi 1 lenh TP"
    assert float(tp_algos[0]["quantity"]) == 0.01, "TP1 phai la toan bo qty"
    assert float(sl_algos[0]["quantity"]) == 0.01
    assert result["tp2_algo_id"] is None
    assert result["qty_tp2"] == 0.0


def test_claim_auto_scan_slot_is_atomic(monkeypatch):
    """2 processes sharing bot.db used to pass the check-then-set gate → both scan, both place duplicate orders."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_state")
    conn.commit()
    conn.close()

    assert a.claim_auto_scan_slot("2026-10-06T00:00:00+00:00") is True
    # The second side claims the same slot → it must be refused.
    assert a.claim_auto_scan_slot("2026-10-06T00:00:00+00:00") is False
    # A different slot can be claimed.
    assert a.claim_auto_scan_slot("2026-10-06T01:00:00+00:00") is True

    # The claim must also write last_scan_at so the Mini App can still show "last scan".
    assert a._auto_scan_state_get("last_scan_at") is not None


def _seed_spot_signal(a, plan_id, tp_algo_id=None):
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.execute(
        "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
        " prediction_id, plan_id, order_status, sl, tp1, qty, tp_algo_id)"
        " VALUES (7,1,'ETHUSDT','spot','BUY','2026-10-06T00:00:00+00:00', 9501, ?, 'placed',"
        " 2680.0, 2750.0, 0.01, ?)",
        (plan_id, tp_algo_id),
    )
    conn.commit()
    conn.close()


def test_ensure_spot_protection_protects_filled_entry(monkeypatch):
    """Entry spot da khop ma TREN SAN chua co OCO → phai gan OCO (khong de position tran)."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_spot_signal(a, "spot-eth-1")

    from execution import executor as binance_executor
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a_, **k: {"status": "FILLED", "executed": 0.01})
    # Hoi TREN SAN: khong co TP/SL → phai gan
    monkeypatch.setattr(binance_executor, "spot_pending_state",
                        lambda *a_, **k: {"alive": False, "list_id": None})
    monkeypatch.setattr(binance_executor, "spot_protection_state",
                        lambda *a_, **k: {"alive": False, "filled": [],
                                          "missing": ["tp1", "sl1", "tp2", "sl2"],
                                          "unknown": False, "complete": False})
    monkeypatch.setattr(binance_executor, "attach_spot_oco",
                        lambda *a_, **k: {"oco_list_id": 777, "tp_leg_order_id": 1, "sl_leg_order_id": 2})

    payload = a.ensure_spot_protection()

    assert payload["candidates"] == 1 and payload["protected"] == 1, payload
    rows = a.list_session_signals(7, "spot")
    assert rows[0]["tp_algo_id"] == "777", "phai ghi oco_list_id vao ledger"


@pytest.mark.parametrize("share, expect_tp1, expect_tp2", [
    (1.0, True, False),   # whole position exits at TP1 → only OCO-A exists
    (0.0, False, True),   # whole position exits at TP2 → only OCO-B exists
])
def test_spot_protection_expects_only_the_chosen_tp_leg(monkeypatch, share, expect_tp1, expect_tp2):
    """`muc_tieu_chot` closes 100% at ONE level; the protection job must not invent the other leg."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.execute(
        "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
        " prediction_id, plan_id, order_status, sl, tp1, tp2, tp1_share, qty)"
        " VALUES (7,1,'ETHUSDT','spot','BUY','2026-10-06T00:00:00+00:00', 9501, ?, 'placed',"
        " 2680.0, 2750.0, 2800.0, ?, 0.01)",
        (f"spot-eth-share-{share}", share),
    )
    conn.commit()
    conn.close()

    from execution import executor as binance_executor
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a_, **k: {"status": "FILLED", "executed": 0.01})
    captured = {}

    def fake_protection(base, keys, symbol, plan_id, **kwargs):
        captured.update(kwargs)
        return {"alive": True, "filled": [], "missing": [], "unknown": False, "complete": True}

    monkeypatch.setattr(binance_executor, "spot_protection_state", fake_protection)
    monkeypatch.setattr(binance_executor, "spot_pending_state",
                        lambda *a_, **k: {"alive": True, "list_id": 111, "leg": "tp1"})

    payload = a.ensure_spot_protection()

    assert captured["expect_tp1"] is expect_tp1
    assert captured["expect_tp2"] is expect_tp2
    assert payload["protected"] == 1, payload


def test_ensure_spot_protection_waits_when_not_filled(monkeypatch):
    """Lenh chua khop → KHONG gan OCO, giu nguyen cho lan job sau."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_spot_signal(a, "spot-eth-2")

    from execution import executor as binance_executor
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a_, **k: {"status": "NEW", "executed": 0})

    def boom(*a_, **k):
        raise AssertionError("khong duoc goi attach_spot_oco khi chua khop")

    monkeypatch.setattr(binance_executor, "attach_spot_oco", boom)

    payload = a.ensure_spot_protection()
    assert payload["protected"] == 0 and payload["waiting"] == 1, payload
    rows = a.list_session_signals(7, "spot")
    assert rows[0]["tp_algo_id"] in (None, ""), "van chua co OCO"


def test_ensure_spot_protection_trusts_exchange_not_db(monkeypatch):
    """DB ghi tp_algo_id nhung TREN SAN khong co → van phai gan lai (khong tin DB).

    Day la ca quyet dinh: OCO bi exchange bo qua khi khop (do phi) hoac watcher chet khi
    restart → DB noi "da bao ve" trong khi san khong co gi = position tran.
    """
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_spot_signal(a, "spot-eth-4", tp_algo_id="555")

    from execution import executor as binance_executor
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a_, **k: {"status": "FILLED", "executed": 0.01})
    monkeypatch.setattr(binance_executor, "spot_pending_state",
                        lambda *a_, **k: {"alive": False, "list_id": None})
    monkeypatch.setattr(binance_executor, "spot_protection_state",
                        lambda *a_, **k: {"alive": False, "filled": [],
                                          "missing": ["tp1", "sl1", "tp2", "sl2"],
                                          "unknown": False, "complete": False})
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *a_, **k: {"status": "GONE"})
    monkeypatch.setattr(binance_executor, "attach_spot_oco",
                        lambda *a_, **k: {"oco_list_id": 888, "tp_leg_order_id": 1})

    payload = a.ensure_spot_protection()
    assert payload["candidates"] == 1 and payload["protected"] == 1, payload
    rows = a.list_session_signals(7, "spot")
    assert rows[0]["tp_algo_id"] == "888", "phai ghi lai list id moi"


def test_ensure_spot_protection_skips_when_exchange_has_protection(monkeypatch):
    """Tren san DA co TP/SL → khong gan them (khong tao OCO trung)."""
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_spot_signal(a, "spot-eth-3", tp_algo_id="555")

    from execution import executor as binance_executor
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a_, **k: {"status": "FILLED", "executed": 0.01})
    monkeypatch.setattr(binance_executor, "spot_pending_state",
                        lambda *a_, **k: {"alive": True, "list_id": 555})
    monkeypatch.setattr(binance_executor, "spot_protection_state",
                        lambda *a_, **k: {"alive": True, "filled": [],
                                          "missing": [], "unknown": False,
                                          "complete": True})

    def boom(*a_, **k):
        raise AssertionError("khong duoc gan OCO khi tren san da co TP/SL")

    monkeypatch.setattr(binance_executor, "attach_spot_oco", boom)

    payload = a.ensure_spot_protection()
    assert payload["candidates"] == 1 and payload["protected"] == 1, payload


def test_spot_protection_state_detects_canceled_sl(monkeypatch):
    statuses = {
        "spot-sl-tp": "NEW",
        "spot-sl-sl": "CANCELED",
        "spot-sl-tp2": "NEW",
        "spot-sl-sl2": "NEW",
    }

    def fake(base, key, secret, method, path, params):
        return {"status": statuses[params["origClientOrderId"]]}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    state = binance_executor.spot_protection_state(
        "base", ("k", "s"), "ETHUSDT", "spot-sl")

    assert state["missing"] == ["sl1"]
    assert state["filled"] == []
    assert state["alive"] is True
    assert state["unknown"] is False


def test_ensure_spot_protection_rearms_missing_sl(monkeypatch):
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_spot_signal(a, "spot-eth-repair", tp_algo_id="555")
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET tp2_algo_id='666', "
            "list_client_order_id='old-list', tp2_list_client_order_id='old-list2' "
            "WHERE plan_id='spot-eth-repair'")
        conn.commit()

    from execution import executor as binance_executor
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a_, **k: {"status": "FILLED", "executed": 0.01})
    monkeypatch.setattr(binance_executor, "spot_pending_state",
                        lambda *a_, **k: {"alive": True, "list_id": 555, "leg": "tp1"})
    monkeypatch.setattr(binance_executor, "spot_protection_state",
                        lambda *a_, **k: {"alive": True, "filled": [],
                                          "missing": ["sl1"], "unknown": False,
                                          "complete": False})
    cancelled = []
    monkeypatch.setattr(
        binance_executor, "spot_cancel_oco",
        lambda *a_, **k: cancelled.append((k.get("order_list_id"),
                                           k.get("list_client_order_id"))) or {"status": "CANCELED"})
    attached = []
    monkeypatch.setattr(
        binance_executor, "attach_spot_oco",
        lambda *a_, **k: attached.append((a, k)) or {
            "oco_list_id": 777, "tp2_oco_list_id": 888,
            "list_client_order_id": "new-list", "tp2_list_client_order_id": "new-list2",
        })

    payload = a.ensure_spot_protection()

    assert payload["candidates"] == 1 and payload["protected"] == 1, payload
    assert {"555", "666"} <= {str(item[0]) for item in cancelled}
    assert attached
    with sqlite3.connect(a.DB_PATH) as conn:
        row = conn.execute(
            "SELECT intent_status, tp_algo_id, tp2_algo_id, list_client_order_id, "
            "tp2_list_client_order_id FROM auto_scan_signals WHERE plan_id='spot-eth-repair'"
        ).fetchone()
    assert row == ("protected", "777", "888", "new-list", "new-list2")


def test_ensure_spot_protection_rearms_when_all_legs_canceled(monkeypatch):
    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_spot_signal(a, "spot-eth-repair-all", tp_algo_id="555")

    from execution import executor as binance_executor
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "spot_order_state",
                        lambda *a_, **k: {"status": "FILLED", "executed": 0.01})
    # Old helper says "completed" because TP legs were canceled; with no filled
    # leg this must NOT close the ledger. Policy 1 rebuilds protection.
    monkeypatch.setattr(binance_executor, "spot_pending_state",
                        lambda *a_, **k: {"alive": False, "list_id": None,
                                          "completed": True})
    monkeypatch.setattr(binance_executor, "spot_protection_state",
                        lambda *a_, **k: {"alive": False, "filled": [],
                                          "missing": ["tp1", "sl1"], "unknown": False,
                                          "complete": False})
    monkeypatch.setattr(binance_executor, "spot_cancel_oco",
                        lambda *a_, **k: {"status": "GONE"})
    monkeypatch.setattr(
        binance_executor, "attach_spot_oco",
        lambda *a_, **k: {"oco_list_id": 999, "tp_leg_order_id": 1,
                          "sl_leg_order_id": 2})

    payload = a.ensure_spot_protection()

    assert payload["candidates"] == 1 and payload["protected"] == 1, payload
    assert payload["settled"] == 0, "canceled protection must not close the plan"
    with sqlite3.connect(a.DB_PATH) as conn:
        row = conn.execute(
            "SELECT intent_status, order_status FROM auto_scan_signals "
            "WHERE plan_id='spot-eth-repair-all'").fetchone()
    assert row == ("protected", "placed")


def test_claim_slot_second_caller_gets_skipped_payload(monkeypatch):
    import asyncio

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_state")
    conn.commit()
    conn.close()

    first = asyncio.run(a._run_auto_scan_cycle(bot=None, force=True))
    assert first.get("skipped") is False, "lần chạy đầu phải đi tiếp (kể cả khi không có user)"

    second = asyncio.run(a._run_auto_scan_cycle(bot=None, force=True))
    assert second.get("skipped") is True
    assert "claim" in str(second.get("reason") or "")


# ─── Round 3d: 5 last bugs + orphaned SL when TP fills ─────────────────────────────

def test_startup_prune_uses_hidden_limit_for_hidden_group(tmp_path, monkeypatch):
    """Nhom an (NO_TRADE/REJECTED) phai giu theo HIDDEN limit (5), khong phai VISIBLE (10)."""
    db = str(tmp_path / "prune.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    analyze.init_prediction_db()  # tao bang

    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM predictions")
    for i in range(8):  # nhom an → phai bi cat xuong 5
        conn.execute(
            "INSERT INTO predictions (user_id, chat_id, symbol, mode, created_at, direction, result)"
            " VALUES (5,5,'ETHUSDT','futures',?,'LONG','NO_TRADE')",
            (f"2026-01-{i + 1:02d}T00:00:00+00:00",))
    for i in range(12):  # nhom hien thi → giu 10
        conn.execute(
            "INSERT INTO predictions (user_id, chat_id, symbol, mode, created_at, direction, result)"
            " VALUES (5,5,'BTCUSDT','futures',?,'LONG','WIN')",
            (f"2026-02-{i + 1:02d}T00:00:00+00:00",))
    conn.commit()
    conn.close()

    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    analyze.init_prediction_db()  # chay lai startup prune

    conn = sqlite3.connect(db)
    hidden = conn.execute("SELECT COUNT(*) FROM predictions WHERE result='NO_TRADE'").fetchone()[0]
    visible = conn.execute("SELECT COUNT(*) FROM predictions WHERE result NOT IN "
                           "('NO_TRADE','REJECTED_PLAN')").fetchone()[0]
    conn.close()
    assert analyze.HIDDEN_LEARNING_RETENTION_LIMIT == 5
    assert hidden == analyze.HIDDEN_LEARNING_RETENTION_LIMIT, \
        f"nhom an phai giu {analyze.HIDDEN_LEARNING_RETENTION_LIMIT}, got {hidden}"
    assert visible == analyze.VISIBLE_PREDICTION_RETENTION_LIMIT


def test_wipe_runs_when_bot_missed_the_night_window(monkeypatch):
    """Bot down qua dem → phai wipe vao lan dau chay len, khong bi bo qua mai mai."""
    from datetime import datetime, timedelta, timezone

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    monkeypatch.setattr(a, "AUTOSCAN_SLEEP_HOUR_VN", 0)
    monkeypatch.setattr(a, "AUTOSCAN_WAKE_HOUR_VN", 7)

    conn = sqlite3.connect(a.DB_PATH)
    conn.execute("DELETE FROM auto_scan_state")
    conn.execute("DELETE FROM auto_scan_signals")
    for pid, sym in ((9601, "ETHUSDT"), (9602, "BTCUSDT")):
        conn.execute(
            "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
            " prediction_id, plan_id, order_status) VALUES (7,1,?, 'futures','LONG',"
            " '2026-10-05T01:00:00+00:00', ?, 'futu-x-1', 'pending')",
            (sym, pid))
    conn.commit()
    conn.close()

    # Lan wipe cu nay = hom qua → da bo qua ca dem, moi bot day len luc 10:00 (qua gio wake)
    a._auto_scan_state_set("signals_wiped_day", "2026-10-05")
    tz7 = timezone(timedelta(hours=7))
    result = a.maintain_auto_scan_daily_window(datetime(2026, 10, 6, 10, 0, tzinfo=tz7))
    assert result["in_sleep_window"] is False, "10:00 khong con trong cua so ngu"
    assert result["signals_wiped"] == 0, f"khong duoc xoa lich su session, got {result}"

    # Van chi wipe 1 lan/ngay
    result2 = a.maintain_auto_scan_daily_window(datetime(2026, 10, 6, 11, 0, tzinfo=tz7))
    assert result2["signals_wiped"] == 0, "khong duoc wipe lan 2 trong cung ngay"


def _can_release(monkeypatch, *, entry_status, position):
    from execution import executor as ex
    monkeypatch.setattr(ex, "futures_entry_state",
                        lambda *a, **k: {"status": entry_status, "executed": 0.0})
    monkeypatch.setattr(ex, "has_open_futures_position", lambda *a, **k: position)
    return analyze._can_release_futures_protection(("k", "s"), "ETHUSDT", 111)


def test_can_release_futures_protection_gates(monkeypatch):
    """Chi goc khi entry khong con mo VA khong con vi the — thieu 1 trong 2 la KHONG duoc goc."""
    assert _can_release(monkeypatch, entry_status="NEW", position=False)[0] is False
    assert _can_release(monkeypatch, entry_status="PARTIALLY_FILLED", position=False)[0] is False
    assert _can_release(monkeypatch, entry_status="FILLED", position=True)[0] is False
    assert _can_release(monkeypatch, entry_status="FILLED", position=False)[0] is True
    # Entry khong con (da bi huy/ khong tim thay) nhung van khong con vi the → goc duoc
    assert _can_release(monkeypatch, entry_status="GONE", position=False)[0] is True

    # Khong doc duoc vi the → KHONG phan doan, giu nguyen
    from execution import executor as ex
    monkeypatch.setattr(ex, "futures_entry_state",
                        lambda *a, **k: {"status": "FILLED", "executed": 0.0})
    monkeypatch.setattr(ex, "has_open_futures_position", lambda *a, **k: None)
    assert analyze._can_release_futures_protection(("k", "s"), "ETHUSDT", 111)[0] is False


def _seed_futures_signal(a, plan_id, *, order_status="placed"):
    conn = sqlite3.connect(a.DB_PATH)
    try:
        conn.execute("DELETE FROM auto_scan_signals")
        conn.execute(
            "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
            " prediction_id, plan_id, order_status, entry_order_id, tp_algo_id, tp2_algo_id,"
            " sl_algo_id)"
            " VALUES (7,1,'ETHUSDT','futures','LONG','2026-10-06T00:00:00+00:00', 9701, ?, ?,"
            " 111, 112, 113, 114)",
            (plan_id, order_status),
        )
        conn.commit()
    finally:
        conn.close()


def test_ensure_no_futures_orphan_protection_releases(monkeypatch):
    """TP da khop, vi the da dong ma SL con treo → PHAI goc (Binance khong tu huy)."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_futures_signal(a, "futu-eth-77-9")

    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "futures_entry_state",
                        lambda *x, **k: {"status": "FILLED", "executed": 0.0})
    monkeypatch.setattr(ex, "open_futures_algo_orders", lambda *x, **k: [])
    monkeypatch.setattr(ex, "has_open_futures_position", lambda *x, **k: False)
    calls = []
    monkeypatch.setattr(
        ex, "cancel_futures_algo_orders",
        lambda keys, symbol, ids: (calls.append([i for i in ids if i]),
                                   [{"kind": "algo", "symbol": symbol, "algo_id": i}
                                    for i in ids if i])[1],
    )

    payload = a.ensure_no_futures_orphan_protection()

    assert payload["candidates"] == 1 and payload["released"] == 1, payload
    # entry=111, tp=112, tp2=113, sl=114 → goc 3 lenh TP/SL
    assert calls and calls[0] == ["112", "113", "114"], f"phai goc ca TP1+TP2+SL, got {calls}"
    rows = a.list_session_signals(7, "futures")
    assert rows[0]["order_status"] == "closed", "phai doi trang thai de khong goc lai"


def test_ensure_no_futures_orphan_protection_keeps_live_position(monkeypatch):
    """Van con vi the → KHONG duoc goc TP/SL (dang bao ve vi the)."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _seed_futures_signal(a, "futu-eth-77-8")

    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "futures_entry_state",
                        lambda *x, **k: {"status": "FILLED", "executed": 0.0})
    monkeypatch.setattr(ex, "open_futures_algo_orders", lambda *x, **k: [])
    monkeypatch.setattr(ex, "has_open_futures_position", lambda *x, **k: True)

    def boom(*a, **k):
        raise AssertionError("khong duoc goc TP/SL khi van con vi the")

    monkeypatch.setattr(ex, "cancel_futures_algo_orders", boom)

    payload = a.ensure_no_futures_orphan_protection()
    assert payload["released"] == 0 and payload["waiting"] == 1, payload
    rows = a.list_session_signals(7, "futures")
    assert rows[0]["order_status"] == "placed"


def _insert_futures_protection_row(a, *, plan_id, symbol="SHIBUSDT", exchange_symbol="1000SHIBUSDT",
                                   tp=112, tp2=None, sl=114):
    conn = sqlite3.connect(a.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO auto_scan_signals "
            "(user_id, chat_id, symbol, exchange_symbol, mode, direction, sent_at, "
            "prediction_id, plan_id, order_status, entry_order_id, tp_algo_id, "
            "tp2_algo_id, sl_algo_id, sl2_algo_id) "
            "VALUES (7,1,?,?, 'futures','LONG','2026-10-06T00:00:00+00:00', ?, ?, "
            "'placed', 111, ?, ?, ?, ?)",
            (symbol, exchange_symbol, abs(hash(plan_id)) % 100000, plan_id, tp, tp2, sl,
             (sl + 1 if tp2 is not None else None)),
        )
        conn.commit()
    finally:
        conn.close()


def _algo_event(symbol, algo_id, status="FINISHED", event_type="ALGO_UPDATE"):
    return {
        "e": event_type,
        "o": {"s": symbol, "aid": algo_id, "caid": f"futu-eth-77-{algo_id}", "X": status},
    }


def test_futures_stream_matches_exchange_symbol_and_cleans_sl_siblings(monkeypatch):
    """Events use exchange_symbol (e.g. 1000SHIBUSDT) while the ledger also stores symbol; SL removes TP1+TP2."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.execute("DELETE FROM auto_scan_signals")
    _insert_futures_protection_row(a, plan_id="futu-eth-77-112", tp=112, tp2=113, sl=114)
    monkeypatch.setattr(ex, "cancel_futures_algo_orders", lambda keys, symbol, ids: [
        {"kind": "algo", "symbol": symbol, "algo_id": i} for i in ids if i
    ])

    monkeypatch.setattr(ex, "open_futures_algo_orders", lambda *a, **k: [])
    result = a.handle_futures_algo_update(7, ("k", "s"), _algo_event("1000SHIBUSDT", 115))

    assert result["handled"] is True
    assert [x["algo_id"] for x in result["canceled"]] == ["112", "113", "114"]
    row = a.list_session_signals(7, "futures")[0]
    assert row["order_status"] == "closed"


def test_futures_tp1_keeps_sl_and_tp2_then_sl_cleans_tp2(monkeypatch):
    """A TP1 partial must not remove SL/TP2; afterwards the SL must remove the now-orphaned TP2."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.execute("DELETE FROM auto_scan_signals")
    _insert_futures_protection_row(a, plan_id="futu-eth-77-113", tp=112, tp2=113, sl=114)
    calls = []
    monkeypatch.setattr(ex, "cancel_futures_algo_orders", lambda keys, symbol, ids: (
        calls.append(list(ids)),
        [{"kind": "algo", "symbol": symbol, "algo_id": i} for i in ids if i],
    )[1])

    first = a.handle_futures_algo_update(7, ("k", "s"), _algo_event("1000SHIBUSDT", 112))
    assert first["deferred"] == "tp1_partial_exit"
    assert calls == [["114"]]

    monkeypatch.setattr(ex, "open_futures_algo_orders", lambda *a, **k: [])
    second = a.handle_futures_algo_update(7, ("k", "s"), _algo_event("1000SHIBUSDT", 115))
    assert [x["algo_id"] for x in second["canceled"]] == ["113"]
    assert calls == [["114"], ["113"]]


def test_futures_tp2_event_cleans_tp1_and_sl_including_conditional_event(monkeypatch):
    """TP2 filling ends the plan; also supports Binance's conditional event type."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.execute("DELETE FROM auto_scan_signals")
    _insert_futures_protection_row(a, plan_id="futu-eth-77-115", tp=112, tp2=113, sl=114)
    calls = []
    monkeypatch.setattr(ex, "cancel_futures_algo_orders", lambda keys, symbol, ids: (
        calls.append(list(ids)),
        [{"kind": "algo", "symbol": symbol, "algo_id": i} for i in ids if i],
    )[1])

    monkeypatch.setattr(ex, "open_futures_algo_orders", lambda *a, **k: [])
    result = a.handle_futures_algo_update(
        7, ("k", "s"), _algo_event("1000SHIBUSDT", 113, event_type="CONDITIONAL_ORDER_TRADE_UPDATE"))

    assert result["handled"] is True
    assert [x["algo_id"] for x in result["canceled"]] == ["112", "114", "115"]
    assert calls == [["112", "114", "115"]]


def test_futures_plan_without_tp2_tp1_event_cancels_sl(monkeypatch):
    """Plan with only TP1: once TP1 fills the SL must be removed because the whole position is closed."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.execute("DELETE FROM auto_scan_signals")
    _insert_futures_protection_row(a, plan_id="futu-eth-77-116", tp=112, tp2=None, sl=114)
    calls = []
    monkeypatch.setattr(ex, "cancel_futures_algo_orders", lambda keys, symbol, ids: (
        calls.append(list(ids)),
        [{"kind": "algo", "symbol": symbol, "algo_id": i} for i in ids if i],
    )[1])

    monkeypatch.setattr(ex, "open_futures_algo_orders", lambda *a, **k: [])
    result = a.handle_futures_algo_update(7, ("k", "s"), _algo_event("1000SHIBUSDT", 112))

    assert [x["algo_id"] for x in result["canceled"]] == ["114"]
    assert calls == [["114"]]


def test_reconcile_cleans_tp2_when_tp1_was_already_partial_and_sl_triggered(monkeypatch):
    """If the stream misses the SL event, openAlgoOrders still has TP2 but the SL is gone → TP2 must be removed."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    with sqlite3.connect(a.DB_PATH) as conn:
        conn.execute("DELETE FROM auto_scan_signals")
    _insert_futures_protection_row(a, plan_id="futu-eth-77-114", tp=112, tp2=113, sl=114)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "futures_entry_state",
                        lambda *x, **k: {"status": "FILLED", "executed": 1.0})
    open_orders = [[{"algoId": 113}], []]
    monkeypatch.setattr(ex, "open_futures_algo_orders",
                        lambda *x, **k: open_orders.pop(0) if open_orders else [])
    monkeypatch.setattr(ex, "has_open_futures_position", lambda *x, **k: False)
    calls = []
    monkeypatch.setattr(ex, "cancel_futures_algo_orders", lambda keys, symbol, ids: (
        calls.append(list(ids)),
        [{"kind": "algo", "symbol": symbol, "algo_id": i} for i in ids if i],
    )[1])

    result = a.ensure_no_futures_orphan_protection()

    assert result["released"] == 1
    assert calls == [["112", "113", "114", "115"]]


def test_reconcile_mixed_plans_only_cleans_their_own_tp_sl(monkeypatch):
    """Plans A/C without TP2 must not be confused with plan B's TP2 on the same symbol."""
    from execution import executor as ex

    a = _analyze(monkeypatch)
    a.init_auto_scan_db()
    _insert_futures_protection_row(a, plan_id="plan-a", tp=101, tp2=None, sl=102)
    _insert_futures_protection_row(a, plan_id="plan-b", tp=201, tp2=202, sl=203)
    _insert_futures_protection_row(a, plan_id="plan-c", tp=301, tp2=None, sl=302)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "futures_entry_state",
                        lambda *x, **k: {"status": "FILLED", "executed": 1.0})
    # A has every leg gone; B is intact; C lost TP1 but the SL remains.
    monkeypatch.setattr(ex, "open_futures_algo_orders",
                        lambda *x, **k: [{"algoId": 201}, {"algoId": 202},
                                         {"algoId": 203}, {"algoId": 302}])
    monkeypatch.setattr(ex, "has_open_futures_position", lambda *x, **k: True)
    calls = []
    monkeypatch.setattr(ex, "cancel_futures_algo_orders", lambda keys, symbol, ids: (
        calls.append(list(ids)),
        [{"kind": "algo", "symbol": symbol, "algo_id": i} for i in ids if i],
    )[1])

    result = a.ensure_no_futures_orphan_protection()

    assert result["released"] == 0
    assert calls == []
    rows = {r["plan_id"]: r for r in a.list_session_signals(7, "futures")}
    assert rows["plan-a"]["order_status"] == "placed"
    assert rows["plan-b"]["order_status"] == "placed"
    assert rows["plan-c"]["order_status"] == "placed"
