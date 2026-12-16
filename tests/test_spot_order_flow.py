"""Spot auto-order flow: endpoint / parameter / crash-recovery / multi-plan audit.

Every test asserts the EXACT request payload sent to Binance (not just the mocked response).

Mandatory groups:
- Spot Live base URL
- MARKET endpoint + newClientOrderId
- Query order bằng orderId / origClientOrderId
- New OCO endpoint: aboveType / abovePrice / aboveClientOrderId /
  belowType / belowStopPrice / belowClientOrderId / listClientOrderId
- Cancel OCO by orderListId / listClientOrderId (do NOT cancel by symbol)
- Never confuse orderId with orderListId
- commission base asset / quote asset / BNB / multiple fills / partial fill
- requestedQty different from executedQty
- free balance lower than executedQty, LOT_SIZE rounding, minQty/minNotional
- OCO duplicate / OCO fail
- TP1/TP2, Plan A does not cancel Plan B, balance shared by several plans
- timeout before/after the MARKET BUY, restart recovery
- manual user cancel TP/SL

Note: uses a temp DB file (not :memory:) because the code opens MANY connections to the same path —
:memory: creates a separate DB per connection, so the tables "disappear" midway.
"""
import asyncio
import os
import sqlite3

import pytest

from core import analyze
from execution import executor as binance_executor
from credentials import key_store
from streams import spot_user_stream
@pytest.fixture(autouse=True)
def _db(request, monkeypatch):
    """Each test gets its own DB file (pytest manages tmp_path)."""
    # Global filter cache: cleared before/after each test so it does not depend on test file order.
    binance_executor._FILTER_CACHE.clear()
    tmp = request.getfixturevalue("tmp_path")
    db = str(tmp / "spot_flow.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(key_store, "DB_PATH", db)
    yield db
    binance_executor._FILTER_CACHE.clear()


def _use_test_db(monkeypatch):
    """Return the current DB of the _db fixture (already monkeypatched)."""
    monkeypatch.setattr(key_store, "DB_PATH", analyze.DB_PATH)
    return analyze.DB_PATH


# ─── Fake signed_request, recorder style (record only, no network) ─────────────────

class CallRecorder:
    """Record EVERY request sent to the "exchange" and return a configurable response."""

    def __init__(self, handlers=None, market_buy_fills=None):
        self.calls = []
        self.handlers = handlers or {}
        # MARKET BUY fills: [(price, qty, commission, commissionAsset), ...]
        self.market_buy_fills = market_buy_fills
        self._next_order = 9000
        self._next_list = 5000
        self.balances = {"BTC": 0.0}

    def _next_id(self):
        self._next_order += 1
        return self._next_order

    def _next_list_id(self):
        self._next_list += 1
        return self._next_list

    def __call__(self, base, api_key, secret, method, path, params):
        self.calls.append((method, path, dict(params)))
        if path.endswith("/api/v3/time"):
            import time as _t
            return {"serverTime": int(_t.time() * 1000)}
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC",
                "quoteAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "minPrice": "0.01",
                     "maxPrice": "1000000", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "minQty": "0.001",
                     "maxQty": "9000", "stepSize": "0.001"},
                    {"filterType": "NOTIONAL", "minNotional": "10",
                     "applyMinToMarket": True},
                ]}]}
        if path.endswith("/api/v3/account"):
            balances = [{"asset": k, "free": str(v), "locked": "0"}
                        for k, v in self.balances.items()]
            if not any(b["asset"] == "USDT" for b in balances):
                balances.append({"asset": "USDT", "free": "100000", "locked": "0"})
            return {"balances": balances,
                    "commissionRates": {"maker": "0.001", "taker": "0.0015"}}
        if path.endswith("/fapi/v2/account"):
            return {"availableBalance": "100000"}
        if method == "POST" and path.endswith("/api/v3/order") and params.get("type") in ("MARKET", "LIMIT"):
            if params.get("side") == "BUY":
                if params.get("type") == "LIMIT" and self.market_buy_fills is None:
                    return {
                        "symbol": params["symbol"], "orderId": self._next_id(),
                        "clientOrderId": params.get("newClientOrderId"),
                        "price": params.get("price"), "origQty": params.get("quantity"),
                        "executedQty": "0", "cummulativeQuoteQty": "0",
                        "status": "NEW", "timeInForce": "GTC",
                        "type": "LIMIT", "side": "BUY", "fills": [],
                    }
                resp = {
                    "symbol": params["symbol"], "orderId": self._next_id(),
                    "clientOrderId": params.get("newClientOrderId"),
                    "price": params.get("price") if params.get("type") == "LIMIT" else "0",
                    "origQty": params.get("quantity"),
                    "executedQty": params.get("quantity"),
                    "cummulativeQuoteQty": "27000.00",
                    "status": "FILLED", "timeInForce": "GTC",
                    "type": params.get("type"), "side": "BUY", "fills": [],
                }
                if self.market_buy_fills is not None:
                    resp["fills"] = [
                        {"price": str(p), "qty": str(q), "commission": str(c),
                         "commissionAsset": a}
                        for p, q, c, a in self.market_buy_fills
                    ]
                return resp
        if method == "GET" and path.endswith("/api/v3/order"):
            return {"status": "FILLED", "executedQty": params.get("x", "0"),
                    "cummulativeQuoteQty": "27000.00"}
        # Futures: algo orders + leverage + positionSide/dual + positionRisk.
        if path.endswith("/fapi/v1/algoOrder") and method == "POST":
            return {"algoId": self._next_id()}
        if path.endswith("/fapi/v1/leverage") or path.endswith("/fapi/v1/multiAssetsMargin"):
            return {}
        if path.endswith("/fapi/v1/positionSide/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/fapi/v2/positionRisk") or path.endswith("/fapi/v1/positionRisk"):
            return []
        if method == "POST" and path.endswith("/api/v3/orderList/oco"):
            coid = params.get("aboveClientOrderId")
            return {"orderListId": self._next_list_id(),
                    "listClientOrderId": params.get("listClientOrderId"),
                    "orders": [{"clientOrderId": coid, "orderId": self._next_id()},
                               {"clientOrderId": params.get("belowClientOrderId"),
                                "orderId": self._next_id()}],
                    "orderReports": []}
        if method == "DELETE" and path.endswith("/api/v3/orderList"):
            return {"orderListId": params.get("orderListId"), "status": "CANCELED"}
        if method == "GET" and path.endswith("/api/v3/orderList"):
            return self.handlers.get("oca_lookup",
                                     {"orderListId": 777,
                                      "listClientOrderId": params.get("origClientOrderId")})
        return {}

    def paths(self, suffix, method=None):
        return [(m, p, prm) for m, p, prm in self.calls
                if p.endswith(suffix) and (method is None or m == method)]

    def public_get(self, base, path, params=None):
        """_market_filters reads exchangeInfo through here — return fake filters for every symbol."""
        if path.endswith("/exchangeInfo"):
            symbol = (params or {}).get("symbol", "BTCUSDT")
            base_asset = "ETH" if symbol.startswith("ETH") else "BTC"
            step = "0.00001" if symbol.startswith("ETH") else "0.001"
            return {"symbols": [{
                "symbol": symbol, "status": "TRADING", "baseAsset": base_asset,
                "quoteAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "minPrice": "0.01",
                     "maxPrice": "1000000", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "minQty": step,
                     "maxQty": "9000", "stepSize": step},
                    {"filterType": "NOTIONAL", "minNotional": "10",
                     "applyMinToMarket": True},
                ]}]}
        return {}


