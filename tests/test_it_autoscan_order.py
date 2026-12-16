"""IT: Auto Scan → PLACE ORDER (futures + spot) → ledger → CANCEL order.

Only the HTTP boundary (signed_request / public_get) and the LLM are mocked; the whole
executor + analyze code runs for REAL. No network needed — it runs in CI.

Purpose: catch bugs that only show up when the 2 layers are wired together (e.g. a plan_id without scope,
tp2 lost while passing through 4 layers, a wrong OCO coid...).
"""
import asyncio
import json
import os
import sqlite3

import pytest

from core import analyze
from execution import executor as binance_executor
from credentials import key_store
_TMP = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".pytest_it")
_DB = os.path.join(_TMP, "it_autoscan.db")


@pytest.fixture(autouse=True)
def _no_live_tick(monkeypatch):
    """E1 re-reads the live tick before placing. These ITs mock the HTTP boundary for ORDERS but
    the canned plans carry prices that never match a real tick, so the tick must be "unreadable"
    (``None``), which the gate treats as "never block" — exactly the fail-open contract."""
    async def _none(*_a, **_k):
        return None
    monkeypatch.setattr(analyze, "_live_price_at_placement", _none)


def _async(value):
    async def _inner(*a, **k):
        return value
    return _inner()


def _s(v: float) -> str:
    return binance_executor._fmt(v)


def _configure_agent(user: int, mode: str, symbol: str, qty: str, leverage: int,
                     tp1_share: float = 0.8):
    analyze.set_miniapp_agent_settings(
        user, mode, "ToTo", symbol, qty, leverage, tp1_share,
    )
    analyze.set_auto_scan_market_enabled(
        user, 1, mode, True, symbol, qty=qty, leverage=leverage,
        tp1_share=tp1_share,
    )


# ─── Fakes at the HTTP boundary (the executor still runs the real logic) ────────────────────

def _exchange_info(symbol: str, step: float, tick: float, min_notional: float, base: str):
    return {"symbols": [{
        "symbol": symbol, "status": "TRADING", "baseAsset": base,
        "quoteAsset": "USDT",
        "filters": [
            {"filterType": "PRICE_FILTER", "minPrice": "0.01",
             "maxPrice": "1000000", "tickSize": _s(tick)},
            {"filterType": "LOT_SIZE", "minQty": _s(step),
             "maxQty": "9000", "stepSize": _s(step)},
            {"filterType": "NOTIONAL", "minNotional": str(min_notional),
             "applyMinToMarket": True},
        ],
    }]}


