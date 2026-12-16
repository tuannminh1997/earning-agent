"""POST /api/key: the pair is used once and never comes back out.

Covers the three places a credential could escape:
  * the HTTP response (echo / error message),
  * the process log (``print`` of an exception that quotes the request),
  * any other endpoint's payload (``/api/settings`` reports status booleans only).

The handler is driven directly (same technique as
``tests/test_agent_wallet_resilience.py``) so the real router, the real
validation and the real response serialization are exercised.
"""

import io
import json
from unittest.mock import patch

import pytest

from api import server as m


API_KEY = "AKIA1234567890ABCDEFGHIJKLMNOP"
SECRET = "SECRET9876543210ZYXWVUTSRQPONM"


class _FakeSocket:
    def __init__(self):
        self.data = b""

    def write(self, chunk):
        self.data += chunk


def _post_handler(path, body):
    handler = m.Handler.__new__(m.Handler)
    raw = json.dumps(body).encode() if not isinstance(body, bytes) else body
    handler.command = "POST"
    handler.path = path
    handler.headers = {
        "Content-Length": str(len(raw)),
        "X-Telegram-Init-Data": "auth_date=1&hash=deadbeef&user=%7B%7D",
    }
    handler.rfile = io.BytesIO(raw)
    handler.wfile = _FakeSocket()
    handler.client_address = ("127.0.0.1", 12345)
    handler.status = None
    handler.response_headers = {}
    handler.send_response = lambda status, message=None: setattr(handler, "status", status)
    handler.send_header = lambda key, value: handler.response_headers.__setitem__(key, value)
    handler.end_headers = lambda: None
    return handler


def _drive_post(monkeypatch, path, body, *, user_id=4242, admin=False):
    monkeypatch.setattr(m, "_validate_init_data", lambda raw: user_id)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    monkeypatch.setattr(m, "is_admin", lambda uid: admin)
    handler = _post_handler(path, body)
    handler.do_POST()
    text = handler.wfile.data.decode()
    return handler.status, (json.loads(text) if text else None), text


@pytest.fixture(autouse=True)
def _clean_rate_limit():
    """Each test gets a fresh write bucket (5 key-adds / 10 min per user)."""
    with m._RATE_LOCK:
        m._RATE_EVENTS.clear()
    yield
    with m._RATE_LOCK:
        m._RATE_EVENTS.clear()


GOOD = {"futures": {"ok": True, "key_valid": True}, "spot": {"ok": True, "key_valid": True}}


# ─── A2: the secret never comes back out ──────────────────────────────────


def test_saved_key_is_never_echoed_in_the_response(monkeypatch):
    with patch("execution.executor.validate_api_credentials", return_value=GOOD), \
         patch("credentials.key_store.save_api_keys") as save, \
         patch("api.server._stop_user_streams"):
        status, payload, text = _drive_post(
            monkeypatch, "/api/key", {"api_key": API_KEY, "secret": SECRET})

    assert status == 200
    assert payload == {"ok": True, "api_status": "ok"}
    save.assert_called_once_with(4242, API_KEY, SECRET)
    # The only thing the client learns is the status.
    assert API_KEY not in text and SECRET not in text
    assert "api_key" not in text and "secret" not in text


def test_invalid_key_response_names_no_credential(monkeypatch):
    bad = {"futures": {"ok": False, "error": "x"}, "spot": {"ok": False, "error": "y"}}
    with patch("execution.executor.validate_api_credentials", return_value=bad), \
         patch("credentials.key_store.save_api_keys") as save:
        status, payload, text = _drive_post(
            monkeypatch, "/api/key", {"api_key": API_KEY, "secret": SECRET})

    assert status == 400
    assert payload == {"error": "API key không hợp lệ"}
    save.assert_not_called()
    assert API_KEY not in text and SECRET not in text