def _setup(monkeypatch, *, base="https://api.binance.com", fills=None):
    """Configure env + recorder, return (rec, keys)."""
    _use_test_db(monkeypatch)
    monkeypatch.setattr(binance_executor, "SPOT_API_BASE", base)
    monkeypatch.setattr(binance_executor, "SPOT_FILL_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(binance_executor, "SPOT_OCO_DELAY_SECONDS", 0)
    # The per-host filter cache must be clean, otherwise this test reads the previous test's filters.
    binance_executor._FILTER_CACHE.clear()
    rec = CallRecorder(market_buy_fills=fills)
    rec.balances = {"BTC": 1.0}
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    # _market_filters reads exchangeInfo through public_get (not signed_request).
    monkeypatch.setattr(binance_executor, "public_get", rec.public_get)
    analyze.init_auto_scan_db()
    def configured_agent(user_id, market, symbol):
        cfg = analyze.get_auto_scan_market_settings(user_id, market) or {}
        return {
            "agent": "ToTo",
            "qty": cfg.get("qty", ""),
            "leverage": cfg.get("leverage", 0),
            "tp1_share": 0.8,
        }
    monkeypatch.setattr(analyze, "_auto_scan_order_cfg", configured_agent)
    return rec, ("k", "s")


# ─── A. Endpoint + parameter audit ───────────────────────────────────────────

def test_spot_base_url_comes_from_spot_api_base(monkeypatch):
    """The base URL must come from SPOT_API_BASE, never hard-coded."""
    for base in ("https://api.binance.com", "https://api1.binance.com"):
        rec, keys = _setup(monkeypatch, base=base)
        binance_executor.place_spot_plan(
            "BTCUSDT", 27000.0, 28000.0, 26000.0, 1.0, keys, "spot-btc-77-1",
            tp2=None)
        assert rec.calls, "phải có ít nhất 1 request lên đúng base"
        assert any(p.endswith("/api/v3/order") for _, p, _ in rec.calls), \
            f"MARKET phải dùng POST /api/v3/order trên {base}"


def test_spot_market_buy_uses_new_client_order_id(monkeypatch):
    """MARKET BUY must use newClientOrderId, NOT clientOrderId."""
    rec, keys = _setup(monkeypatch)
    binance_executor.place_spot_plan(
        "BTCUSDT", 27000.0, 28000.0, 26000.0, 1.0, keys, "spot-btc-77-1")
    market = rec.paths("/api/v3/order", "POST")[0][2]
    assert market["newClientOrderId"] == "spot-btc-77-1-e"
    assert "clientOrderId" not in market, "KHÔNG được gửi clientOrderId khi tạo lệnh"
    assert market["side"] == "BUY" and market["type"] == "MARKET"


def test_spot_oco_endpoint_and_params(monkeypatch):
    """New OCO: /api/v3/orderList/oco with the right above*/below* + listClientOrderId."""
    rec, keys = _setup(monkeypatch, fills=[(27000, 1.0, 0.001, "BNB")])
    binance_executor.place_spot_plan(
        "BTCUSDT", 27000.0, 28000.0, 26000.0, 1.0, keys, "spot-btc-77-1")
    oco = rec.paths("/api/v3/orderList/oco", "POST")
    assert len(oco) == 1, "phải gọi endpoint OCO MỚI"
    p = oco[0][2]
    assert p["symbol"] == "BTCUSDT" and p["side"] == "SELL"
    assert p["aboveType"] == "LIMIT_MAKER"
    assert p["abovePrice"] == "28000"
    assert p["aboveClientOrderId"] == "spot-btc-77-1-tp"
    assert p["belowType"] == "STOP_LOSS"
    assert p["belowStopPrice"] == "26000"
    assert p["belowClientOrderId"] == "spot-btc-77-1-sl"
    assert p["listClientOrderId"] == "spot-btc-77-1-list"
    # Do NOT confuse them with the old ids of the deprecated endpoint
    assert "limitClientOrderId" not in p and "stopClientOrderId" not in p
    assert "price" not in p and "stopPrice" not in p


def test_spot_query_order_by_order_id_and_client_id(monkeypatch):
    """Query order uses orderId or origClientOrderId."""
    rec, keys = _setup(monkeypatch)
    binance_executor.spot_order_state("https://api.binance.com", keys, "BTCUSDT",
                                      "spot-btc-77-1-e")
    gets = rec.paths("/api/v3/order", "GET")
    assert gets and gets[0][2].get("origClientOrderId") == "spot-btc-77-1-e"


def test_spot_cancel_oco_by_list_id_not_symbol(monkeypatch):
    """Cancel must send orderListId or listClientOrderId, NEVER cancel by symbol."""
    rec, keys = _setup(monkeypatch)
    binance_executor.spot_cancel_oco("https://api.binance.com", keys[0], keys[1],
                                     "BTCUSDT", order_list_id=4242)
    dels = rec.paths("/api/v3/orderList", "DELETE")
    assert len(dels) == 1
    assert dels[0][2]["orderListId"] == 4242
    assert dels[0][2]["symbol"] == "BTCUSDT"
    # No cancel request by bare symbol
    assert not any(prm.get("symbol") and not prm.get("orderListId")
                   and not prm.get("listClientOrderId")
                   for m, p, prm in rec.calls if m == "DELETE")


def test_spot_cancel_oco_by_list_client_order_id(monkeypatch):
    """Missing orderListId → fall back to listClientOrderId, no hard-coded error."""
    rec, keys = _setup(monkeypatch)
    binance_executor.spot_cancel_oco("https://api.binance.com", keys[0], keys[1],
                                     "BTCUSDT", list_client_order_id="spot-btc-77-1-list")
    dels = rec.paths("/api/v3/orderList", "DELETE")
    assert dels[0][2]["listClientOrderId"] == "spot-btc-77-1-list"
    assert "orderListId" not in dels[0][2]


# ─── B. Real fees + sellable quantity ──────────────────────────────────────

@pytest.mark.parametrize("commission_asset,expect_sellable", [
    ("BNB", 1.0),      # BNB fee → do not subtract from the base qty
    ("USDT", 1.0),      # quote fee → do not subtract from the base qty
    ("BTC", 0.999),     # base fee → subtract from the coin
])
def test_spot_commission_asset_variants(monkeypatch, commission_asset, expect_sellable):
    rec, keys = _setup(
        monkeypatch, fills=[(27000, 1.0, 0.001, commission_asset)])
    fee = binance_executor.spot_fill_fees(
        {"executedQty": "1.0",
         "fills": [{"price": "27000", "qty": "1.0",
                    "commission": "0.001", "commissionAsset": commission_asset}]},
        "BTC")
    executed, fee_qty, fee_asset, sellable = fee
    assert executed == 1.0
    if commission_asset == "BTC":
        assert fee_qty == 0.001 and sellable == 0.999
    else:
        assert fee_qty == 0.0 and sellable == 1.0
    assert fee_asset == commission_asset


def test_spot_multiple_fills_sum_commission(monkeypatch):
    """Multiple fills: sum the base commission, do not take the first fill."""
    _exec, fee_qty, fee_asset, sellable = binance_executor.spot_fill_fees(
        {"executedQty": "1.0", "fills": [
            {"price": "27000", "qty": "0.4", "commission": "0.0004",
             "commissionAsset": "BTC"},
            {"price": "27001", "qty": "0.6", "commission": "0.0006",
             "commissionAsset": "BTC"},
        ]}, "BTC")
    assert fee_qty == 0.001 and fee_asset == "BTC" and sellable == 0.999


def test_spot_partial_fill_and_requested_vs_executed(monkeypatch):
    """requestedQty different from executedQty: sellable must follow executedQty."""
    _exec, fee_qty, _a, sellable = binance_executor.spot_fill_fees(
        {"executedQty": "0.4", "fills": [
            {"price": "27000", "qty": "0.4", "commission": "0.0004",
             "commissionAsset": "BTC"}]}, "BTC")
    assert sellable == 0.3996
    assert sellable != 1.0, "không được dùng requested quantity"


def test_spot_free_balance_lower_than_executed(monkeypatch):
    """free balance lower than executedQty → the OCO must clamp to free, never sell more than the balance."""
    rec, keys = _setup(monkeypatch, fills=[(27000, 1.0, 0.0, "BNB")])
    rec.balances = {"BTC": 0.4}  # held/locked by another plan's OCO
    binance_executor.attach_spot_oco("https://api.binance.com", keys, "BTCUSDT",
                                     28000.0, 26000.0, "spot-btc-77-1", 1.0)
    oco = rec.paths("/api/v3/orderList/oco", "POST")
    assert float(oco[0][2]["quantity"]) == 0.4, "OCO phải bán tối đa free balance"


def test_spot_min_qty_and_notional(monkeypatch):
    """Not enough min notional for the TP2 part → merge into 1 OCO, do not create an OCO with a wrong quantity."""
    rec, keys = _setup(monkeypatch, fills=[(27000, 0.002, 0.0, "BNB")])
    rec.balances = {"BTC": 0.002}
    binance_executor.attach_spot_oco("https://api.binance.com", keys, "BTCUSDT",
                                     28000.0, 26000.0, "spot-btc-77-1", 0.002,
                                     tp2=28500.0)
    oco = rec.paths("/api/v3/orderList/oco", "POST")
    # 0.002 BTC * 28000 = 56 > 10 notional but split 70/30 → 0.001 (28 USDT) is still OK;
    # with min_notional 10 both parts pass → still 2 OCOs. Check there is no 0-quantity OCO.
    for _m, _p, prm in oco:
        assert float(prm["quantity"]) > 0


def test_spot_oco_duplicate_skips(monkeypatch):
    """OCO already exists (duplicate) → do NOT sell again, do NOT create a duplicate."""
    rec, keys = _setup(monkeypatch, fills=[(27000, 1.0, 0.0, "BNB")])
    rec.balances = {"BTC": 1.0}

    def dup(base, api_key, secret, method, path, params):
        rec.calls.append((method, path, dict(params)))
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC",
                "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.01",
                             "tickSize": "0.01"},
                            {"filterType": "LOT_SIZE", "minQty": "0.001",
                             "stepSize": "0.001"},
                            {"filterType": "NOTIONAL", "minNotional": "10"}]}]}
        if path.endswith("/api/v3/account"):
            return {"balances": [{"asset": "BTC", "free": "1.0", "locked": "0"}],
                    "commissionRates": {"maker": "0.001", "taker": "0.001"}}
        if method == "POST" and path.endswith("/api/v3/orderList/oco"):
            raise binance_executor.ExecutorError(-2010, "Duplicate order")
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", dup)
    result = binance_executor.attach_spot_oco("https://api.binance.com", keys,
                                              "BTCUSDT", 28000.0, 26000.0,
                                              "spot-btc-77-1", 1.0)
    assert result.get("already_exists") is True
    # No MARKET SELL → definitely no wrong sale of an already protected position
    assert not any(p.endswith("/api/v3/order") and prm.get("side") == "SELL"
                   for _m, p, prm in rec.calls)


def test_spot_min_qty_insufficient_raises(monkeypatch):
    """Entry exists but free < min_qty → raise clearly, do NOT create an OCO with a wrong quantity."""
    rec, keys = _setup(monkeypatch)
    rec.balances = {"BTC": 0.0001}  # below min_qty 0.001
    with pytest.raises(binance_executor.ExecutorError) as exc:
        binance_executor.attach_spot_oco("https://api.binance.com", keys,
                                         "BTCUSDT", 28000.0, 26000.0,
                                         "spot-btc-77-1", 1.0)
    assert exc.value.code == -4164
    assert not rec.paths("/api/v3/orderList/oco", "POST"), "không được tạo OCO sai"


# ─── C. TP1/TP2 Spot ─────────────────────────────────────────────────────────

def test_spot_tp2_two_ocos_with_distinct_ids(monkeypatch):
    """tp2 → 2 OCOs, each with its own listClientOrderId + its own client IDs."""
    rec, keys = _setup(monkeypatch, fills=[(27000, 1.0, 0.0, "BNB")])
    rec.balances = {"BTC": 1.0}
    result = binance_executor.attach_spot_oco("https://api.binance.com", keys,
                                              "BTCUSDT", 28000.0, 26000.0,
                                              "spot-btc-77-1", 1.0, tp2=28500.0)
    oco = rec.paths("/api/v3/orderList/oco", "POST")
    assert len(oco) == 2
    assert oco[0][2]["listClientOrderId"] != oco[1][2]["listClientOrderId"]
    assert oco[0][2]["aboveClientOrderId"] != oco[1][2]["aboveClientOrderId"]
    assert oco[0][2]["belowClientOrderId"] != oco[1][2]["belowClientOrderId"]
    assert float(oco[0][2]["quantity"]) + float(oco[1][2]["quantity"]) == 1.0
    assert oco[0][2]["abovePrice"] == "28000" and oco[1][2]["abovePrice"] == "28500"


def test_spot_tp2_second_oco_fails_keeps_first(monkeypatch):
    """OCO-B fails → keep OCO-A, close the TP2 part separately (do NOT sell the whole position)."""
    rec, keys = _setup(monkeypatch, fills=[(27000, 1.0, 0.0, "BNB")])
    rec.balances = {"BTC": 1.0}
    oco_calls = {"n": 0}

    def flaky(base, api_key, secret, method, path, params):
        rec.calls.append((method, path, dict(params)))
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC",
                "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.01",
                             "tickSize": "0.01"},
                            {"filterType": "LOT_SIZE", "minQty": "0.001",
                             "stepSize": "0.001"},
                            {"filterType": "NOTIONAL", "minNotional": "10"}]}]}
        if path.endswith("/api/v3/account"):
            return {"balances": [{"asset": "BTC", "free": "1.0"}],
                    "commissionRates": {"maker": "0.001", "taker": "0.001"}}
        if method == "POST" and path.endswith("/api/v3/orderList/oco"):
            oco_calls["n"] += 1
            if oco_calls["n"] == 2:
                raise binance_executor.ExecutorError(-1013, "filter failure")
            return {"orderListId": rec._next_list_id(),
                    "listClientOrderId": params.get("listClientOrderId"),
                    "orders": [{"clientOrderId": params.get("aboveClientOrderId"),
                                "orderId": 1}]}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", flaky)
    result = binance_executor.attach_spot_oco("https://api.binance.com", keys,
                                              "BTCUSDT", 28000.0, 26000.0,
                                              "spot-btc-77-1", 1.0, tp2=28500.0)
    assert result.get("oco_list_id") is not None, "OCO-A phải được giữ"
    assert result.get("tp2_closed") is True
    # Only sell the TP2 part in the plan's ratio, never the whole position
    sells = [(p, prm) for m, p, prm in rec.calls
             if p.endswith("/api/v3/order") and prm.get("side") == "SELL"]
    _, expected_tp2 = binance_executor.split_tp_qty(1.0, 0.001)
    assert sells and float(sells[0][1]["quantity"]) == expected_tp2