class HttpRecorder:
    """Record every HTTP call sent to the exchange; return a valid response so the code can continue.

    entry_filled=False → the entry stays NEW (for the cases that need a hanging order cancelled);
    entry_filled=True → the entry is FILLED immediately (for the cases that need the OCO attached).
    """

    def __init__(self, *, entry_filled=False):
        self.calls = []
        self.entry_filled = entry_filled
        self._n = 0
        # The "real" filled coin amount of the latest MARKET BUY. Entry qty is now computed from the
        # USDT amount, so the fake response must echo the requested coin amount, not a hard-coded one.
        self.market_qty = None

    def _next_id(self):
        self._n += 1
        return 1000 + self._n

    def signed_request(self, base, api_key, secret, method, path, params):
        self.calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/positionSide/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/fapi/v1/leverage") or path.endswith("/multiAssetsMargin"):
            return {}
        if path.endswith("/fapi/v1/algoOrder"):
            return {"algoId": self._next_id()}
        if path.endswith("/fapi/v1/time") or path.endswith("/api/v3/time"):
            import time as _t
            return {"serverTime": int(_t.time() * 1000)}
        if path.endswith("/api/v3/account"):
            return {"balances": [{"asset": "BTC", "free": "1.0", "locked": "0"},
                                  {"asset": "USDT", "free": "100000", "locked": "0"}],
                    "commissionRates": {"maker": "0.001", "taker": "0.001"},
                    "canTrade": True}
        if path.endswith("/fapi/v2/account"):
            return {"availableBalance": "100000", "canTrade": True, "assets": [{
                "asset": "USDT", "availableBalance": "100000"
            }]}
        if path.endswith("/orderList/otoco"):
            return {"orderListId": self._next_id(),
                    "orderReports": [
                        {"type": "LIMIT", "side": "BUY", "orderId": self._next_id(),
                         "clientOrderId": params.get("workingClientOrderId")},
                        {"type": "LIMIT_MAKER", "side": "SELL", "orderId": self._next_id(),
                         "clientOrderId": params.get("pendingAboveClientOrderId")},
                        {"type": "STOP_LOSS", "side": "SELL", "orderId": self._next_id(),
                         "clientOrderId": params.get("pendingBelowClientOrderId")},
                    ]}
        if path.endswith("/api/v3/orderList/oco") or path.endswith("/api/v3/order/oco"):
            coid = params.get("aboveClientOrderId") or params.get("limitClientOrderId")
            return {"orderListId": self._next_id(),
                    "orders": [{"clientOrderId": coid, "orderId": self._next_id()},
                               {"clientOrderId": params.get("belowClientOrderId")
                                or params.get("stopClientOrderId"),
                                "orderId": self._next_id()}]}
        if path.endswith("/fapi/v1/order") or path.endswith("/api/v3/order"):
            if method == "POST":
                response = {"orderId": self._next_id(),
                            "clientOrderId": params.get("clientOrderId")
                            or params.get("newClientOrderId")}
                if path.endswith("/api/v3/order") and params.get("type") in ("MARKET", "LIMIT"):
                    # Echo the exact coin amount requested (qty is now computed from USDT).
                    self.market_qty = params.get("quantity") or self.market_qty
                    if params.get("type") == "LIMIT" and not self.entry_filled:
                        response.update({"status": "NEW", "executedQty": "0",
                                         "cummulativeQuoteQty": "0"})
                    else:
                        response.update({"status": "FILLED",
                                         "executedQty": self.market_qty,
                                         "cummulativeQuoteQty": "27000.0"})
                return response
            if self.entry_filled:
                return {"status": "FILLED",
                        "executedQty": self.market_qty or "0.1"}
            return {"status": "NEW", "executedQty": "0"}
        if method == "DELETE":
            return {"status": "CANCELED"}
        return {}

    def public_get(self, base, path, params=None):
        params = params or {}
        if path.endswith("/exchangeInfo"):
            return _exchange_info(params.get("symbol", "BTCUSDT"),
                                  0.001, 0.01, 5.0, "BTC")
        if path.endswith("/ticker/price"):
            return {"price": "2700.00"}
        if path.endswith("/time"):
            import time as _t
            return {"serverTime": int(_t.time() * 1000)}
        return {}

    def paths(self, suffix: str, method=None):
        return [(m, p, prm) for m, p, prm in self.calls
                if p.endswith(suffix) and (method is None or m == method)]


@pytest.fixture
def http(monkeypatch):
    rec = HttpRecorder()
    monkeypatch.setattr(binance_executor, "signed_request", rec.signed_request)
    monkeypatch.setattr(binance_executor, "public_get", rec.public_get)
    # The per-(base, symbol, spot) filter cache is GLOBAL state. If another test already cached
    # an entry for the same key, the fake in this file will not run and `/api/v3/account` returns a different
    # base coin → free=0. Clear it so this test does not depend on other files' execution order.
    binance_executor._FILTER_CACHE.clear()
    monkeypatch.setattr(binance_executor, "SPOT_FILL_TIMEOUT_SECONDS", 1)
    return rec


@pytest.fixture
def http_filled(monkeypatch):
    """Cung nhu `nhung entry da khop` — cho cac truong hop can gan OCO."""
    rec = HttpRecorder(entry_filled=True)
    monkeypatch.setattr(binance_executor, "signed_request", rec.signed_request)
    monkeypatch.setattr(binance_executor, "public_get", rec.public_get)
    binance_executor._FILTER_CACHE.clear()
    return rec


