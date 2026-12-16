"""Fail-closed regressions for the money paths.

1. ``trading.pnl.refresh_auto_scan_futures_pnl`` used ``init_auto_scan_db`` without
   importing it → NameError on every call (the periodic P/L repair never ran).
2. ``execution.orders.place_futures_plan`` treated an UNREADABLE entry status as
   ``executedQty = 0`` ("not filled") and walked away — a filled position whose TP/SL
   had just failed stayed naked. The exchange position is now read from positionRisk
   (a different endpoint) before deciding, and both reads are retried.
3. When BOTH reads stay unreadable the plan is neither cancelled nor aborted: the entry
   may be filling right now and a raised error leaves the symbol unwatched. The plan is
   flagged ``entry_unknown`` / ``protection_pending`` and the periodic protection loop
   (``recover_intent_ledger``) re-reads it and attaches TP/SL as soon as a position exists.
"""

import sqlite3

import pytest

from core import analyze
from credentials import auth
from execution import executor as binance_executor
from execution import orders as order_helpers
from trading import pnl


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    """The retry policy sleeps ~1s between reads; tests must not pay that latency."""
    monkeypatch.setattr(order_helpers, "_PROTECTION_FILL_RETRY_SLEEP", 0.0)


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "fail_closed.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(auth, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    return path


def test_refresh_futures_pnl_has_init_db_in_scope(db):
    """No NameError: the repair job can run even when there is nothing to repair."""
    result = pnl.refresh_auto_scan_futures_pnl(9)
    assert isinstance(result, dict)
    assert result.get("plans") == 0


def _filters(*_a, **_k):
    return {"tick": 0.01, "step": 0.001, "min_notional": 5,
            "min_qty": 0.00001, "base_asset": "BTC"}


def _insert_futures_plan(conn_db, plan, *, status="placed", intent="entry_accepted",
                         entry_order_id=9001):
    """Ledger row as the caller writes it BEFORE the order is placed (entry coid only)."""
    with sqlite3.connect(conn_db) as conn:
        conn.execute(
            """INSERT INTO auto_scan_signals
               (user_id, chat_id, symbol, exchange_symbol, mode, direction,
                sent_at, prediction_id, plan_id, order_status, intent_status,
                entry_order_id, entry_new_client_order_id,
                tp1, tp2, sl, tp1_share, qty)
               VALUES (77, 1, 'ETHUSDT', 'ETHUSDT', 'futures', 'LONG',
                       '2026-10-22T00:00:00+00:00', 777, ?, ?, ?,
                       ?, ?, 2750, NULL, 2680, 0.8, 200)""",
            (plan, status, intent, entry_order_id, f"{plan}-e"),
        )
        conn.commit()


def _ledger_row(conn_db, plan):
    with sqlite3.connect(conn_db) as conn:
        return conn.execute(
            "SELECT order_status, intent_status, close_reason, entry_new_client_order_id "
            "FROM auto_scan_signals WHERE plan_id=?", (plan,)).fetchone()



def test_unreadable_entry_status_falls_back_to_position_qty(monkeypatch):
    """Entry status unreadable + SL failed → close the REAL position, never assume flat."""
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/algoOrder"):
            if params.get("type") == "STOP_MARKET":
                raise binance_executor.ExecutorError(-2021, "reject")
            return {"algoId": 111}
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            return [{"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0.004"}]
        if method == "GET" and path.endswith("/fapi/v1/order"):
            raise binance_executor.ExecutorError(-1000, "lỗi mạng khi đọc trạng thái")
        if method == "POST" and path.endswith("/fapi/v1/order"):
            return {"orderId": 555}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "_market_filters", _filters)

    with pytest.raises(binance_executor.ExecutorError) as exc_info:
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"),
            "futu-eth-1", defer_protection=False)
    assert "ĐÓNG NGAY" in exc_info.value.msg

    closes = [p for m, path, p in calls
              if m == "POST" and path.endswith("/fapi/v1/order")
              and p.get("type") == "MARKET"]
    assert closes, "phải đóng vị thế bằng lệnh MARKET"
    assert float(closes[0]["quantity"]) == 0.004, \
        "khối lượng đóng phải lấy từ positionRisk, không phải 0"


def test_unreadable_entry_and_position_queues_plan_instead_of_raising(monkeypatch, db):
    """Both reads fail after retries → no exception, entry NOT cancelled, plan flagged.

    Raising used to be the "resolution": nothing then watched that symbol. The plan must be
    queued for the protect loop instead (entry_unknown + protection_pending).
    """
    plan = "futu-eth-1"
    _insert_futures_plan(db, plan)
    calls = []
    risk_reads = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/algoOrder"):
            raise binance_executor.ExecutorError(-2021, "reject")
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            risk_reads.append(1)
            if len(risk_reads) == 1:
                return []  # the one-way pre-check before the entry is placed
            raise binance_executor.ExecutorError(-1000, "mất mạng")
        if method == "GET" and path.endswith("/fapi/v1/order"):
            raise binance_executor.ExecutorError(-1000, "mất mạng")
        if method == "POST" and path.endswith("/fapi/v1/order"):
            return {"orderId": 555}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "_market_filters", _filters)

    result = binance_executor.place_futures_plan(
        "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"),
        plan, defer_protection=False)

    # (1) a normal result dict — not an exception
    assert result["protection_pending"] is True
    assert result["entry_unknown"] is True
    assert result["filled"] is False
    assert result["executed"] == 0.0
    assert result["status"] == "UNKNOWN"
    assert result["entry_order_id"] == 555

    # (2) the entry must NOT be cancelled and nothing may be sold blind
    assert not [p for m, path, p in calls
                if m == "DELETE" and path.endswith("/fapi/v1/order")], \
        "không được hủy entry khi chưa biết trạng thái khớp"
    assert not [p for m, path, p in calls
                if m == "POST" and path.endswith("/fapi/v1/order") and p.get("type") == "MARKET"], \
        "không được bán mù khi chưa biết khối lượng"

    # (3) both endpoints were retried (3 attempts each) before giving up
    order_reads = [1 for m, path, _ in calls
                   if m == "GET" and path.endswith("/fapi/v1/order")]
    assert len(order_reads) == 3
    assert len(risk_reads) == 1 + 3  # 1 pre-check + 3 retries

    # (4) the persistent marker the periodic loop picks up
    order_status, intent_status, note, entry_coid = _ledger_row(db, plan)
    assert intent_status == "entry_unknown"
    assert order_status == "placed", "plan vẫn sống, không bị đánh dấu hủy/đóng"
    assert entry_coid == f"{plan}-e"
    assert f"{plan}-e" in (note or ""), "ghi chú phải nêu clientOrderId của entry"
    assert "PROTECTION_PENDING" in (note or "")

    # (5) the plan still counts as LIVE: capital stays committed and the agent cannot re-scan
    # as if the symbol were flat.
    assert analyze._symbols_with_live_order(77, "futures") == {"ETHUSDT"}
    assert analyze._auto_scan_symbol_has_active_plan(77, "futures", "ETHUSDT") is True


