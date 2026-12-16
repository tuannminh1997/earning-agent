"""Mini App write endpoints: strict bodies, and credentials only in headers.

Covers the shape contract of the two form-writing endpoints
(``/api/agent-settings`` and ``/api/market-agents``) and the rule that Telegram
``initData`` — a bearer credential — never travels in a URL.
"""

import inspect
import io
import json
import re

import pytest

from api import server as m


def test_agent_settings_rejects_unknown_fields():
    error, payload = m._save_agent_settings(9, {
        "market": "futures", "agent": "ToTo", "symbol": "BTC", "leverage": "20",
        "qty": "10", "tp1_percent": "80", "secret": "whatever",
    })

    assert payload is None
    assert error == "Dữ liệu gửi lên không hợp lệ."


@pytest.mark.parametrize("field,value", [
    ("symbol", ["BTC"]),
    ("symbol", {"coin": "BTC"}),
    ("qty", {"amount": 10}),
    ("leverage", [20]),
    ("tp1_percent", {"pct": 80}),
    ("mode", ["long"]),
    ("mode", True),
])
def test_agent_settings_rejects_non_scalar_fields(field, value):
    body = {
        "market": "spot", "agent": "MiMi", "symbol": "BTC", "qty": "10",
        "tp1_percent": "80",
    }
    body[field] = value

    error, payload = m._save_agent_settings(9, body)

    assert payload is None
    assert error == "Dữ liệu gửi lên không hợp lệ."


def test_agent_settings_still_rejects_an_unknown_market():
    error, payload = m._save_agent_settings(9, {"market": "margin", "agent": "ToTo"})

    assert payload is None
    assert error == "Market không hợp lệ."


def test_scalar_field_helper_treats_bool_as_invalid():
    assert m._non_scalar_fields({"qty": True}, ("qty",)) == ["qty"]
    assert m._non_scalar_fields({"qty": "10"}, ("qty",)) == []
    assert m._non_scalar_fields({"qty": 10}, ("qty",)) == []
    assert m._non_scalar_fields({}, ("qty",)) == []


def test_unknown_fields_lists_every_extra_key():
    assert m._unknown_fields({"a": 1, "b": 2}, frozenset({"a"})) == ["b"]


# ─── B2: no credential in a URL, ever ──────────────────────────────────────


_SAFE_GET_QUERY_FIELDS = {
    "market", "focus", "symbol", "exchange_symbol", "direction", "plan_id", "light",
    # /api/capital-preview selectors: which agent, which candidate size/mode (never a credential).
    "agent", "qty", "leverage", "mode",
}


def test_get_handlers_only_read_non_secret_query_parameters():
    """initData travels in the header; GET queries carry selectors only."""
    source = inspect.getsource(m.Handler._api_get)
    used = set(re.findall(r'query\.get\("([^"]+)"\)', source))
    assert used <= _SAFE_GET_QUERY_FIELDS, f"unexpected GET parameter(s): {used}"


def test_init_data_is_read_from_the_header_only():
    source = inspect.getsource(m.Handler)
    assert 'self.headers.get("X-Telegram-Init-Data", "")' in source
    # Nothing may parse a credential out of self.path.
    assert not re.search(r'parse_qs\([^)]*\)[^\n]*init[_ ]?data', source, re.IGNORECASE)
    assert not re.search(r'urlparse\(self\.path\)[^\n]*hash', source)


def test_every_api_route_validates_init_data(monkeypatch):
    """Both verbs must reject an unsigned request before doing any work."""
    for method in ("do_GET", "do_POST"):
        handler = m.Handler.__new__(m.Handler)
        handler.command = "GET" if method == "do_GET" else "POST"
        handler.path = "/api/market?market=futures" if method == "do_GET" else "/api/key"
        handler.headers = {"Content-Length": "2"}
        handler.rfile = io.BytesIO(b"{}")
        handler.wfile = type("W", (), {"data": b"", "write": lambda self, b: None})()
        handler.client_address = ("127.0.0.1", 1)
        handler.status = None
        handler.send_response = lambda status, message=None, h=handler: setattr(h, "status", status)
        handler.send_header = lambda *a, **k: None
        handler.end_headers = lambda: None
        sent = {}
        handler._send = lambda status, payload, *a, **k: sent.update(
            status=status, payload=payload)
        monkeypatch.setattr(m, "_validate_init_data", lambda raw: None)

        getattr(handler, method)()

        assert sent["status"] == 401, method
        assert "session" in sent["payload"]["error"]


def test_origin_check_rejects_a_foreign_origin(monkeypatch):
    monkeypatch.setenv("MINIAPP_ALLOWED_ORIGINS", "https://app.example")
    handler = type("H", (), {})()
    handler.headers = {"Origin": "https://evil.example"}
    assert m._origin_allowed(handler) is False
    handler.headers = {"Origin": "https://app.example"}
    assert m._origin_allowed(handler) is True
    # Same-origin fetches and the WebView may omit Origin entirely.
    handler.headers = {}
    assert m._origin_allowed(handler) is True


def test_json_safe_strips_nan_and_infinity():
    assert m._json_safe({"a": float("nan"), "b": [float("inf"), 1.5]}) == {
        "a": None, "b": [None, 1.5]}