@pytest.fixture
def env(monkeypatch, tmp_path):
    db = str(tmp_path / "it.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(key_store, "DB_PATH", db)
    # The encrypted key only exists while the test runs — generated randomly, never a real key.
    from cryptography.fernet import Fernet
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    analyze.init_prediction_db()
    analyze.init_auto_scan_db()
    return db


PLAN_TP2 = {
    "quyet_dinh": "LONG",
    "entry_thap": 2690.0, "entry_cao": 2710.0,
    "sl": 2600.0, "tp1": 2750.0, "tp2": 2800.0,
    # Whole position exits at TP1 (the model's per-plan choice; the user slider is gone).
    "muc_tieu_chot": "TP1",
    "do_tin_cay": 80,
}

PLAN_NO_TP2 = {
    "quyet_dinh": "LONG",
    "entry_thap": 2690.0, "entry_cao": 2710.0,
    "sl": 2600.0, "tp1": 2750.0,
    "do_tin_cay": 80,
}

# Spot chi chap nhan BUY/NO_TRADE (khac futures LONG/SHORT)
SPOT_PLAN = {"quyet_dinh": "BUY", "entry_thap": 2690.0, "entry_cao": 2710.0,
             "sl": 2600.0, "tp1": 2750.0, "do_tin_cay": 80}


# ─── _auto_execute_plan: the real order-placing layer ──────────────────────────────────

def test_it_futures_defers_tp_sl_until_entry_fill(env, http, monkeypatch):
    """Futures: entry at the PLAN price; while the entry is NEW no TP/SL is placed yet.

    The session config is now a USDT amount: 100 USDT x leverage 10 = a 1000 USDT position, divided by the
    entry 2700 → 0.370 ETH.
    """
    _configure_agent(77, "futures", "ETHUSDT", "100", 10)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=dict(PLAN_TP2), plan_id="it-futu-77-1", current_price=2700.0))

    assert info["status"] == "placed", info
    order = info["order"]
    assert order["tp_algo_id"] is None and order["tp2_algo_id"] is None
    assert order["sl_algo_id"] is None and order["sl2_algo_id"] is None
    assert order["protection_pending"] is True
    # Expected qty of the entry; protection uses the actual executedQty once the entry fills.
    assert order["qty"] == 0.369
    # The whole position goes to the leg the plan chose (TP1 here) — no split any more.
    expected_tp1, expected_tp2 = binance_executor.split_tp_qty(0.369, 0.001, tp1_share=1.0)
    assert (expected_tp1, expected_tp2) == (pytest.approx(0.369), 0.0)
    assert order["qty_tp1"] == expected_tp1 and order["qty_tp2"] == expected_tp2
    assert "ĐÃ ĐẶT LỆNH TỰ ĐỘNG" in block, "phải báo cho user biết lệnh đã đặt"

    # A LONG entry takes the upper edge of the Entry zone so it fills first.
    entry = next(prm for m, p, prm in http.paths("/fapi/v1/order", "POST")
                 if prm.get("type") == "LIMIT")
    assert entry["price"] == "2710", "entry LONG phai la entry_cao"
    assert entry["quantity"] == "0.369", "quantity phai tinh tu USDT / entry_price"

    assert http.paths("/fapi/v1/algoOrder", "POST") == []


def test_it_futures_tp2_choice_puts_the_whole_qty_on_tp2(env, http, monkeypatch):
    """`muc_tieu_chot = "TP2"` → 100 % of the position is sized onto the TP2 leg.

    The agent config still carries its old `tp1_share` — the plan's own choice must win.
    """
    _configure_agent(77, "futures", "ETHUSDT", "100", 10)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan={**PLAN_TP2, "muc_tieu_chot": "TP2"},
        plan_id="it-futu-77-tp2", current_price=2700.0))

    assert info["status"] == "placed", info
    order = info["order"]
    assert order["qty"] == 0.369
    assert order["qty_tp1"] == 0.0
    assert order["qty_tp2"] == pytest.approx(0.369)
    # STILL deferred until the entry fills (same protective flow as the TP1 leg).
    assert order["protection_pending"] is True
    assert http.paths("/fapi/v1/algoOrder", "POST") == []


def test_it_futures_without_tp2_uses_full_qty(env, http, monkeypatch):
    """KHONG co tp2 → TP1 phai nhan TOAN BO qty, khong duoc chia 70% roi bo 30% lai troi."""
    _configure_agent(77, "futures", "ETHUSDT", "100", 10)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=dict(PLAN_NO_TP2), plan_id="it-futu-77-2", current_price=2700.0))

    assert info["status"] == "placed", info
    assert http.paths("/fapi/v1/algoOrder", "POST") == []
    assert info["order"]["tp2_algo_id"] is None
    assert info["order"]["protection_pending"] is True


def test_it_missing_qty_config_aborts_instead_of_signal_only(env, http, monkeypatch):
    """no_auto mode has been removed: a missing Qty → cancel the plan, place no order, save nothing."""
    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=dict(PLAN_TP2), plan_id="it-futu-77-noqty", current_price=2700.0))
    assert info["status"] == "aborted"
    assert "Khối lượng" in block
    assert http.paths("/fapi/v1/order", "POST") == []