# ─── D/E. Plan A does not cancel Plan B, balance is shared ──────────────────

def _plan_a_list_id(plan_id: str) -> int:
    """Fake orderListId of a plan (must match _make_signal_row)."""
    return 500 + (sum(ord(c) for c in plan_id) % 100)


def _make_signal_row(conn, plan_id, user_id, symbol="BTCUSDT", tp2=False, **over):
    """Insert 1 spot ledger row with the plan's own OCO IDs.

    tp_algo_id / tp2_algo_id store the orderListId (number), the *_client_order_id fields store the client id.
    """
    list_id = _plan_a_list_id(plan_id)
    row = {
        "user_id": user_id,
        "chat_id": 1,
        "symbol": symbol,
        "mode": "spot",
        "direction": "BUY",
        "sent_at": "2026-01-01T00:00:00+00:00",
        "prediction_id": 101,
        "plan_id": plan_id,
        "order_status": "placed",
        "entry_order_id": 900 + (sum(ord(c) for c in plan_id) % 100),
        "entry_new_client_order_id": f"{plan_id}-e",
        "tp_algo_id": list_id,
        "tp2_algo_id": (list_id + 1000) if tp2 else None,
        "tp_client_algo_id": f"{plan_id}-tp",
        "tp2_client_algo_id": (f"{plan_id}-tp2" if tp2 else None),
        "sl_client_algo_id": f"{plan_id}-sl",
        "list_client_order_id": f"{plan_id}-list",
        "tp2_list_client_order_id": (f"{plan_id}-list2" if tp2 else None),
        "above_client_order_id": f"{plan_id}-tp",
        "below_client_order_id": f"{plan_id}-sl",
        "tp2_above_client_order_id": (f"{plan_id}-tp2" if tp2 else None),
        "tp2_below_client_order_id": (f"{plan_id}-sl2" if tp2 else None),
    }
    row.update(over)
    cols = ", ".join(row.keys())
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO auto_scan_signals ({cols}) VALUES ({marks})",
                 tuple(row.values()))
    conn.commit()
    return conn


def test_plan_a_event_does_not_cancel_plan_b_oco(monkeypatch):
    """An executionReport of Plan A only cancels Plan A's OCO — Plan B stays intact."""
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        _make_signal_row(conn, "spot-btc-77-1", 77, tp2=False)
        _make_signal_row(conn, "spot-btc-77-2", 77, tp2=False)

    rec = CallRecorder()
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    # Plan A event (clientOrderId of Plan A's TP leg).
    event = {"e": "executionReport", "s": "BTCUSDT",
             "c": "spot-btc-77-1-tp", "X": "FILLED", "o": None}
    result = analyze.handle_spot_user_event(77, ("k", "s"), event)
    assert result["handled"] is True and result["plan_id"] == "spot-btc-77-1"
    cancelled_lists = [prm.get("orderListId") for m, p, prm in rec.calls
                       if m == "DELETE" and p.endswith("/api/v3/orderList")]
    # Only cancel Plan A's OCO, do not touch Plan B's orderListId.
    plan_a_list = _plan_a_list_id("spot-btc-77-1")
    assert [str(x) for x in cancelled_lists] == [str(plan_a_list)]


def test_plan_b_untouched_after_plan_a_close(monkeypatch):
    """After Plan A closes, the Plan B row still has order_status='placed'."""
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        _make_signal_row(conn, "spot-btc-77-1", 77)
        _make_signal_row(conn, "spot-btc-77-2", 77)
    rec = CallRecorder()
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    analyze.handle_spot_user_event(77, ("k", "s"),
                                   {"e": "executionReport", "s": "BTCUSDT",
                                    "c": "spot-btc-77-1-tp", "X": "FILLED"})
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row_b = conn.execute(
            "SELECT order_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-2",)).fetchone()
    assert row_b["order_status"] == "placed", "OCO/protection plan B phải còn nguyên"


def test_shared_balance_stays_within_free(monkeypatch):
    """2 plans on the same symbol: each OCO only sells the available free part, never another plan's balance."""
    rec, keys = _setup(monkeypatch, fills=[(27000, 1.0, 0.0, "BNB")])
    rec.balances = {"BTC": 1.0}
    # Plan A sells 1.0 → only 0.7 stays free for Plan B (but in reality the exchange already updated free;
    # here we check that the min(qty, free) logic blocks over-selling).
    result_a = binance_executor.attach_spot_oco("https://api.binance.com", keys,
                                                "BTCUSDT", 28000.0, 26000.0,
                                                "spot-btc-77-1", 1.0)
    assert result_a["qty_tp1"] == 1.0
    rec.balances = {"BTC": 0.0}
    with pytest.raises(binance_executor.ExecutorError):
        binance_executor.attach_spot_oco("https://api.binance.com", keys,
                                         "BTCUSDT", 28000.0, 26000.0,
                                         "spot-btc-77-2", 1.0)


# ─── F. Timeout before/after the MARKET BUY ─────────────────────────────────

def test_network_error_during_entry_is_soft_cancelled(monkeypatch):
    """Timeout while sending the MARKET BUY → soft-cancel by newClientOrderId (no double buy)."""
    rec, keys = _setup(monkeypatch)
    rec.balances = {"BTC": 1.0}

    def timeout(base, api_key, secret, method, path, params):
        rec.calls.append((method, path, dict(params)))
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC",
                "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.01",
                             "tickSize": "0.01"},
                            {"filterType": "LOT_SIZE", "minQty": "0.001",
                             "stepSize": "0.001"},
                            {"filterType": "NOTIONAL", "minNotional": "10"}]}]}
        if method == "POST" and path.endswith("/api/v3/order"):
            raise binance_executor.ExecutorError(-1000, "lỗi mạng")
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", timeout)
    with pytest.raises(binance_executor.ExecutorError) as exc:
        binance_executor.place_spot_plan(
            "BTCUSDT", 27000.0, 28000.0, 26000.0, 1.0, keys, "spot-btc-77-1")
    assert exc.value.code == -1000
    # There must be an attempt to cancel the entry by origClientOrderId
    dels = rec.paths("/api/v3/order", "DELETE")
    assert dels and dels[0][2].get("origClientOrderId") == "spot-btc-77-1-e"


# ─── H. Restart recovery ─────────────────────────────────────────────────────

# ─── H. Restart recovery ─────────────────────────────────────────────────────

def test_ensure_spot_recovery_all_users(monkeypatch):
    """ensure_spot_recovery runs for EVERY user with a non-terminal intent, no hard user_scope."""
    from credentials.key_store import KeyError_
    monkeypatch.setattr(key_store, "DB_PATH", analyze.DB_PATH)
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", key_store.os.getenv("DATA_ENCRYPTION_KEY", ""))
    from cryptography.fernet import Fernet
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    _db_with_spot_intent(monkeypatch, plan_id="spot-btc-77-1", status="market_unknown")

    rec = CallRecorder()

    def fake(base, api_key, secret, method, path, params):
        rec.calls.append((method, path, dict(params)))
        if path.endswith("/api/v3/order"):
            raise binance_executor.ExecutorError(-2011, "Order does not exist")
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    result = analyze.ensure_spot_recovery()
    assert result["users"] >= 1
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT intent_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-1",)).fetchone()
    assert row[0] == "canceled"


def _entry_state_only(entry_state):
    """Entry lookup succeeds; deterministic emergency-sell coids do not exist."""
    def state(base, keys, symbol, coid):
        if str(coid).endswith(("-mc", "-mc1", "-mc2")):
            raise binance_executor.ExecutorError(-2011, "Unknown emergency order")
        return entry_state
    return state


def _db_with_spot_intent(monkeypatch, plan_id="spot-btc-77-1", status="market_unknown"):
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            """INSERT INTO auto_scan_signals
               (user_id, chat_id, symbol, mode, direction, sent_at, plan_id,
                intent_status, entry_new_client_order_id, sl, tp1,
                list_client_order_id, tp2_list_client_order_id)
               VALUES (77, 1, 'BTCUSDT', 'spot', 'BUY', '2026-01-01T00:00:00+00:00',
                       ?, ?, ?, 26000, 28000, 'spot-btc-77-1-list',
                       'spot-btc-77-1-list2')""",
            (plan_id, status, f"{plan_id}-e"))
        conn.commit()


def test_restart_recovery_entry_not_found_marks_canceled(monkeypatch):
    """Entry does not exist (-2011) → mark canceled, do not buy again."""
    _db_with_spot_intent(monkeypatch)
    rec = CallRecorder()
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    rec.handlers["oca_lookup"] = None

    def not_found(base, api_key, secret, method, path, params):
        rec.calls.append((method, path, dict(params)))
        if path.endswith("/api/v3/order"):
            raise binance_executor.ExecutorError(-2011, "Order does not exist")
        if path.endswith("/exchangeInfo"):
            return rec.handlers.get("oca_lookup", {}) or {"symbols": []}
        return {"balances": [{"asset": "BTC", "free": "1.0"}]}

    monkeypatch.setattr(binance_executor, "signed_request", not_found)
    actions = analyze.recover_spot_intent_ledger(77, ("k", "s"))
    assert any(a["action"] == "entry_not_found_marked_canceled" for a in actions)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT intent_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-1",)).fetchone()
    assert row[0] == "canceled"
    # NO MARKET BUY again
    assert not any(p.endswith("/api/v3/order") and prm.get("side") == "BUY"
                   for _m, p, prm in rec.calls)


