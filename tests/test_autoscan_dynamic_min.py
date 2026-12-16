"""Regression tests for multi-coin Auto Scan symbols and per-coin Binance minimums."""

import pytest

from core import analyze
from execution import executor as binance_executor
from credentials import key_store
@pytest.fixture(autouse=True)
def _db(monkeypatch, tmp_path):
    db = str(tmp_path / "dynamic_min.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(key_store, "get_api_keys", lambda _uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "verify_order_balance",
                        lambda *a, **k: {"available": 1000.0})
    analyze.init_auto_scan_db()
    yield


def test_min_order_usdt_ceils_quantity_to_step(monkeypatch):
    """Minimum suggestion must survive executor's later quantity floor."""
    fake = {
        "tick": 0.01,
        "step": 0.003,
        "min_qty": 0.003,
        "min_notional": 20.0,
        "base_asset": "ETH",
        "margin_asset": "USDT",
    }
    monkeypatch.setattr(binance_executor, "_market_filters", lambda *a, **k: dict(fake))
    info = binance_executor.min_order_usdt(
        "https://api.binance.com", "ETHUSDT", True, price=2500.0)
    # 20 / 2500 = .008 ETH, ceil to .009 ETH because stepSize = .003.
    assert info["required_qty"] == pytest.approx(0.009)
    assert info["required_notional"] == pytest.approx(22.5)
    assert info["usdt_min"] == pytest.approx(22.5)


def test_dynamic_minimums_are_reported_for_every_coin(monkeypatch):
    values = {"ETHUSDT": 0.25, "BTCUSDT": 0.42, "XRPUSDT": 0.30}
    monkeypatch.setattr(binance_executor, "FUTURES_API_BASE",
                        "https://fapi.binance.com")
    monkeypatch.setattr(binance_executor, "min_order_usdt",
                        lambda base, symbol, spot, leverage=1: {
                            "usdt_min": values[symbol], "min_notional": 5.0,
                            "exchange_symbol": symbol,
                        })

    infos = analyze.auto_scan_min_order_infos("eth,btc,xrp", "futures", leverage=20)
    assert [x["analysis_symbol"] for x in infos] == ["ETHUSDT", "BTCUSDT", "XRPUSDT"]
    assert [x["exchange_symbol"] for x in infos] == ["ETHUSDT", "BTCUSDT", "XRPUSDT"]
    assert [x["usdt_min"] for x in infos] == [0.25, 0.42, 0.30]


def test_symbol_normalization_is_market_specific():
    assert analyze.normalize_auto_scan_symbol("shib", "spot") == "SHIBUSDT"
    assert analyze.normalize_auto_scan_symbol("shib", "futures") == "1000SHIBUSDT"


def test_futures_symbol_validation_accepts_1000_alias(monkeypatch):
    monkeypatch.setattr(binance_executor, "FUTURES_API_BASE",
                        "https://fapi.binance.com")
    monkeypatch.setattr(analyze, "get_binance_symbols",
                        lambda market, refresh=False: frozenset({"1000SHIBUSDT"}))
    ok, normalized = analyze.check_binance_symbol("shib", "futures")
    assert ok is True
    assert normalized == "1000SHIBUSDT"


def test_cancel_pending_uses_exchange_symbol_when_present(monkeypatch):
    calls = []
    get_count = {"n": 0}

    def fake_signed(base, key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET":
            get_count["n"] += 1
            if get_count["n"] == 1:
                return {"status": "NEW", "executedQty": "0"}
            raise binance_executor.ExecutorError(-2011, "gone")
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake_signed)
    out = binance_executor.cancel_pending_plan_orders(
        ("k", "s"), "futures", [{
            "symbol": "SHIBUSDT", "exchange_symbol": "1000SHIBUSDT",
            "entry_order_id": 99, "tp_algo_id": 101,
            "tp2_algo_id": None, "sl_algo_id": 102,
        }])
    assert out
    assert all(call[2].get("symbol") == "1000SHIBUSDT" for call in calls)