def test_it_futures_sl_over_4_5_pct_from_entry_aborts_order(env, http, monkeypatch):
    """Futures SL > 4.5 % away from Entry must abort before placement; <= 4.5 % is allowed."""
    _configure_agent(77, "futures", "ETHUSDT", "100", 20)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2000.0)

    # LONG: entry_cao = 2000, sl = 1900 → |2000 - 1900| / 2000 = 5.0 % > 4.5 % → ABORTED
    wide_long = {"quyet_dinh": "LONG", "entry_thap": 1995.0, "entry_cao": 2000.0,
                 "sl": 1900.0, "tp1": 2120.0, "do_tin_cay": 80}
    block_l, info_l = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=wide_long, plan_id="it-futu-77-wide-long", current_price=2000.0))
    assert info_l["status"] == "aborted", info_l
    assert "4.5%" in block_l, block_l
    assert http.paths("/fapi/v1/order", "POST") == []

    # SHORT: entry_thap = 2000, sl = 2092 → |2000 - 2092| / 2000 = 4.6 % > 4.5 % → ABORTED
    wide_short = {"quyet_dinh": "SHORT", "entry_thap": 2000.0, "entry_cao": 2005.0,
                  "sl": 2092.0, "tp1": 1900.0, "do_tin_cay": 80}
    block_s, info_s = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="ETHUSDT", direction="SHORT",
        plan=wide_short, plan_id="it-futu-77-wide-short", current_price=2000.0))
    assert info_s["status"] == "aborted", info_s
    assert "4.5%" in block_s, block_s
    assert http.paths("/fapi/v1/order", "POST") == []

    # Direct executor call is also guarded at the last boundary
    with pytest.raises(binance_executor.ExecutorError) as exc_info:
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2000.0, 2120.0, 1900.0, 0.1, 20, ("k", "s"), "it-futu-direct-wide")
    assert exc_info.value.code == -2021
    assert "4.5%" in exc_info.value.msg

    # Boundary: exact 4.5 % (entry_cao = 2000, sl = 1910 → 90 / 2000 = 4.5 %) → ALLOWED
    exact_long = {"quyet_dinh": "LONG", "entry_thap": 1995.0, "entry_cao": 2000.0,
                  "sl": 1910.0, "tp1": 2120.0, "do_tin_cay": 80}
    block_ok, info_ok = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=exact_long, plan_id="it-futu-77-exact-45", current_price=2000.0))
    assert info_ok["status"] == "placed", block_ok


def test_it_spot_allows_wide_sl_beyond_4_5_pct(env, http, monkeypatch):
    """Spot has no leverage and no liquidation → long-term stops > 4.5 % remain allowed."""
    _configure_agent(77, "spot", "ETHUSDT", "270", 1)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2000.0)
    spot_wide = {"quyet_dinh": "BUY", "entry_thap": 1990.0, "entry_cao": 2000.0,
                 "sl": 1800.0, "tp1": 2400.0, "do_tin_cay": 80}  # 10 % SL
    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="spot", symbol="ETHUSDT", direction="LONG",
        plan=spot_wide, plan_id="it-spot-77-wide", current_price=2000.0))
    assert info["status"] == "placed", block


def test_it_spot_limit_entry_waits_for_fill(env, http, monkeypatch):
    """Spot LONG: the entry is a GTC LIMIT at the upper edge of the Entry zone; not filled means no OCO attached yet."""
    _configure_agent(77, "spot", "ETHUSDT", "270", 1)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="spot", symbol="ETHUSDT", direction="LONG",
        plan=dict(PLAN_NO_TP2), plan_id="it-spot-77-1", current_price=2700.0))

    assert info["status"] == "placed", info
    assert info["order"]["market_entry"] is False
    assert info["order"]["protection_pending"] is True
    assert info["order"].get("protected") is not True
    entries = [p for _, _, p in http.paths("/api/v3/order", "POST")]
    assert len(entries) == 1 and entries[0]["type"] == "LIMIT"
    assert entries[0]["price"] == "2710" and entries[0]["timeInForce"] == "GTC"
    assert float(entries[0]["quantity"]) == pytest.approx(0.099, abs=1e-9), "270 USDT / 2710 floor 0.099 ETH"
    assert http.paths("/api/v3/orderList/oco", "POST") == []