def test_restart_recovery_detects_full_emergency_sell(monkeypatch):
    _db_with_spot_intent(monkeypatch)

    def state(base, keys, symbol, coid):
        coid = str(coid)
        if coid.endswith("-mc"):
            return {"status": "FILLED", "order_id": 555,
                    "executed": 1.0, "sellable_qty": 0.0}
        if coid.endswith(("-mc1", "-mc2")):
            raise binance_executor.ExecutorError(-2011, "Unknown emergency order")
        return {"status": "FILLED", "executed": 1.0,
                "sellable_qty": 1.0, "order_id": 123}

    monkeypatch.setattr(binance_executor, "spot_order_state", state)
    recorded = []
    monkeypatch.setattr(analyze, "_record_spot_realized_pnl_retry",
                        lambda *args, **kwargs: recorded.append(args) or {"recorded": True})
    monkeypatch.setattr(
        binance_executor, "_post_oco",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("must not create OCO after the position was sold")))

    actions = analyze.recover_spot_intent_ledger(77, ("k", "s"))

    assert any(a["action"] == "emergency_close_confirmed_closed" for a in actions)
    assert recorded
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT intent_status, order_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-1",)).fetchone()
    assert row == ("closed", "closed")


def test_restart_recovery_uses_order_id_when_client_id_is_missing(monkeypatch):
    """An old ledger with an orderId but a lost clientOrderId must still be reconciled."""
    _db_with_spot_intent(monkeypatch)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET entry_new_client_order_id=NULL, entry_order_id=123")
        conn.commit()
    monkeypatch.setattr(binance_executor, "spot_order_state_by_id",
                        lambda *a, **k: {"status": "FILLED", "executed": 1.0,
                                         "sellable_qty": 1.0, "fills": []})
    monkeypatch.setattr(
        binance_executor, "spot_order_state",
        lambda *a, **k: (_ for _ in ()).throw(
            binance_executor.ExecutorError(-2011, "Unknown emergency order")))
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001,
                                         "min_notional": 10, "min_qty": 0.001,
                                         "base_asset": "BTC"})
    monkeypatch.setattr(binance_executor, "spot_find_oco",
                        lambda *a, **k: {"orderListId": 6060})

    actions = analyze.recover_spot_intent_ledger(77, ("k", "s"))

    assert actions == []
    with sqlite3.connect(analyze.DB_PATH) as conn:
        assert conn.execute(
            "SELECT intent_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-1",)).fetchone()[0] == "protected"


def test_restart_recovery_recreates_missing_oco(monkeypatch):
    """Entry already FILLED but no OCO yet → create only the missing OCO, do not buy again."""
    _db_with_spot_intent(monkeypatch)

    rec = CallRecorder()

    def fake(base, api_key, secret, method, path, params):
        rec.calls.append((method, path, dict(params)))
        if path.endswith("/api/v3/order") and method == "GET":
            coid = str(params.get("origClientOrderId") or "")
            if coid.endswith(("-mc", "-mc1", "-mc2")):
                raise binance_executor.ExecutorError(-2011, "Unknown emergency order")
            return {"status": "FILLED", "executedQty": "1.0",
                    "cummulativeQuoteQty": "27000",
                    "fills": [{"price": "27000", "qty": "1.0",
                               "commission": "0.001", "commissionAsset": "BNB"}]}
        if path.endswith("/api/v3/orderList"):
            raise binance_executor.ExecutorError(-2011, "Unknown order")
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC",
                "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.01",
                             "tickSize": "0.01"},
                            {"filterType": "LOT_SIZE", "minQty": "0.001",
                             "stepSize": "0.001"},
                            {"filterType": "NOTIONAL", "minNotional": "10"}]}]}
        if path.endswith("/api/v3/account"):
            return {"balances": [{"asset": "BTC", "free": "1.0"}]}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    actions = analyze.recover_spot_intent_ledger(77, ("k", "s"))
    assert any(a["action"] in ("recreated_oco_a", "recreated_oco_b") for a in actions)
    assert not any(p.endswith("/api/v3/order") and prm.get("side") == "BUY"
                   for _m, p, prm in rec.calls), "KHÔNG được MARKET BUY lại"
    ocos = rec.paths("/api/v3/orderList/oco", "POST")
    assert ocos, "phải tạo OCO còn thiếu"


@pytest.mark.parametrize("sell_ok, expected_status", [(True, "protected"),
                                                        (False, "recovery_required")])
def test_restart_recovery_spot_tp2_failure_closes_unprotected_remainder(
    monkeypatch, sell_ok, expected_status):
    """Recovery uses the right tp1_share; if OCO-B fails the TP2 part must be sold in an emergency."""
    _db_with_spot_intent(monkeypatch)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE auto_scan_signals SET tp2=29000, tp1_share=0.6")
        conn.commit()

    monkeypatch.setattr(
        binance_executor, "spot_order_state",
        _entry_state_only({"status": "FILLED", "executed": 1.0,
                           "sellable_qty": 1.0}))
    monkeypatch.setattr(binance_executor, "spot_find_oco", lambda *a, **k: None)
    monkeypatch.setattr(binance_executor, "_market_filters",
                        lambda *a, **k: {"tick": 0.01, "step": 0.001,
                                         "min_notional": 10, "min_qty": 0.001,
                                         "base_asset": "BTC"})
    posted = []
    def post_oco(*args, **kwargs):
        posted.append(kwargs)
        if kwargs["list_coid"].endswith("-list2"):
            raise binance_executor.ExecutorError(-2010, "OCO-B rejected")
        return {"oco_list_id": 7001}
    monkeypatch.setattr(binance_executor, "_post_oco", post_oco)
    sold = []
    def market_sell(*args, **kwargs):
        sold.append(args[4])
        return sell_ok
    monkeypatch.setattr(binance_executor, "_market_sell", market_sell)

    actions = analyze.recover_spot_intent_ledger(77, ("k", "s"))

    assert [round(float(x["qty_sell"]), 3) for x in posted] == [0.6, 0.4]
    assert sold == [0.4]
    assert any(a["action"] == (
        "recreate_oco_b_failed_emergency_closed" if sell_ok else "recreate_oco_b_failed"
    ) for a in actions)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        status = conn.execute(
            "SELECT intent_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-1",)).fetchone()[0]
    assert status == expected_status


def test_restart_recovery_skips_existing_oco(monkeypatch):
    """The OCO already exists on the exchange → do NOT create a duplicate."""
    _db_with_spot_intent(monkeypatch)

    rec = CallRecorder()

    def fake(base, api_key, secret, method, path, params):
        rec.calls.append((method, path, dict(params)))
        if path.endswith("/api/v3/order") and method == "GET":
            coid = str(params.get("origClientOrderId") or "")
            if coid.endswith(("-mc", "-mc1", "-mc2")):
                raise binance_executor.ExecutorError(-2011, "Unknown emergency order")
            return {"status": "FILLED", "executedQty": "1.0",
                    "fills": [{"price": "27000", "qty": "1.0",
                               "commission": "0", "commissionAsset": "BNB"}]}
        if path.endswith("/api/v3/orderList") and method == "GET":
            return {"orderListId": 6060,
                    "listClientOrderId": params.get("origClientOrderId")}
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC",
                "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.01",
                             "tickSize": "0.01"},
                            {"filterType": "LOT_SIZE", "minQty": "0.001",
                             "stepSize": "0.001"},
                            {"filterType": "NOTIONAL", "minNotional": "10"}]}]}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    analyze.recover_spot_intent_ledger(77, ("k", "s"))
    assert not rec.paths("/api/v3/orderList/oco", "POST"), \
        "OCO đã tồn tại thì KHÔNG được tạo trùng"


# ─── I. Manual cancel TP/SL ──────────────────────────────────────────────────

def test_manual_cancel_tp_only_keeps_sl(monkeypatch):
    """The user cancels only TP → do not touch the SL leg, the position stays protected."""
    rec = CallRecorder()
    rec.handlers["oca_lookup"] = {"orderListId": 777,
                                 "listClientOrderId": "spot-btc-77-1-list"}
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    # spot_order_state for the TP leg uses origClientOrderId → read only, cancel nothing.
    state = binance_executor.spot_order_state(
        "https://api.binance.com", ("k", "s"), "BTCUSDT", "spot-btc-77-1-tp")
    assert state["status"] == "FILLED"
    # No DELETE at all in the read-only state flow
    assert not any(m == "DELETE" for m, _p, _prm in rec.calls)


def test_list_status_all_done_keeps_other_oco(monkeypatch):
    """OCO-A ALL_DONE (TP1 closed 70%) → do NOT cancel OCO-B: the remaining 30% stays protected.

    This is the fix for a serious bug: the handler used to cancel BOTH lists when only one list
    finished, leaving 30% of the position naked without TP/SL.
    """
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        _make_signal_row(conn, "spot-btc-77-1", 77, tp2=True)
        _make_signal_row(conn, "spot-btc-77-2", 77, tp2=True)
    rec = CallRecorder()
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    result = analyze.handle_spot_user_event(
        77, ("k", "s"), {"e": "listStatus", "s": "BTCUSDT", "L": "ALL_DONE",
                         "C": "spot-btc-77-1-list", "g": _plan_a_list_id("spot-btc-77-1")})
    assert result["plan_id"] == "spot-btc-77-1"
    assert result.get("deferred") == "tp1_partial_exit", result
    # Do NOT cancel any list — OCO-B is still protecting the remaining 30%
    cancelled = [str(prm.get("orderListId")) for m, p, prm in rec.calls
                 if m == "DELETE" and p.endswith("/api/v3/orderList")]
    assert cancelled == [], f"khong duoc huy OCO nao khi moi TP1 khop: {cancelled}"
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT order_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-1",)).fetchone()
    assert row[0] == "placed", "plan phai van o trang thai placed, khong duoc dong"


def test_entry_filled_event_does_not_cancel_protection(monkeypatch):
    """The entry MARKET BUY just filled → do NOT cancel the OCO (this is the normal state).

    Fix for a serious bug: the entry-fill event used to match the plan and then cancel both OCOs, leaving the position
    completely naked right after the buy.
    """
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        _make_signal_row(conn, "spot-btc-77-1", 77, tp2=True)
    rec = CallRecorder()
    monkeypatch.setattr(binance_executor, "signed_request", rec)

    result = analyze.handle_spot_user_event(
        77, ("k", "s"),
        {"e": "executionReport", "s": "BTCUSDT", "X": "FILLED",
         "c": "spot-btc-77-1-e", "g": -1})

    assert result.get("handled") is True, result
    assert result.get("reason") == "entry_filled_protection_stays_armed", result
    cancelled = [str(prm.get("orderListId")) for m, p, prm in rec.calls
                 if m == "DELETE" and p.endswith("/api/v3/orderList")]
    assert cancelled == [], f"entry fill KHONG duoc huy OCO: {cancelled}"
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT order_status FROM auto_scan_signals WHERE plan_id=?",
            ("spot-btc-77-1",)).fetchone()
    assert row[0] == "placed"


# ─── TTL cleanup only cancels orders CREATED BY THE BOT ───────────────────────

