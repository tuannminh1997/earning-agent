"""POST /api/key: validate the pair against Binance, persist only when valid."""

from unittest.mock import patch

from api import server as m


GOOD = {"futures": {"ok": True, "can_trade": True}, "spot": {"ok": True, "can_trade": True}}
PARTIAL = {"futures": {"ok": True, "can_trade": True}, "spot": {"ok": False, "error": "no trade"}}
NO_TRADE_PERMS = {
    "futures": {"ok": False, "key_valid": True, "error": "API key chưa bật quyền giao dịch Futures"},
    "spot": {"ok": False, "key_valid": True, "error": "API key chưa bật quyền giao dịch Spot & Margin"},
}
BAD = {"futures": {"ok": False, "error": "x"}, "spot": {"ok": False, "error": "y"}}

# Realistic placeholders: _save_api_key also enforces the wire SHAPE of a Binance
# credential (20-200 base64-ish chars) before touching the network, so a
# 2-character "AK"/"SK" is rejected as malformed instead of reaching the exchange.
KEY = "AKIA1234567890ABCDEFGHIJKLMNOP"
SECRET = "SECRET9876543210ZYXWVUTSRQPONM"


def test_read_refreshes_do_not_consume_write_rate_limit():
    with m._RATE_LOCK:
        m._RATE_EVENTS.clear()
    for _ in range(30):
        assert m._rate_limit("read:user:42", 120, 60.0)[0]
    assert m._rate_limit("write:user:42", 30, 60.0)[0]


def test_empty_key_rejected_without_network():
    with patch("execution.executor.validate_api_credentials") as validate, \
         patch("credentials.key_store.save_api_keys") as save:
        error = m._save_api_key(1, "", "")
    assert error == "API key không hợp lệ"
    validate.assert_not_called()
    save.assert_not_called()


def test_invalid_key_is_not_saved():
    with patch("execution.executor.validate_api_credentials", return_value=BAD), \
         patch("credentials.key_store.save_api_keys") as save:
        error = m._save_api_key(42, KEY, SECRET)
    assert error == "API key không hợp lệ"
    save.assert_not_called()


def test_network_failure_is_treated_as_invalid():
    with patch("execution.executor.validate_api_credentials", side_effect=RuntimeError("net down")), \
         patch("credentials.key_store.save_api_keys") as save:
        error = m._save_api_key(42, KEY, SECRET)
    assert error == "API key không hợp lệ"
    save.assert_not_called()


def test_valid_key_with_one_market_permission_is_saved():
    with patch("execution.executor.validate_api_credentials", return_value=PARTIAL), \
         patch("credentials.key_store.save_api_keys") as save:
        error = m._save_api_key(42, KEY, SECRET)
    assert error is None
    save.assert_called_once_with(42, KEY, SECRET)


def test_valid_key_without_trade_permissions_is_saved_for_later_enable():
    """The user may add the key first and tick the trade boxes on Binance later."""
    with patch("execution.executor.validate_api_credentials", return_value=NO_TRADE_PERMS), \
         patch("credentials.key_store.save_api_keys") as save:
        error = m._save_api_key(42, KEY, SECRET)
    assert error is None
    save.assert_called_once_with(42, KEY, SECRET)


def test_valid_key_is_saved_for_the_calling_user():
    with patch("execution.executor.validate_api_credentials", return_value=GOOD) as validate, \
         patch("credentials.key_store.save_api_keys") as save:
        error = m._save_api_key(42, KEY, SECRET)
    assert error is None
    validate.assert_called_once_with((KEY, SECRET), ("futures", "spot"))
    save.assert_called_once_with(42, KEY, SECRET)


def test_saving_key_stops_streams_pinned_to_the_old_key():
    with patch("execution.executor.validate_api_credentials", return_value=GOOD), \
         patch("credentials.key_store.save_api_keys"), \
         patch("api.server._stop_user_streams") as stop:
        assert m._save_api_key(42, KEY, SECRET) is None
    stop.assert_called_once_with(42)


def test_delete_removes_only_the_calling_user_key():
    with patch("credentials.key_store.delete_api_keys") as delete, \
         patch("api.server._stop_user_streams") as stop:
        m._delete_api_key(42)
    stop.assert_called_once_with(42)
    delete.assert_called_once_with(42)


def test_api_status_missing_without_stored_key():
    with patch("api.server._local_key_state", return_value="none"):
        assert m._api_status_live(1) == "missing"


def test_api_status_ok_for_valid_key_even_without_trade_permission():
    """Key validity and trade permission are independent checks."""
    with patch("api.server._local_key_state", return_value="ok"):
        assert m._api_status_live(1, {"futures": False, "spot": False}, True) == "ok"


def test_api_status_invalid_when_exchange_rejects_key():
    """A key stored locally but deleted on Binance must never read 'Connected'."""
    with patch("api.server._local_key_state", return_value="ok"):
        assert m._api_status_live(1, {"futures": False, "spot": False}, False) == "invalid"


def test_api_status_broken_when_local_key_unreadable():
    with patch("api.server._local_key_state", return_value="broken"):
        assert m._api_status_live(1) == "broken"