def test_it_spot_with_tp2_still_places_one_oco_at_the_chosen_leg(http_filled, env, monkeypatch):
    """Spot: the whole position exits at the leg the plan chose (TP1 here) — one OCO, no split."""
    _configure_agent(77, "spot", "ETHUSDT", "270", 1)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="spot", symbol="ETHUSDT", direction="LONG",
        plan=dict(PLAN_TP2), plan_id="it-spot-77-2", current_price=2700.0))

    assert info["status"] == "placed", info
    # Phai co entry don truoc
    assert http_filled.paths("/api/v3/order", "POST"), "phai dat entry rieng khi co tp2"
    assert not http_filled.paths("/api/v3/orderList/otoco"), "khong duoc dung OTOCO"

    oco = [prm for _, _, prm in http_filled.paths("/api/v3/orderList/oco", "POST")]
    assert len(oco) == 1, f"mot OCO duy nhat khi chot toan bo tai mot muc, got {len(oco)}"
    assert float(oco[0]["quantity"]) == pytest.approx(0.099)
    assert oco[0]["abovePrice"] == "2750", "TP1 la muc duoc chon (muc_tieu_chot=TP1)"
    assert info["order"]["protected"] is True


# ─── Full pipeline: auto_scan_symbol_for_user → ledger ───────────────────────

def _gate_frames(atr_pct: float = 0.9, close: float = 2700.0) -> dict:
    """4H/1H frames the owner gates can read (A1 needs a real `atr_14` on the 4H frame).

    `atr_pct` is `ATR14(4H)%`: 0.9 % keeps the buffer at its 3 % floor, so `PLAN_TP2`
    (entry 2700, SL 2600) lands at `SL_total ≈ 6.6 %` and passes A3. The candles are flat
    (`open == close`), so C3's impulse counter is 0 and the swing structure has no pivots.
    """
    import pandas as pd

    n = 30
    atr = close * atr_pct / 100.0
    return {
        "4H": pd.DataFrame({
            "open": [close] * n, "high": [close + atr / 2] * n,
            "low": [close - atr / 2] * n, "close": [close] * n,
            "atr_14": [atr] * n, "ema_50": [close * 0.99] * n,
        }),
        "1H": pd.DataFrame({
            "open": [close] * n, "high": [close] * n, "low": [close] * n,
            "close": [close] * n, "ema_20": [close] * n,
        }),
    }