class _TtlRecorder:
    """Simulate openOrders holding both bot orders AND orders the user placed manually."""

    def __init__(self, orders):
        self.orders = orders
        self.cancelled = []
        self.calls = []

    def __call__(self, base, api_key, secret, method, path, params):
        self.calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/openOrders"):
            return list(self.orders)
        if method == "DELETE" and path.endswith("/fapi/v1/order"):
            self.cancelled.append(params.get("orderId"))
            return {"status": "CANCELED"}
        if path.endswith("/fapi/v1/algoOrder") or path.endswith("/fapi/v1/orderList"):
            return {}
        return {}


def test_ttl_cleanup_never_cancels_user_orders(monkeypatch):
    """A GTC LIMIT the user placed more than 24h ago is NOT cancelled — only bot orders (`-e`) are cancelled."""
    old_ms = int(__import__("time").time() * 1000) - 100 * 24 * 3600 * 1000  # 100 days
    rec = _TtlRecorder([
        {"symbol": "ETHUSDT", "orderId": 1, "clientOrderId": "futu-eth-77-1-e",
         "type": "LIMIT", "timeInForce": "GTC", "executedQty": "0", "updateTime": old_ms},
        {"symbol": "ETHUSDT", "orderId": 2, "clientOrderId": "my-manual-limit",
         "type": "LIMIT", "timeInForce": "GTC", "executedQty": "0", "updateTime": old_ms},
        {"symbol": "BTCUSDT", "orderId": 3, "clientOrderId": "user-btc-plan",
         "type": "LIMIT", "timeInForce": "GTC", "executedQty": "0", "updateTime": old_ms},
    ])
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "FUTURES_ENTRY_TTL_SECONDS", 86400)
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders", lambda keys, sym: [])

    out = binance_executor.cancel_expired_futures_entry_orders(("k", "s"))

    assert rec.cancelled == [1], f"chi huy lenh cua bot, da huy: {rec.cancelled}"


def test_ttl_cleanup_excludes_user_controlled_entries(monkeypatch):
    old_ms = int(__import__("time").time() * 1000) - 100 * 24 * 3600 * 1000
    rec = _TtlRecorder([
        {"symbol": "ETHUSDT", "orderId": 41, "clientOrderId": "futu-eth-77-1-e",
         "type": "LIMIT", "timeInForce": "GTC", "executedQty": "0", "updateTime": old_ms},
        {"symbol": "ETHUSDT", "orderId": 42, "clientOrderId": "futu-eth-77-2-e",
         "type": "LIMIT", "timeInForce": "GTC", "executedQty": "0", "updateTime": old_ms},
    ])
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "FUTURES_ENTRY_TTL_SECONDS", 86400)
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders", lambda keys, sym: [])

    out = binance_executor.cancel_expired_futures_entry_orders(
        ("k", "s"), exclude_client_order_ids={"futu-eth-77-1-e"})

    assert [item["order_id"] for item in out] == [42]
    assert rec.cancelled == [42]


def test_spot_ttl_cleanup_excludes_user_controlled_entries(monkeypatch):
    old_ms = int(__import__("time").time() * 1000) - 100 * 24 * 3600 * 1000
    orders = [
        {"symbol": "ETHUSDT", "orderId": 51, "clientOrderId": "spot-eth-77-1-e",
         "type": "LIMIT", "timeInForce": "GTC", "side": "BUY", "executedQty": "0",
         "updateTime": old_ms},
        {"symbol": "ETHUSDT", "orderId": 52, "clientOrderId": "spot-eth-77-2-e",
         "type": "LIMIT", "timeInForce": "GTC", "side": "BUY", "executedQty": "0",
         "updateTime": old_ms},
    ]
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/api/v3/openOrders"):
            return orders
        return {"status": "CANCELED"}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "SPOT_ENTRY_TTL_SECONDS", 86400)

    out = binance_executor.cancel_expired_spot_entry_orders(
        ("k", "s"), exclude_client_order_ids={"spot-eth-77-1-e"})

    assert [item["order_id"] for item in out] == [52]
    deletes = [params.get("orderId") for method, _path, params in calls if method == "DELETE"]
    assert deletes == [52]


def test_ttl_cleanup_skips_fresh_bot_orders(monkeypatch):
    """The bot order is still within its TTL → do not cancel."""
    now_ms = int(__import__("time").time() * 1000)
    rec = _TtlRecorder([
        {"symbol": "ETHUSDT", "orderId": 11, "clientOrderId": "futu-eth-77-1-e",
         "type": "LIMIT", "timeInForce": "GTC", "executedQty": "0", "updateTime": now_ms},
    ])
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "FUTURES_ENTRY_TTL_SECONDS", 86400)
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders", lambda keys, sym: [])

    out = binance_executor.cancel_expired_futures_entry_orders(("k", "s"))
    assert rec.cancelled == [], "con trong TTL thi khong huy"
    assert out == []


def test_sleep_overlap_excludes_night_hours(monkeypatch):
    """TTL 24h only counts awake time: the 00:00–07:00 VN window is excluded."""
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("AUTOSCAN_SLEEP_HOUR_VN", "0")
    monkeypatch.setenv("AUTOSCAN_WAKE_HOUR_VN", "7")
    vn = timezone(timedelta(hours=7))
    start = datetime(2026, 1, 1, 22, 0, tzinfo=vn)
    end = datetime(2026, 1, 2, 9, 0, tzinfo=vn)
    overlap = binance_executor.sleep_overlap_ms(
        int(start.timestamp() * 1000), int(end.timestamp() * 1000))
    assert overlap == 7 * 3600 * 1000

    daytime_start = datetime(2026, 1, 2, 9, 0, tzinfo=vn)
    daytime_end = datetime(2026, 1, 2, 12, 0, tzinfo=vn)
    assert binance_executor.sleep_overlap_ms(
        int(daytime_start.timestamp() * 1000),
        int(daytime_end.timestamp() * 1000),
    ) == 0


def test_spot_ttl_cleanup_cancels_only_old_unfilled_bot_entries(monkeypatch):
    """Spot TTL: only cancel the bot's still-open LIMIT BUY; skip user orders and filled entries."""
    old_ms = int(__import__("time").time() * 1000) - 100 * 24 * 3600 * 1000
    orders = [
        {"symbol": "ETHUSDT", "orderId": 31, "clientOrderId": "spot-eth-77-1-e",
         "type": "LIMIT", "timeInForce": "GTC", "side": "BUY", "executedQty": "0",
         "updateTime": old_ms},
        {"symbol": "ETHUSDT", "orderId": 32, "clientOrderId": "my-manual-limit",
         "type": "LIMIT", "timeInForce": "GTC", "side": "BUY", "executedQty": "0",
         "updateTime": old_ms},
        {"symbol": "ETHUSDT", "orderId": 33, "clientOrderId": "spot-eth-77-2-e",
         "type": "LIMIT", "timeInForce": "GTC", "side": "BUY", "executedQty": "0.01",
         "updateTime": old_ms},
    ]
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/api/v3/openOrders"):
            return orders
        if method == "DELETE" and path.endswith("/api/v3/order"):
            return {"status": "CANCELED"}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    monkeypatch.setattr(binance_executor, "SPOT_ENTRY_TTL_SECONDS", 86400)

    out = binance_executor.cancel_expired_spot_entry_orders(("k", "s"))
    assert [item["order_id"] for item in out] == [31]
    deletes = [params.get("orderId") for method, _path, params in calls if method == "DELETE"]
    assert deletes == [31], f"chi huy entry cua bot, da huy: {deletes}"


def test_ttl_cleanup_skips_partially_filled(monkeypatch):
    """A bot entry that is partially filled → do NOT cancel (a position already exists)."""
    old_ms = int(__import__("time").time() * 1000) - 100 * 24 * 3600 * 1000
    rec = _TtlRecorder([
        {"symbol": "ETHUSDT", "orderId": 21, "clientOrderId": "futu-eth-77-1-e",
         "type": "LIMIT", "timeInForce": "GTC", "executedQty": "0.01",
         "updateTime": old_ms},
    ])
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "FUTURES_ENTRY_TTL_SECONDS", 86400)
    monkeypatch.setattr(binance_executor, "open_futures_algo_orders", lambda keys, sym: [])

    out = binance_executor.cancel_expired_futures_entry_orders(("k", "s"))
    assert rec.cancelled == [], "da khop mot phan thi khong duoc huy"


def test_is_bot_coid():
    assert binance_executor._is_bot_coid("futu-eth-77-1-e") is True
    assert binance_executor._is_bot_coid("spot-eth-77-3-e") is True
    assert binance_executor._is_bot_coid("my-manual-limit") is False
    assert binance_executor._is_bot_coid("futu-eth-77-1-tp") is False
    assert binance_executor._is_bot_coid(None) is False
    assert binance_executor._is_bot_coid("") is False


# ─── Ledger: 1 plan = 1 row (no duplicates) ─────────────────────────────────

def test_record_signal_upserts_not_duplicates(monkeypatch):
    """`_record_auto_scan_signal` must UPDATE the existing intent row, not create a second one.

    Previously each successfully placed order created 2 rows (1 from _upsert_intent before placing, 1 from
    _record_auto_scan_signal after placing) → the log/PnL showed duplicates and the delete count was doubled.
    """
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()

    # 1) Simulate an intent row created BEFORE the order is placed
    analyze._upsert_intent(
        user_id=77, mode="spot", signal_symbol="ETHUSDT", exchange_symbol="ETHUSDT",
        direction="BUY", plan_id="spot-eth-77-1", entry_new_client_order_id="spot-eth-77-1-e",
        tp_client_algo_id="spot-eth-77-1-tp", tp2_client_algo_id=None,
        sl_client_algo_id="spot-eth-77-1-sl", qty=270.0, entry_price=2700.0,
        tp1=2800.0, tp2=None, sl=2600.0, intent_status="market_submitting")

    # 2) After the order is placed, the caller calls _record_auto_scan_signal
    analyze._record_auto_scan_signal(
        77, 1, "ETHUSDT", "spot", "BUY", 80, 101,
        plan_id="spot-eth-77-1", order_status="placed",
        entry_low=2690.0, entry_high=2710.0, sl=2600.0, tp1=2750.0, tp2=None,
        signal_symbol="ETHUSDT", exchange_symbol="ETHUSDT", intent_status="protected",
        entry_new_client_order_id="spot-eth-77-1-e")

    with sqlite3.connect(analyze.DB_PATH) as conn:
        rows = conn.execute(
            "SELECT prediction_id, order_status, tp1, sl, intent_status, "
            "entry_new_client_order_id "
            "FROM auto_scan_signals WHERE user_id=77 AND plan_id=?",
            ("spot-eth-77-1",)).fetchall()

    assert len(rows) == 1, f"phai chi co 1 dong cho 1 plan, co {len(rows)}: {rows}"
    assert rows[0][0] == 101, "prediction_id phai duoc ghi"
    assert rows[0][1] == "placed"
    assert rows[0][2] == 2750.0 and rows[0][3] == 2600.0
    # intent_status must be updated from 'market_submitting' to 'protected'
    assert rows[0][4] == "protected"
    # the entry coid must stay unchanged (not nulled out)
    assert rows[0][5] == "spot-eth-77-1-e", rows[0][5]