def test_a_crash_while_saving_does_not_log_the_credentials(monkeypatch, capsys):
    """An unexpected exception must not reach the log with the request in it."""
    with patch("api.server._save_api_key",
               side_effect=RuntimeError(f"signed_request failed for {API_KEY}/{SECRET}")):
        status, payload, text = _drive_post(
            monkeypatch, "/api/key", {"api_key": API_KEY, "secret": SECRET})

    captured = capsys.readouterr()
    assert status == 500
    assert payload == {"error": "internal error"}
    assert API_KEY not in text and SECRET not in text
    # The log line still says WHERE it failed, just not with WHAT.
    assert "POST /api/key failed: RuntimeError" in captured.out
    assert API_KEY not in captured.out and SECRET not in captured.out


def test_a_broken_key_store_is_reported_instead_of_a_500(monkeypatch):
    """Missing DATA_ENCRYPTION_KEY used to escape as 500 'internal error'."""
    from credentials.key_store import KeyError_

    with patch("execution.executor.validate_api_credentials", return_value=GOOD), \
         patch("credentials.key_store.save_api_keys",
               side_effect=KeyError_("Thiếu DATA_ENCRYPTION_KEY")), \
         patch("api.server._stop_user_streams"):
        status, payload, text = _drive_post(
            monkeypatch, "/api/key", {"api_key": API_KEY, "secret": SECRET})

    assert status == 400
    assert payload == {"error": "Không lưu được API key lúc này, thử lại sau."}
    # The env-var name must not leak either.
    assert "DATA_ENCRYPTION_KEY" not in text


# ─── B4: strict body validation on the write endpoint ─────────────────────


def test_unknown_fields_are_rejected_before_any_exchange_call(monkeypatch):
    with patch("execution.executor.validate_api_credentials") as validate, \
         patch("credentials.key_store.save_api_keys") as save:
        status, payload, _ = _drive_post(
            monkeypatch, "/api/key",
            {"api_key": API_KEY, "secret": SECRET, "withdraw": True})

    assert status == 400
    assert payload == {"error": "Yêu cầu không hợp lệ."}
    validate.assert_not_called()
    save.assert_not_called()


@pytest.mark.parametrize("body", [
    {"api_key": {"nested": API_KEY}, "secret": SECRET},
    {"api_key": [API_KEY], "secret": SECRET},
    {"api_key": True, "secret": SECRET},
    {"api_key": API_KEY, "secret": ""},
    {"api_key": "short", "secret": SECRET},
    {"api_key": API_KEY + " with spaces", "secret": SECRET},
    {"api_key": API_KEY[:200] + "A" * 200, "secret": SECRET},
    {},
])
def test_non_string_or_malformed_credentials_are_rejected(monkeypatch, body):
    with patch("execution.executor.validate_api_credentials") as validate, \
         patch("credentials.key_store.save_api_keys") as save:
        status, payload, text = _drive_post(monkeypatch, "/api/key", body)

    assert status == 400
    assert payload == {"error": "API key không hợp lệ"}
    validate.assert_not_called()
    save.assert_not_called()
    assert API_KEY not in text


def test_credential_text_validator_bounds_and_charset():
    assert m._valid_credential_text(API_KEY)
    # A paste with a trailing newline/space is legitimate (the value is trimmed).
    assert m._valid_credential_text(f"  {API_KEY}\n")
    assert not m._valid_credential_text("A" * 19)  # 19 chars is too short
    assert m._valid_credential_text("A" * 20)
    assert not m._valid_credential_text("A" * 201)
    assert not m._valid_credential_text("A" * 16 + " " + "A" * 16)
    assert not m._valid_credential_text(None)
    assert not m._valid_credential_text(12345678901234567890)


# ─── B1/B3: routing, scoping and unimplemented endpoints ──────────────────