def _run_autoscan(monkeypatch, mode: str, plan: dict, symbol="ETHUSDT", user=77):
    """Run the full Auto Scan (LLM mocked) → return (result, ledger rows in the DB)."""
    fake_dfs = _gate_frames()
    monkeypatch.setattr(analyze, "collect_timeframe_data", lambda *a, **k: _async(fake_dfs))
    monkeypatch.setattr(analyze, "_missing_critical_timeframes", lambda *a, **k: [])
    monkeypatch.setattr(analyze, "prepare_analysis_context",
                        lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis", lambda s, u: json.dumps(plan))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)

    from trading import plan_validator
    monkeypatch.setattr(plan_validator, "validate_plan", lambda plan, facts: [])

    # The session config is a USDT amount: futures 100 USDT x leverage 10 = a 1000 USDT position;
    # spot 270 USDT (no leverage) = a 270 USDT position.
    _configure_agent(
        user, mode, symbol,
        "100" if mode == "futures" else "270",
        10 if mode == "futures" else 1,
    )
    key_store.save_api_keys(user, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    conn = sqlite3.connect(analyze.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.commit()
    conn.close()

    result = asyncio.run(analyze.auto_scan_symbol_for_user(symbol, mode, user, 1,
                                                            scan_slot="slot-1"))
    conn = sqlite3.connect(analyze.DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM auto_scan_signals WHERE user_id=? AND mode=? ORDER BY id DESC LIMIT 1",
        (user, mode)).fetchone()
    conn.close()
    return result, (dict(row) if row else None)


def _canned_ctx():
    return {"timeframe_data": {}, "system_prompt": "SP", "current_price": 2700.0,
            "user_prompt": "UP", "feature_snapshot": "FS", "market_snapshot": "MS",
            "funding_context": None, "facts": {"price": 2700.0, "current_price": 2700.0}}


def test_it_autoscan_futures_full_pipeline_records_pending_protection(env, http, monkeypatch):
    """Full pipeline futures: the ledger records the entry, protection stays pending until the fill."""
    result, row = _run_autoscan(monkeypatch, "futures", PLAN_TP2)
    assert result.get("send") is True, result
    assert row is not None, "phai co dong auto_scan_signals"
    assert row["order_status"] == "placed"
    assert row["entry_order_id"], "phai ghi entry orderId"
    assert row["tp_algo_id"] is None
    assert row["tp2_algo_id"] is None
    assert row["sl_algo_id"] is None
    assert row["sl2_algo_id"] is None
    assert row["intent_status"] == "entry_accepted"
    # The ledger stores the POSITION value (USDT) = configured qty × leverage: 100 × 10 = 1000.
    assert row["qty"] == "1000.0", row["qty"]
    # plan_id mang user_id de khong trung giua 2 user
    assert str(row["user_id"]) in row["plan_id"], row["plan_id"]
    assert row["tp2"] == pytest.approx(2800.0), "phai luu tp2 de safety net dung lai duoc"


def test_it_autoscan_futures_wide_sl_silently_skips_after_llm(env, http, monkeypatch):
    """Model decides first, Python filters afterwards: SL > 4.5 % from Entry silently skips (send=False)."""
    wide_plan = {
        **PLAN_TP2,
        "entry_thap": 2690.0, "entry_cao": 2710.0,
        "sl": 2550.0,  # (2710 - 2550) / 2710 = 5.90 % > 4.5 %
    }
    result, row = _run_autoscan(monkeypatch, "futures", wide_plan)
    assert result.get("send") is False, "quá 4.5% phải bỏ qua im lặng, không gửi tin nhắn rác"
    assert result.get("stage") == "sl_distance"
    assert result.get("status") == "skipped"
    assert "4.5%" in (result.get("reason") or "")
    assert row is None, "bỏ qua không đặt lệnh → không lưu auto_scan_signals"
    assert http.paths("/fapi/v1/order", "POST") == []


def test_it_autoscan_spot_full_pipeline_records_waiting_entry(env, http, monkeypatch):
    """Full pipeline spot: LIMIT waiting to fill → ledger active, no OCO yet."""
    result, row = _run_autoscan(monkeypatch, "spot", SPOT_PLAN)
    assert result.get("send") is True, result
    assert row is not None
    assert row["order_status"] == "placed"
    assert row["entry_order_id"], "phai ghi entry orderId"
    assert row["intent_status"] == "entry_accepted"
    assert row["tp_algo_id"] is None, "chưa khớp thì chưa được gắn OCO"
    assert row["tp2"] is None, "khong co tp2 thi tp2 la NULL"


def test_it_autoscan_spot_full_pipeline_records_oco(env, http_filled, monkeypatch):
    """Full pipeline spot: LIMIT fills immediately → attach the OCO → the ledger records oco_list_id."""
    result, row = _run_autoscan(monkeypatch, "spot", SPOT_PLAN)
    assert result.get("send") is True, result
    assert row is not None
    assert row["order_status"] == "placed"
    assert row["entry_order_id"], "phai ghi entry orderId"
    assert row["tp_algo_id"], "phai ghi oco_list_id vao tp_algo_id"
    assert row["tp2"] is None, "khong co tp2 thi tp2 la NULL"


# ─── Huy lenh treo ────────────────────────────────────────────────────────────

def test_it_cancel_pending_futures_cancels_entry_without_orphan_algos(env, http, monkeypatch):
    """Turning autoscan off while the entry is still NEW → only cancel the entry, since there is no TP/SL yet."""
    _, row = _run_autoscan(monkeypatch, "futures", PLAN_TP2)
    assert row is not None

    cancelled = binance_executor.cancel_pending_plan_orders(
        ("k", "s"), "futures",
        [{"user_id": 77, "mode": "futures", "symbol": "ETHUSDT",
          "entry_order_id": row["entry_order_id"],
          "tp_algo_id": row["tp_algo_id"], "tp2_algo_id": row["tp2_algo_id"],
          "sl_algo_id": row["sl_algo_id"]}])

    kinds = {c["kind"] for c in cancelled}
    assert "entry" in kinds, f"phai huy entry, got {cancelled}"
    algo_ids = [c["algo_id"] for c in cancelled if c["kind"] == "algo"]
    assert algo_ids == []


def test_it_cancel_pending_spot_keeps_filled_market_position(env, http_filled, monkeypatch):
    """Once a market entry has filled, turning it off must not cancel the position/protection."""
    _, row = _run_autoscan(monkeypatch, "spot", SPOT_PLAN)
    assert row is not None

    # The entry is already FILLED → keep the position and the OCO as they are.
    cancelled = binance_executor.cancel_pending_plan_orders(
        ("k", "s"), "spot",
        [{"user_id": 77, "mode": "spot", "symbol": "ETHUSDT",
          "entry_order_id": row["entry_order_id"],
          "tp_algo_id": row["tp_algo_id"], "tp2_algo_id": row["tp2_algo_id"],
          "sl_algo_id": row["sl_algo_id"]}])
    assert not any(c["kind"] == "entry" for c in cancelled), cancelled