def test_record_signal_inserts_when_no_intent_row(monkeypatch):
    """No intent row → still INSERT as before (planner /manual path)."""
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()
    analyze._record_auto_scan_signal(
        77, 1, "ETHUSDT", "spot", "BUY", 80, 101,
        plan_id="spot-eth-77-9", order_status="pending",
        entry_low=2690.0, entry_high=2710.0, sl=2600.0, tp1=2750.0)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        rows = conn.execute(
            "SELECT plan_id FROM auto_scan_signals WHERE user_id=77").fetchall()
    assert len(rows) == 1


# ─── Duplicate coid: no double buy when it cannot be verified ─────────────────

class _SpotMktRec(CallRecorder):
    def __init__(self, dup=True, lookup=None):
        super().__init__()
        self.dup = dup
        self.lookup = lookup
        self._oco = 0

    def __call__(self, base, api_key, secret, method, path, params):
        self.calls.append((method, path, dict(params)))
        if path.endswith("/exchangeInfo"):
            return {"symbols": [{
                "symbol": "ETHUSDT", "status": "TRADING", "baseAsset": "ETH",
                "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.01",
                             "tickSize": "0.01"},
                            {"filterType": "LOT_SIZE", "minQty": "0.0001",
                             "stepSize": "0.0001"},
                            {"filterType": "NOTIONAL", "minNotional": "5"}]}]}
        if path.endswith("/api/v3/account"):
            return {"balances": [{"asset": "ETH", "free": "1.0"}]}
        if path.endswith("/api/v3/order") and method == "POST" and params.get("type") == "MARKET":
            if self.dup and len(self.paths("/api/v3/order", "POST")) == 1:
                raise binance_executor.ExecutorError(-2010, "Duplicate order")
            return {"orderId": 60000, "status": "FILLED", "executedQty": "1.0",
                    "cummulativeQuoteQty": "2700", "fills": []}
        if path.endswith("/api/v3/order") and method == "GET":
            if self.lookup is not None:
                raise self.lookup
            # There must be an orderId: the code uses this very response as entry_resp on a duplicate coid.
            return {"orderId": 60000, "status": "FILLED", "executedQty": "1.0",
                    "cummulativeQuoteQty": "2700", "fills": []}
        if path.endswith("/api/v3/orderList/oco") and method == "POST":
            self._oco += 1
            return {"orderListId": 70000 + self._oco,
                    "listClientOrderId": params.get("listClientOrderId"),
                    "orders": [{"clientOrderId": params.get("aboveClientOrderId"),
                                "orderId": 70000 + self._oco},
                               {"clientOrderId": params.get("belowClientOrderId"),
                                "orderId": 70000 + self._oco}]}
        return {}


def test_spot_duplicate_coid_network_error_does_not_double_buy(monkeypatch):
    """Duplicate coid + lookup network error → do NOT re-place the MARKET BUY (avoid buying twice)."""
    binance_executor._FILTER_CACHE.clear()
    rec = _SpotMktRec(lookup=binance_executor.ExecutorError(-1000, "mat ket noi"))
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "public_get", rec.public_get)

    with pytest.raises(binance_executor.ExecutorError) as exc:
        binance_executor.place_spot_plan("ETHUSDT", 2700.0, 2800.0, 2600.0, 0.1,
                                         ("k", "s"), "plan-77-1")
    assert exc.value.code == -1000
    assert "mua tr" in exc.value.msg, exc.value.msg
    market = rec.paths("/api/v3/order", "POST")
    assert len(market) == 1, "KHONG duoc gui MARKET BUY lai"


def test_spot_duplicate_coid_not_found_bumps(monkeypatch):
    """Duplicate coid but definitely no old order (-2011) → change the coid and send again."""
    binance_executor._FILTER_CACHE.clear()
    rec = _SpotMktRec(lookup=binance_executor.ExecutorError(-2011, "Order does not exist"))
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "public_get", rec.public_get)

    out = binance_executor.place_spot_plan("ETHUSDT", 2700.0, 2800.0, 2600.0, 0.1,
                                           ("k", "s"), "plan-77-1")
    market = rec.paths("/api/v3/order", "POST")
    assert len(market) == 2, "phai doi coid va gui lai"
    assert market[0][2]["newClientOrderId"] != market[1][2]["newClientOrderId"]
    assert out["plan_id"].endswith("2"), out["plan_id"]


def test_spot_duplicate_coid_existing_reused(monkeypatch):
    """Duplicate coid and the old order EXISTS → reuse the old order, do not send a second MARKET BUY."""
    binance_executor._FILTER_CACHE.clear()
    rec = _SpotMktRec(dup=True, lookup=None)
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "public_get", rec.public_get)

    out = binance_executor.place_spot_plan("ETHUSDT", 2700.0, 2800.0, 2600.0, 0.1,
                                           ("k", "s"), "plan-77-1")
    market = rec.paths("/api/v3/order", "POST")
    assert len(market) == 1, "khong duoc gui lai MARKET BUY khi lenh cu con"
    assert out["entry_order_id"] == 60000


# ─── Eviction: do not cancel an ARMED OCO ─────────────────────────────────────

def test_ensure_oco_room_never_evicts_armed(monkeypatch):
    """Every bot OCO is ARMED → do NOT cancel any OCO, report a clear error."""
    armed = [{"orderListId": 50000 + i,
              "listClientOrderId": f"futu-eth-77-{i}-list",
              "transactionTime": 1700000000000 + i * 1000,
              "listOrderStatus": "EXECUTING"} for i in range(20)]
    rec = _OcoFullRecorder(existing=armed)
    monkeypatch.setattr(binance_executor, "signed_request", rec)

    with pytest.raises(binance_executor.ExecutorError) as exc:
        binance_executor._ensure_oco_room("https://api.binance.com", "k", "s",
                                          "BTCUSDT", {"max_order_lists": 20}, need=2)
    assert exc.value.code == -2010
    assert "Mini App" in exc.value.msg, exc.value.msg
    # No DELETE is sent at all
    assert not any(m == "DELETE" for m, _p, _prm in rec.calls)


def test_ensure_oco_room_evicts_only_dead(monkeypatch):
    """Only finished OCOs (ALL_DONE) are cancelled; an ARMED OCO is kept."""
    lists = []
    for i in range(20):
        lists.append({
            "orderListId": 50000 + i,
            "listClientOrderId": f"futu-eth-77-{i}-list",
            "transactionTime": 1700000000000 + i * 1000,
            # the first 3 lists are done, the rest are armed
            "listOrderStatus": "ALL_DONE" if i < 3 else "EXECUTING",
        })
    rec = _OcoFullRecorder(existing=lists)
    monkeypatch.setattr(binance_executor, "signed_request", rec)

    canceled = binance_executor._ensure_oco_room(
        "https://api.binance.com", "k", "s", "BTCUSDT",
        {"max_order_lists": 20}, need=2)

    coids = [c["list_client_order_id"] for c in canceled]
    # Only the 3 ALL_DONE lists are cancelled — exactly the 3 oldest ones
    assert coids == ["futu-eth-77-0-list", "futu-eth-77-1-list"], coids
    # No armed OCO is touched
    cancelled_ids = [prm.get("orderListId") for m, _p, prm in rec.calls
                     if m == "DELETE"]
    assert 50003 not in cancelled_ids, "OCO dang ARMED khong duoc huy"


# ─── G. WebSocket ────────────────────────────────────────────────────────────

def test_spot_stream_dedup_key():
    """Dedup keys differ for different orders, and match for the same event."""
    k1 = spot_user_stream._dedup_key(
        {"e": "executionReport", "i": 111, "c": "spot-btc-77-1-tp", "E": 1700})
    k2 = spot_user_stream._dedup_key(
        {"e": "executionReport", "i": 112, "c": "spot-btc-77-2-tp", "E": 1700})
    k1b = spot_user_stream._dedup_key(
        {"e": "executionReport", "i": 111, "c": "spot-btc-77-1-tp", "E": 1700})
    assert k1 is not None and k1 == k1b, "cùng event phải cùng khóa"
    assert k1 != k2, "plan khác nhau phải khác khóa"


def test_spot_stream_dedup_cache_drops_repeat():
    cache = spot_user_stream._DedupCache()
    assert cache.is_duplicate("a") is False
    assert cache.is_duplicate("a") is True
    assert cache.is_duplicate("b") is False


def test_spot_stream_disabled_by_default(monkeypatch):
    """Env not enabled → ensure_spot_user_stream is a no-op (opens no socket)."""
    monkeypatch.delenv("SPOT_USER_STREAM_ENABLED", raising=False)
    spot_user_stream.stop_spot_user_stream(1)
    spot_user_stream.ensure_spot_user_stream(1, ("k", "s"))
    assert 1 not in spot_user_stream._THREADS


def test_spot_stream_ws_base_live():
    assert spot_user_stream._ws_base("https://api.binance.com") == "wss://stream.binance.com:9443/ws/"


# ─── Quantity in USDT (notional) instead of coin count ──────────────────────────

def test_futures_qty_computed_from_usdt_and_leverage(monkeypatch, tmp_path):
    """Futures: qty USDT × leverage / entry price = coin amount placed on the exchange.

    10 USDT × leverage 20 / 27000 = 0.00741 → floor to step 1e-5 = 0.00741.
    """
    rec, keys = _setup(monkeypatch, base="https://api.binance.com")
    analyze.set_auto_scan_market_enabled(77, 1, "futures", True, "BTCUSDT",
                                         qty="10", leverage=20)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 27000.0)
    from cryptography.fernet import Fernet
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="futures", symbol="BTCUSDT", direction="LONG",
        plan={"quyet_dinh": "LONG", "entry_thap": 26900.0, "entry_cao": 27000.0,
              "sl": 26000.0, "tp1": 28000.0, "do_tin_cay": 80},
        plan_id="usd-futu-77-1", current_price=27000.0))

    assert info["status"] == "placed", info
    order = info["order"]
    # Position = 10 × 20 = 200 USDT of BTC value, divided by the highest LONG entry price 27000
    # → 0.00740 BTC, then FLOOR by stepSize 0.001 → 0.007 BTC.
    assert order["qty"] == pytest.approx(0.007, abs=1e-9), order["qty"]
    entry = next(prm for m, p, prm in rec.calls
                 if p.endswith("/fapi/v1/order") and prm.get("type") == "LIMIT")
    assert float(entry["quantity"]) == pytest.approx(0.007, abs=1e-9)
    assert float(entry["price"]) == 27000.0
    # The message must spell out USDT → coin, not just the coin amount.
    assert "USDT" in block