def test_unknown_post_path_is_404_and_not_treated_as_market_agents(monkeypatch):
    """/api/sleep-settings was advertised but fell through to the agent router."""
    with patch("api.server._update_market_agent_selection") as update:
        status, payload, _ = _drive_post(
            monkeypatch, "/api/sleep-settings", {"market": "futures", "symbols": []},
            admin=True)

    assert status == 404
    assert payload == {"error": "not found"}
    update.assert_not_called()


def test_market_agents_rejects_a_bare_string_symbol_list(monkeypatch):
    """"BTCUSDT" must not be iterated character by character."""
    with patch("api.server._update_market_agent_selection") as update:
        status, payload, _ = _drive_post(
            monkeypatch, "/api/market-agents", {"market": "futures", "symbols": "BTCUSDT"})

    assert status == 400
    assert payload == {"error": "Danh sách agent không hợp lệ."}
    update.assert_not_called()


def test_market_agents_rejects_unknown_fields(monkeypatch):
    with patch("api.server._update_market_agent_selection") as update:
        status, payload, _ = _drive_post(
            monkeypatch, "/api/market-agents",
            {"market": "futures", "symbols": ["BTCUSDT"], "leverage": 50})

    assert status == 400
    assert payload == {"error": "Yêu cầu không hợp lệ."}
    update.assert_not_called()


def test_key_delete_only_touches_the_calling_user(monkeypatch):
    with patch("credentials.key_store.delete_api_keys") as delete, \
         patch("api.server._stop_user_streams"):
        status, payload, _ = _drive_post(
            monkeypatch, "/api/key/delete", {}, user_id=777)

    assert status == 200 and payload == {"ok": True, "api_status": "missing"}
    delete.assert_called_once_with(777)


# ─── A3: no endpoint reports stored credentials ───────────────────────────


def test_settings_payload_carries_no_key_material(monkeypatch):
    """/api/settings reports status booleans, never the key or the secret."""
    with patch("api.server._read_api_check", return_value={
        "local": "ok", "key_valid": True,
        "permissions": {"futures": True, "spot": True},
        "errors": {"futures": "", "spot": ""},
    }), patch("api.server._local_key_state", return_value="ok"), \
         patch("api.server._is_authorized", return_value=True), \
         patch("api.server.get_whitelist_username", return_value="ha"), \
         patch("api.server.is_admin", return_value=False), \
         patch("api.server.get_plan_notifications_enabled", return_value=False), \
         patch("core.analyze.get_agent_count", return_value=3):
        payload = m._settings_payload(4242)

    text = json.dumps(payload)
    assert "api_key" not in text and "secret" not in text
    assert payload["api_status"] == "ok"
    assert set(payload) == {
        "api_status", "key_valid", "authorized", "user_id", "username", "is_admin",
        "permissions", "permission_errors", "bot_ip", "agent_count",
        "plan_notifications_enabled",
    }


def test_predict_jobs_are_scoped_per_user(monkeypatch):
    """A poll can only ever see the caller's own analysis job."""
    monkeypatch.setattr(m, "_validate_init_data", lambda raw: 11)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    with m._PREDICT_JOBS_LOCK:
        m._PREDICT_JOBS.clear()
        m._PREDICT_JOBS[11] = {"state": "running", "symbol": "BTCUSDT"}
        m._PREDICT_JOBS[99] = {"state": "done", "symbol": "ETHUSDT", "text": "other-user"}

    handler = m.Handler.__new__(m.Handler)
    handler.command = "GET"
    handler.path = "/api/predict/status"
    handler.headers = {}
    handler.wfile = _FakeSocket()
    handler.client_address = ("127.0.0.1", 1)
    handler.status = None
    handler.send_response = lambda status, message=None: setattr(handler, "status", status)
    handler.send_header = lambda *a, **k: None
    handler.end_headers = lambda: None
    handler.do_GET()

    payload = json.loads(handler.wfile.data.decode())
    assert payload["symbol"] == "BTCUSDT"
    with m._PREDICT_JOBS_LOCK:
        m._PREDICT_JOBS.clear()
