import pytest

from execution import executor as ex
from core import analyze
from credentials import key_store
def test_spot_requires_free_quote_balance(monkeypatch):
    monkeypatch.setattr(ex, "_market_filters", lambda *a, **k: {
        "quote_asset": "USDT", "margin_asset": None,
    })
    monkeypatch.setattr(ex, "signed_request", lambda *a, **k: {
        "balances": [{"asset": "USDT", "free": "9"}]
    })

    with pytest.raises(ex.ExecutorError, match="không đủ số dư khả dụng USDT"):
        ex.verify_order_balance("spot", ("k", "s"), "ETHUSDT", "spot", 10)


def test_futures_uses_available_margin_balance(monkeypatch):
    monkeypatch.setattr(ex, "signed_request", lambda *a, **k: {
        "availableBalance": "99"
    })

    with pytest.raises(ex.ExecutorError, match="không đủ số dư khả dụng USDT"):
        ex.verify_order_balance("futures", ("k", "s"), "ETHUSDT", "futures", 100,
                                leverage=10)


def test_balance_guard_accepts_both_markets(monkeypatch):
    def fake_filters(*args, **kwargs):
        return {"quote_asset": "USDT", "margin_asset": "USDT"}

    monkeypatch.setattr(ex, "_market_filters", fake_filters)
    monkeypatch.setattr(ex, "signed_request", lambda base, *args, **kwargs: (
        {"balances": [{"asset": "USDT", "free": "20"}]}
        if base == "spot" else {"availableBalance": "20"}
    ))

    assert ex.verify_order_balance("spot", ("k", "s"), "ETHUSDT", "spot", 10)["available"] == 20
    assert ex.verify_order_balance("futures", ("k", "s"), "ETHUSDT", "futures", 10)["available"] == 20


def test_autoscan_balance_preflight_rejects_before_planner(monkeypatch):
    monkeypatch.setattr(analyze, "_auto_scan_order_cfg",
                        lambda uid, market, symbol: {
                            "agent": "ToTo", "qty": "24", "leverage": 20,
                            "tp1_share": 0.8,
                        })
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "validate_api_credentials",
                        lambda keys, markets: {m: {"ok": True, "can_trade": True} for m in markets})

    def reject(*args, **kwargs):
        raise ex.ExecutorError(-2019, "không đủ số dư khả dụng USDT: cần ít nhất 24, hiện có 0")

    monkeypatch.setattr(ex, "verify_order_balance", reject)
    error = analyze._autoscan_balance_preflight(77, "futures", "ETHUSDT")
    assert "-2019" in error
    assert "Không" not in error  # helper returns only the exchange reason


def test_autoscan_balance_preflight_fails_closed_on_reservation_error(monkeypatch):
    """A broken cross-agent reservation read must refuse the scan, not skip it."""
    monkeypatch.setattr(analyze, "_auto_scan_order_cfg",
                        lambda uid, market, symbol: {
                            "agent": "ToTo", "qty": "24", "leverage": 20,
                            "tp1_share": 0.8,
                        })
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "validate_api_credentials",
                        lambda keys, markets: {m: {"ok": True, "can_trade": True} for m in markets})
    monkeypatch.setattr(ex, "verify_order_balance",
                        lambda *args, **kwargs: {"available": 999})
    monkeypatch.setattr(
        analyze, "get_auto_scan_market_settings",
        lambda uid, market: (_ for _ in ()).throw(RuntimeError("db down")))

    error = analyze._autoscan_balance_preflight(77, "futures", "ETHUSDT")
    assert error == "Không kiểm tra được số dư của các agent khác, thử lại sau."


def test_autoscan_balance_notice_is_sent_once_then_resets(monkeypatch):
    state = {}
    monkeypatch.setattr(analyze, "_auto_scan_state_get", lambda key: state.get(key))
    monkeypatch.setattr(analyze, "_auto_scan_state_set",
                        lambda key, value: state.__setitem__(key, value))
    reason = "mã -2019: không đủ số dư khả dụng USDT: cần ít nhất 1.2, hiện có 0 cho lệnh FUTURES ETHUSDT."

    first = analyze._autoscan_balance_alert_once(77, "futures", "ETHUSDT", reason)
    second = analyze._autoscan_balance_alert_once(77, "futures", "ETHUSDT", reason)
    assert first == (
        "⚠️ Auto Scan bỏ qua: số dư FUTURES khả dụng không đủ.\n"
        "📦 Cần: 1.20 USDT\n"
        "📦 Hiện có: 0.00 USDT"
    )
    assert second is None

    analyze._autoscan_balance_alert_reset(77, "futures", "ETHUSDT")
    assert analyze._autoscan_balance_alert_once(77, "futures", "ETHUSDT", reason) == first