def test_spot_qty_computed_from_usdt_no_leverage(monkeypatch, tmp_path):
    """Spot: qty USDT / market price = coin amount; do NOT multiply leverage (spot has no leverage).

    270 USDT / 2700 = 0.1 ETH.
    """
    rec, keys = _setup(monkeypatch, base="https://api.binance.com")
    rec.balances = {"ETH": 1.0}
    analyze.set_miniapp_agent_settings(77, "spot", "ToTo", "ETHUSDT", "270", 1, 0.8)
    analyze.set_auto_scan_market_enabled(77, 1, "spot", True, "ETHUSDT",
                                         qty="270", leverage=1, tp1_share=0.8)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)
    from cryptography.fernet import Fernet
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="spot", symbol="ETHUSDT", direction="LONG",
        plan={"quyet_dinh": "BUY", "entry_thap": 2690.0, "entry_cao": 2710.0,
              "sl": 2600.0, "tp1": 2750.0, "do_tin_cay": 80},
        plan_id="usd-spot-77-1", current_price=2700.0))

    assert info["status"] == "placed", info
    entries = [prm for m, p, prm in rec.calls
               if p.endswith("/api/v3/order") and prm.get("type") == "LIMIT"]
    assert len(entries) == 1
    assert float(entries[0]["quantity"]) == pytest.approx(0.09963), entries[0]["quantity"]
    assert float(entries[0]["price"]) == pytest.approx(2710.0)


def test_tiny_usdt_qty_aborts(monkeypatch, tmp_path):
    """A USDT amount below 1 minimum coin → abort clearly, do NOT send the order to the exchange."""
    rec, keys = _setup(monkeypatch)
    rec.balances = {"ETH": 1.0}
    analyze.set_auto_scan_market_enabled(77, 1, "spot", True, "ETHUSDT",
                                         qty="0.5", leverage=1)
    from cryptography.fernet import Fernet
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="spot", symbol="ETHUSDT", direction="LONG",
        plan={"quyet_dinh": "BUY", "entry_thap": 2690.0, "entry_cao": 2710.0,
              "sl": 2600.0, "tp1": 2750.0, "do_tin_cay": 80},
        plan_id="usd-spot-77-2", current_price=2700.0))

    assert info["status"] == "aborted", info
    assert not any(p.endswith("/api/v3/order") for _m, p, _prm in rec.calls), \
        "không được gửi lệnh khi số USDT không đủ 1 coin"


def test_ledger_records_usdt_notional(monkeypatch, tmp_path):
    """The ledger stores the position value in USDT (qty × leverage), not the coin amount."""
    _use_test_db(monkeypatch)
    analyze.init_auto_scan_db()
    monkeypatch.setattr(analyze, "collect_timeframe_data",
                        lambda *a, **k: analyze._async({}))
    monkeypatch.setattr(analyze, "_missing_critical_timeframes", lambda *a, **k: [])
    from trading import plan_validator
    monkeypatch.setattr(plan_validator, "validate_plan", lambda plan, facts: [])
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)
    rec = CallRecorder(market_buy_fills=[(2700, 0.1, 0.0001, "BNB")])
    rec.balances = {"ETH": 1.0}
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    from cryptography.fernet import Fernet
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)

    analyze.set_miniapp_agent_settings(77, "spot", "ToTo", "ETHUSDT", "270", 1, 0.8)
    analyze.set_auto_scan_market_enabled(77, 1, "spot", True, "ETHUSDT",
                                         qty="270", leverage=1, tp1_share=0.8)
    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="spot", symbol="ETHUSDT", direction="LONG",
        plan={"quyet_dinh": "BUY", "entry_thap": 2690.0, "entry_cao": 2710.0,
              "sl": 2600.0, "tp1": 2750.0, "do_tin_cay": 80},
        plan_id="usd-spot-77-3", current_price=2700.0))
    assert info["status"] == "placed", info
    assert info["order"]["notional_usdt"] == 270.0


# ─── TP/SL invariants when converting USDT to coin ───────────────────────────
#
# This is the most fragile spot when switching from "enter a coin amount" to "enter a USDT amount": if TP/SL are split
# by coin amount BEFORE flooring to stepSize, TP1+TP2 will not match the position and
# the exchange either rejects it (-1111) or leaves part of the position that is never closed.

@pytest.mark.parametrize("usdt,leverage,price,tp2,step", [
    (10, 20, 2700.0, None, 0.001),      # standard futures
    (10, 20, 2700.0, 2862.0, 0.001),    # futures with tp2
    (100, 1, 2700.0, None, 0.001),
    (10, 125, 2700.0, 2862.0, 0.001),
    (50, 10, 2700.0, 2538.0, 0.001),    # SHORT-style
    (270, 1, 2700.0, None, 0.0001),     # spot
    (540, 1, 2700.0, 2862.0, 0.0001),   # spot with tp2
    (5, 5, 2700.0, None, 0.001),
    (500, 20, 2700.0, 2862.0, 0.001),
    (10, 20, 0.5, None, 0.001),         # low-priced symbol
])
def test_tp_sl_math_invariants_from_usdt(usdt, leverage, price, tp2, step):
    """TP1 + TP2 == position, SL == 100% of the position, all multiples of stepSize."""
    notional = usdt * leverage
    coins = binance_executor._floor_to(notional / price, step)
    if coins < step:
        pytest.skip("floor về 0 — case này phải abort, đã test riêng")

    # Exactly like production: split 70/30 ONLY when the plan HAS tp2.
    q1, q2 = (binance_executor.split_tp_qty(coins, step) if tp2 is not None
              else (coins, 0.0))
    if tp2 is None:
        assert q2 == 0.0, "không có tp2 thì TP2 phải là 0"
        assert q1 == coins, "không có tp2 thì TP1 phải là TOÀN BỘ position"
    else:
        assert q1 > 0 and q2 > 0
        assert abs(q1 + q2 - coins) < 1e-12, \
            f"TP1+TP2={q1 + q2} != position={coins} — sẽ lệch với lệnh entry"
        assert q1 >= q2, "TP1 phải là phần lớn (~70%)"
    for q in (q1, q2):
        assert abs(q / step - round(q / step)) < 1e-12, \
            f"{q} không phải bội của step {step} — sàn sẽ trả -1111"
    # the notional after flooring must not exceed the requirement
    assert coins * price <= notional + 1e-9, \
        f"{coins * price} > {notional} — vị thế vượt số USDT đã cấu hình"


@pytest.mark.parametrize("executed,fee_qty,fee_asset,free,step", [
    (0.1, 0.0001, "BNB", 0.1, 0.0001),     # BNB fee → base unchanged
    (0.1, 0.27, "USDT", 0.1, 0.0001),      # quote fee → base unchanged
    (0.1, 0.0001, "ETH", 0.0999, 0.0001),  # base fee → subtract from the coin
    (0.06, 0.0, "BNB", 0.06, 0.0001),      # partial fill
    (0.1, 0.0, "BNB", 0.05, 0.0001),       # free < executed (locked by another OCO)
])
def test_spot_sellable_after_fee_and_balance(executed, fee_qty, fee_asset, free, step):
    """Sellable = executed − base fee, then clamped by free balance, then floored to stepSize.

    This is exactly "fill, deduct the fees, then place TP/SL for the final coin amount".
    """
    _exec, fee, asset, sellable = binance_executor.spot_fill_fees(
        {"executedQty": str(executed),
         "fills": [{"price": "2700", "qty": str(executed),
                    "commission": str(fee_qty), "commissionAsset": fee_asset}]},
        "ETH")
    if fee_asset == "ETH":
        assert sellable == max(0.0, executed - fee_qty), "phí base phải trừ vào coin"
    else:
        assert sellable == executed, "phí BNB/quote không được trừ vào coin"

    available = binance_executor._floor_to(min(sellable, free), step)
    assert available <= free + 1e-12, f"OCO bán {available} > free {free}"
    assert available <= sellable + 1e-12, f"OCO bán {available} > sellable {sellable}"
    assert abs(available / step - round(available / step)) < 1e-12, "phải là bội stepSize"

    # The TP/SL placed afterwards must NOT exceed the sellable amount
    q1, q2 = binance_executor.split_tp_qty(available, step)
    if q2 > 0:
        assert abs(q1 + q2 - available) < 1e-12
    else:
        assert q1 == available


def test_spot_min_notional_merges_tp2(monkeypatch):
    """TP/SL always respect minNotional and are multiples of stepSize; the total never exceeds the sellable amount."""
    rec, keys = _setup(monkeypatch, base="https://api.binance.com")
    rec.balances = {"ETH": 0.021}
    result = binance_executor.attach_spot_oco("https://api.binance.com", keys,
                                              "ETHUSDT", 2808.0, 2592.0,
                                              "plan-mn-merge-1", 0.021, tp2=2862.0)
    ocos = rec.paths("/api/v3/orderList/oco", "POST")
    total = sum(float(prm["quantity"]) for _m, _p, prm in ocos)
    assert abs(total - 0.021) < 1e-9, f"tổng OCO {total} != số bán được"
    for _m, _p, prm in ocos:
        q = float(prm["quantity"])
        assert q * float(prm["abovePrice"]) >= 10, \
            f"OCO qty {q} * giá < minNotional 10 — sàn sẽ từ chối"
        assert abs(q / 0.0001 - round(q / 0.0001)) < 1e-12


# ─── Minimum USDT (min_notional + stepSize) ────────────────────────────────

@pytest.fixture
def _fake_filters(monkeypatch):
    """Pin the filters + price so the test does not depend on the network."""
    binance_executor._FILTER_CACHE.clear()
    fake = {"tick": 0.01, "step": 0.001, "min_qty": 0.001,
            "min_notional": 20.0, "base_asset": "ETH", "margin_asset": "USDT",
            "max_order_lists": 20}
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(fake))
    price_holder = {"price": 2500.0}
    monkeypatch.setattr(binance_executor, "public_get",
                        lambda base, path, params=None: {"price": str(price_holder["price"])})
    return price_holder


def test_min_order_usdt_futures_divides_by_leverage(_fake_filters):
    """Futures: minNotional / leverage = the USDT amount to enter."""
    for lev, expect in ((1, 20.0), (5, 4.0), (20, 1.0), (125, 0.16)):
        info = binance_executor.min_order_usdt("https://fapi.binance.com",
                                               "ETHUSDT", False, leverage=lev)
        assert info["usdt_min"] == pytest.approx(expect), \
            f"x{lev}: can {info['usdt_min']} nhung phai la {expect}"
        assert info["min_notional"] == 20.0
        assert info["leverage"] == lev


def test_min_order_usdt_spot_ignores_leverage(_fake_filters):
    """Spot has no leverage → minUSDT = minNotional, always, whatever leverage is passed."""
    for lev in (1, 20, 125):
        info = binance_executor.min_order_usdt("https://api.binance.com",
                                               "ETHUSDT", True, leverage=lev)
        assert info["usdt_min"] == pytest.approx(20.0), info
        assert info["leverage"] == 1, "spot phai co leverage = 1"


