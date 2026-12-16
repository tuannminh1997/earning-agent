"""Test turning Auto Scan sessions on/off through the backend — the Mini App is the only control surface."""
import pytest

from core import analyze
from execution import executor as binance_executor
from credentials import key_store
@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    db = str(tmp_path / "on.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    yield


def test_set_enabled_is_idempotent_for_same_symbol_set():
    first = analyze.set_auto_scan_market_enabled(
        77, 1, "futures", True, "ETHUSDT", qty="10", leverage=20
    )
    second = analyze.set_auto_scan_market_enabled(
        77, 1, "futures", True, "ETHUSDT", qty="99", leverage=30
    )
    assert first.get("already_enabled") is not True
    assert second.get("already_enabled") is True
    assert len(analyze.list_auto_scan_sessions(77, "futures")) == 1
    cfg = analyze.get_auto_scan_market_settings(77, "futures")
    assert cfg["qty"] == "10" and cfg["leverage"] == 20


def test_futures_enable_no_longer_checks_hedge_mode(monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("bật phiên không được kiểm tra Hedge Mode nữa")

    monkeypatch.setattr(key_store, "get_api_keys", lambda _uid: ("k", "s"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", _boom)
    result = analyze.set_auto_scan_market_enabled(
        77, 1, "futures", True, "ETHUSDT,BTCUSDT,XRPUSDT", qty="10", leverage=20,
    )
    assert result["enabled"] is True
    assert "hedge_required" not in result
    assert analyze.get_auto_scan_market_settings(77, "futures")["enabled"] is True


def test_futures_enable_rejects_leverage_outside_safety_range():
    result = analyze.set_auto_scan_market_enabled(
        77, 1, "futures", True, "ETHUSDT", qty="10", leverage=51,
    )
    assert result["enabled"] is False
    assert result["leverage_invalid"] is True
    assert analyze.get_auto_scan_market_settings(77, "futures") is None


def test_parse_max_five():
    """Session scan cap matches the 5 agents of each Mini App tab."""
    assert analyze.AUTOSCAN_MAX_SYMBOLS_PER_SESSION == 5
    assert analyze._parse_auto_scan_symbols_text(
        "eth,btc,xrp,sol,ada,doge") == [
            "ETHUSDT", "BTCUSDT", "XRPUSDT", "SOLUSDT", "ADAUSDT"]
    assert analyze._parse_auto_scan_symbols_text("") == []
    assert analyze._parse_auto_scan_symbols_text("eth; btc , xrp") == [
        "ETHUSDT", "BTCUSDT", "XRPUSDT"]