def test_entry_read_retry_then_success_closes_the_real_position(monkeypatch):
    """First entry read fails, the 2nd succeeds → use it (0.004) and close exactly that."""
    calls = []
    order_reads = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/algoOrder"):
            if params.get("type") == "STOP_MARKET":
                raise binance_executor.ExecutorError(-2021, "reject")
            return {"algoId": 111}
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            return [{"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0.004"}]
        if method == "GET" and path.endswith("/fapi/v1/order"):
            order_reads.append(1)
            if len(order_reads) == 1:
                raise binance_executor.ExecutorError(-1000, "lỗi mạng tạm thời")
            return {"orderId": 555, "status": "FILLED", "executedQty": "0.004"}
        if method == "POST" and path.endswith("/fapi/v1/order"):
            return {"orderId": 556}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "_market_filters", _filters)

    with pytest.raises(binance_executor.ExecutorError) as exc_info:
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"),
            "futu-eth-1", defer_protection=False)
    assert "ĐÓNG NGAY" in exc_info.value.msg

    # The retry succeeded on the 2nd attempt: no 3rd read, and positionRisk is not needed.
    assert len(order_reads) == 2

    closes = [p for m, path, p in calls
              if m == "POST" and path.endswith("/fapi/v1/order") and p.get("type") == "MARKET"]
    assert closes, "phải đóng vị thế đã khớp bằng lệnh MARKET"
    assert float(closes[0]["quantity"]) == 0.004


def test_protect_loop_attaches_protection_for_an_entry_unknown_plan(monkeypatch, db):
    """The recovery loop re-reads an ``entry_unknown`` plan and protects the position.

    The entry ORDER stays unreadable — exactly the state the executor queued. positionRisk
    is readable and shows a position: protection must be attached for that quantity.
    """
    plan = "futu-eth-1"
    _insert_futures_plan(db, plan, intent="entry_unknown", entry_order_id=None)
    calls = []

    def fake(base, key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/fapi/v1/order"):
            raise binance_executor.ExecutorError(-1000, "mất mạng")
        if method == "GET" and path.endswith("/fapi/v2/positionRisk"):
            return [{"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0.004"}]
        if method == "GET" and path.endswith("/fapi/v1/openAlgoOrders"):
            return []
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a, **k: False)
    monkeypatch.setattr(binance_executor, "futures_algo_order_history", lambda *a, **k: [])
    monkeypatch.setattr(binance_executor, "_market_filters", _filters)
    seen = {}
    monkeypatch.setattr(
        binance_executor, "place_futures_protection",
        lambda **kw: seen.update(kw) or {
            "tp_algo_id": 1, "tp2_algo_id": None, "sl_algo_id": 3, "sl2_algo_id": None,
        })

    actions = analyze.recover_intent_ledger(77, ("k", "s"), "futures")

    action_names = [item.get("action") for item in actions]
    assert "entry_unknown_position_found" in action_names
    assert seen["qty"] == pytest.approx(0.004)
    assert action_names[-1] in {"recreated_protection", "protection_already_present"}

    # The flag is cleared and the plan is protected, so capital/PnL stop treating it as unknown.
    with sqlite3.connect(db) as conn:
        intent_status, order_status, tp_algo, sl_algo = conn.execute(
            "SELECT intent_status, order_status, tp_algo_id, sl_algo_id "
            "FROM auto_scan_signals WHERE plan_id=?", (plan,)).fetchone()
    assert intent_status == "placed"
    assert order_status == "placed"
    assert tp_algo == "1"
    assert sl_algo == "3"



def test_agent_rows_always_carry_the_api_contract_keys(db):
    """Every /api/market agent row must expose the same key set as /api/agent-status."""
    from api import readers

    analyze.set_miniapp_agent_settings(9, "spot", "MiMi", "BTCUSDT", "5", 0, 0.8)
    rows = readers._read_agent_plans(9, "spot")
    assert rows
    for row in rows:
        for key in ("name", "symbol", "state", "has_plan", "entry", "sl", "tp1", "tp2",
                    "entry_status", "sl_status", "tp1_status", "tp2_status", "pnl",
                    "last_scan_at", "leverage", "qty", "tp1_share", "configured",
                    "mark_price"):
            assert key in row, f"thiếu key {key} trong row {row.get('name')}"
        assert row["mark_price"] is None
        assert row["leverage"] == 0, "Spot không có đòn bẩy — phải trả 0"