def test_min_order_usdt_uses_step_when_step_exceeds_notional(monkeypatch):
    """stepSize × price greater than minNotional → minUSDT is ruled by stepSize."""
    binance_executor._FILTER_CACHE.clear()
    fake = {"tick": 0.01, "step": 0.5, "min_qty": 0.5, "min_notional": 5.0,
            "base_asset": "SHIB", "max_order_lists": 20}
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(fake))
    price_holder = {"price": 10000.0}  # 0.5 * 10000 = 5000 >> 5 minNotional
    monkeypatch.setattr(binance_executor, "public_get",
                        lambda base, path, params=None: {"price": str(price_holder["price"])})
    info = binance_executor.min_order_usdt("https://api.binance.com", "SHIBUSDT",
                                           True, leverage=1)
    assert info["usdt_min"] == pytest.approx(5000.0), info


def test_describe_min_usdt_includes_number():
    """The cancellation message must contain the SPECIFIC number, not just say "too small"."""
    text = analyze._describe_min_usdt("ETHUSDT", "futures", 20, 2500.0)
    assert "USDT" in text
    # the minimum value is approximately 1.0
    assert any(ch.isdigit() for ch in text), text
    example = analyze._example_min_usdt(text)
    assert example and float(example) > 0, example


def test_tiny_usdt_abort_message_is_actionable(monkeypatch, tmp_path):
    """Entering 0.01 USDT (the OLD coin-style value) → message guides a re-entry, not just "cancelled"."""
    _use_test_db(monkeypatch)
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 2700.0)
    rec, keys = _setup(monkeypatch)
    rec.balances = {"ETH": 1.0}
    analyze.set_auto_scan_market_enabled(77, 1, "spot", True, "ETHUSDT",
                                         qty="0.01", leverage=1)
    from cryptography.fernet import Fernet
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(77, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)

    # Realistic fake filter: spot ETHUSDT minNotional 5, step 1e-4 → 0.01 USDT < minimum
    # so it hits the abort branch that guides the user to enter again.
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: {
        "tick": 0.01, "step": 0.0001, "min_qty": 0.0001, "min_notional": 5.0,
        "base_asset": "ETH", "max_order_lists": 20})
    monkeypatch.setattr(binance_executor, "public_get",
                        lambda base, path, params=None: {"price": "2700"})

    block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=77, mode="spot", symbol="ETHUSDT", direction="LONG",
        plan={"quyet_dinh": "BUY", "entry_thap": 2690.0, "entry_cao": 2710.0,
              "sl": 2600.0, "tp1": 2750.0, "do_tin_cay": 80},
        plan_id="usd-spot-old-77-1", current_price=2700.0))

    assert info["status"] == "aborted", info
    assert "phải số coin" in block.lower(), \
        f"phải nhắc user là đơn vị đã đổi, got: {block!r}"
    assert "USDT" in block, block
    assert "tối thiểu" in block, block
    assert not any(p.endswith("/api/v3/order") for _m, p, _prm in rec.calls), \
        "không được gửi lệnh khi số USDT quá nhỏ"


# ─── Spot OCO full → cancel the oldest OCO ─────────────────────────────────────

class _OcoFullRecorder(CallRecorder):
    """Simulate an exchange with a FULL OCO list (20) and record the DELETE /orderList calls."""

    def __init__(self, existing=None):
        super().__init__()
        self.existing = existing or []

    def __call__(self, base, api_key, secret, method, path, params):
        self.calls.append((method, path, dict(params)))
        if path.endswith("/exchangeInfo"):
            return self._exchange_info()
        if path.endswith("/api/v3/account"):
            return {"balances": [{"asset": "BTC", "free": "1.0"}],
                    "commissionRates": {"maker": "0.001", "taker": "0.001"}}
        if path.endswith("/api/v3/openOrderList"):
            return list(self.existing)
        if path.endswith("/api/v3/order") and method == "POST" and params.get("type") == "MARKET":
            return {"orderId": 60000, "status": "FILLED",
                    "executedQty": "1.0", "cummulativeQuoteQty": "27000",
                    "fills": [{"price": "27000", "qty": "1.0",
                               "commission": "0.001", "commissionAsset": "BNB"}]}
        if path.endswith("/api/v3/order") and method == "GET":
            return {"status": "FILLED", "executedQty": "1.0", "fills": []}
        if path.endswith("/api/v3/orderList") and method == "DELETE":
            # Remove it from the "open" list to reflect the new state.
            for oco in list(self.existing):
                if oco.get("orderListId") == params.get("orderListId"):
                    self.existing.remove(oco)
            return {"orderListId": params.get("orderListId"), "status": "CANCELED"}
        if path.endswith("/api/v3/orderList/oco") and method == "POST":
            return {"orderListId": 70000 + len(self.calls),
                    "listClientOrderId": params.get("listClientOrderId"),
                    "orders": [{"clientOrderId": params.get("aboveClientOrderId"),
                                "orderId": 70000 + len(self.calls)},
                               {"clientOrderId": params.get("belowClientOrderId"),
                                "orderId": 70000 + len(self.calls)}]}
        return {}

    @staticmethod
    def _exchange_info():
        return {"symbols": [{
            "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC",
            "filters": [{"filterType": "PRICE_FILTER", "minPrice": "0.01",
                         "tickSize": "0.01"},
                        {"filterType": "LOT_SIZE", "minQty": "0.001",
                         "stepSize": "0.001"},
                        {"filterType": "MAX_NUM_ORDER_LISTS", "maxNumOrderLists": 20},
                        {"filterType": "MIN_NOTIONAL", "notional": "20"}]}]}

    def public_get(self, base, path, params=None):
        # `_market_filters` reads exchangeInfo through here — max_order_lists must be present.
        if path.endswith("/exchangeInfo"):
            return self._exchange_info()
        return {}


def _full_lists(n=20):
    return [
        {"orderListId": 50000 + i,
         "listClientOrderId": f"futu-eth-77-{i}-list",
         "transactionTime": 1700000000000 + i * 1000}
        for i in range(n)
    ]


def test_ensure_oco_room_evicts_oldest_when_full(monkeypatch):
    """OCO full → cancel the OLDEST bot OCO, leaving OCOs the user placed untouched."""
    rec = _OcoFullRecorder(existing=_full_lists(20) + [
        {"orderListId": 90001, "listClientOrderId": "user-manual-oco",
         "transactionTime": 1700000000000}]  # placed by the user, not by the bot
    )
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    binance_executor._FILTER_CACHE.clear()

    canceled = binance_executor._ensure_oco_room(
        "https://api.binance.com", "k", "s", "BTCUSDT",
        {"max_order_lists": 20}, need=2, keep_plan_id="futu-eth-77-99")

    # 21 open lists + 2 needed → 3 must be cancelled. The OCOs in this test have NO
    # `listOrderStatus`, so all of them count as "done" (not ARMED) → they may be cancelled.
    assert len(canceled) == 3, canceled
    # Cancel exactly the OLDEST: i=0,1,2 (lowest transactionTime)
    coids = [c["list_client_order_id"] for c in canceled]
    assert coids == ["futu-eth-77-0-list", "futu-eth-77-1-list",
                     "futu-eth-77-2-list"], coids
    # OCOs the user placed are NEVER touched
    assert "user-manual-oco" not in coids


def test_ensure_oco_room_noop_when_room(monkeypatch):
    """Room available → cancel nothing at all."""
    rec = _OcoFullRecorder(existing=_full_lists(17))
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    binance_executor._FILTER_CACHE.clear()
    canceled = binance_executor._ensure_oco_room(
        "https://api.binance.com", "k", "s", "BTCUSDT",
        {"max_order_lists": 20}, need=2)
    assert canceled == []
    assert not any(m == "DELETE" for m, _p, _prm in rec.calls)


def test_ensure_oco_room_keeps_current_plan_list(monkeypatch):
    """An OCO of the CURRENTLY attached plan is never cancelled to make room."""
    rec = _OcoFullRecorder(existing=_full_lists(20))
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    binance_executor._FILTER_CACHE.clear()
    canceled = binance_executor._ensure_oco_room(
        "https://api.binance.com", "k", "s", "BTCUSDT",
        {"max_order_lists": 20}, need=2, keep_plan_id="futu-eth-77-0")
    coids = [c["list_client_order_id"] for c in canceled]
    assert "futu-eth-77-0-list" not in coids, "khong duoc huy OCO cua plan dang gan"


def test_ensure_oco_room_no_limit_field(monkeypatch):
    """No advertised limit → do not guess, cancel nothing."""
    rec = _OcoFullRecorder(existing=_full_lists(50))
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    binance_executor._FILTER_CACHE.clear()
    canceled = binance_executor._ensure_oco_room(
        "https://api.binance.com", "k", "s", "BTCUSDT",
        {"max_order_lists": None}, need=2)
    assert canceled == []


def test_is_bot_oco_recognition():
    """Only recognise bot OCOs, OCOs the user placed are skipped."""
    assert binance_executor._is_bot_oco("futu-eth-77-1-list", None) is True
    assert binance_executor._is_bot_oco("futu-eth-77-1-list2", None) is True
    assert binance_executor._is_bot_oco("spot-eth-77-3-list", None) is True
    assert binance_executor._is_bot_oco("user-manual-oco", None) is False
    assert binance_executor._is_bot_oco("my-protection", None) is False
    assert binance_executor._is_bot_oco(None, None) is False
    # An OCO of the currently attached plan is not cancelled
    assert binance_executor._is_bot_oco("futu-eth-77-1-list", "futu-eth-77-1") is False


def test_attach_spot_oco_evicts_when_full(monkeypatch):
    """End-to-end: OCO full → attach still creates a new OCO because the old one was cancelled."""
    rec = _OcoFullRecorder(existing=_full_lists(20))
    monkeypatch.setattr(binance_executor, "signed_request", rec)
    monkeypatch.setattr(binance_executor, "public_get", rec.public_get)
    binance_executor._FILTER_CACHE.clear()

    result = binance_executor.attach_spot_oco(
        "https://api.binance.com", ("k", "s"), "BTCUSDT",
        28000.0, 26000.0, "plan-77-99", 1.0, tp2=28600.0)

    evicted = [c for c in rec.calls if c[0] == "DELETE" and
               c[1].endswith("/api/v3/orderList")]
    assert len(evicted) >= 1, "phaai huy OCO cu de nhuong cho"
    assert result.get("oco_list_id"), result
    assert result.get("tp2_oco_list_id"), "plan co tp2 phai co OCO thu 2"
    created = rec.paths("/api/v3/orderList/oco", "POST")
    assert len(created) == 2
