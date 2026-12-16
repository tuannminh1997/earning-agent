"""Mini App admin user management: Telegram existence check + whitelist storage."""

import inspect
import re
import sqlite3
from unittest.mock import patch

import pytest

from core import analyze
from credentials import auth
from api import server as m


def test_removing_whitelist_resets_config_to_never_added(monkeypatch, tmp_path):
    db = str(tmp_path / "remove_user.db")
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    auth.init_auth_db()
    auth.add_whitelist_user(7, "alice")
    analyze.set_auto_scan_market_enabled(
        7, 99, "futures", True, "BTCUSDT", qty="20", leverage=10, tp1_share=0.8)
    analyze.set_miniapp_agent_settings(
        7, "futures", "ToTo", "BTCUSDT", "20", 10, 0.8)
    auth.set_plan_notifications_enabled(7, True)
    analyze._record_auto_scan_signal(
        7, 99, "BTCUSDT", "futures", "SHORT", 80, 1, "futu-7-1",
        order_status="placed")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO plan_close_notifications "
            "(user_id, chat_id, signal_id, payload, created_at) "
            "VALUES (7, 99, 1, '{}', '2026-11-07T00:00:00+00:00')")
        conn.commit()
    assert analyze.get_auto_scan_market_settings(7, "futures")["enabled"] is True

    auth.remove_whitelist_user(7)

    assert auth.is_user_whitelisted(7) is False
    assert analyze.get_auto_scan_market_settings(7, "futures") is None
    assert analyze.get_auto_scan_market_settings(7, "spot") is None
    assert analyze.read_miniapp_agent_configs(7, "futures") == {}
    assert auth.get_plan_notifications_enabled(7) is False
    sessions = analyze.list_auto_scan_sessions(7, "futures")
    assert sessions and sessions[0]["status"] == "closed"
    assert all(user["user_id"] != 7 for user in analyze.get_auto_scan_enabled_users())
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM plan_close_notifications WHERE user_id=7"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM auto_scan_signals WHERE user_id=7"
        ).fetchone()[0] == 1


def test_whitelist_rebuild_keeps_usernames_and_new_default(monkeypatch, tmp_path):
    db = str(tmp_path / "legacy_auth.db")
    monkeypatch.setattr(auth, "DB_PATH", db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE whitelist (user_id INTEGER PRIMARY KEY, "
            "daily_limit INTEGER NOT NULL DEFAULT 5, "
            "used_today INTEGER NOT NULL DEFAULT 0, "
            "last_reset_date TEXT NOT NULL DEFAULT '', "
            "username TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO whitelist (user_id, username) VALUES (7, 'alice')")
        conn.commit()
    auth.init_auth_db()
    auth.add_whitelist_user(8, "bob")
    assert auth.get_whitelist_username(7) == "alice"
    assert auth.get_user_usage(8)[0] == auth.DEFAULT_DAILY_LIMIT
    assert auth.list_whitelist_users() == [
        {"user_id": 7, "username": "alice"},
        {"user_id": 8, "username": "bob"},
    ]


def test_add_rejects_non_numeric_id():
    with patch("api.server._tg_get_chat") as chat, \
         patch("api.server.add_whitelist_user") as add:
        error, user = m._admin_add_user("abc")
    assert error == "User ID không tồn tại"
    assert user is None
    chat.assert_not_called()
    add.assert_not_called()


def test_add_rejects_unknown_telegram_id():
    with patch("api.server._tg_get_chat", return_value=None), \
         patch("api.server.add_whitelist_user") as add:
        error, user = m._admin_add_user("123456")
    assert error == "User ID không tồn tại"
    assert user is None
    add.assert_not_called()


def test_add_stores_username_from_telegram():
    with patch("api.server._tg_get_chat", return_value={"username": "alice", "first_name": "Alice"}), \
         patch("api.server.add_whitelist_user") as add:
        error, user = m._admin_add_user("555")
    assert error is None
    assert user == {"user_id": 555, "username": "alice"}
    add.assert_called_once_with(555, "alice")


def test_add_falls_back_to_first_name_when_no_username():
    with patch("api.server._tg_get_chat", return_value={"username": None, "first_name": "Bob"}), \
         patch("api.server.add_whitelist_user") as add:
        error, user = m._admin_add_user("556")
    assert error is None
    assert user == {"user_id": 556, "username": "Bob"}
    add.assert_called_once_with(556, "Bob")


def test_settings_payload_hides_bot_ip_from_unactivated_user(monkeypatch):
    monkeypatch.setattr(m, "_read_api_check", lambda uid: {
        "key_valid": False,
        "permissions": {"futures": False, "spot": False},
        "errors": [],
    })
    monkeypatch.setattr(m, "_api_status_live", lambda *args, **kwargs: "missing")
    monkeypatch.setattr(m, "_is_authorized", lambda uid: False)
    monkeypatch.setattr(m, "get_whitelist_username", lambda uid: "")
    monkeypatch.setattr(m, "is_admin", lambda uid: False)
    payload = m._settings_payload(7)
    assert payload["authorized"] is False
    assert payload["bot_ip"] is None


def test_add_rejects_zero_and_negative_ids():
    with patch("api.server._tg_get_chat") as chat, \
         patch("api.server.add_whitelist_user") as add:
        assert m._admin_add_user("0")[0] == "User ID không tồn tại"
        assert m._admin_add_user("-100123")[0] == "User ID không tồn tại"
    chat.assert_not_called()
    add.assert_not_called()


def test_json_safe_replaces_nan_and_infinity():
    assert m._json_safe(float("nan")) is None
    assert m._json_safe(float("inf")) is None
    assert m._json_safe({"a": [1.0, float("-inf")], "b": "ok"}) == {
        "a": [1.0, None], "b": "ok",
    }


def test_delete_calls_whitelist_removal():
    with patch("api.server.remove_whitelist_user") as remove:
        m._admin_delete_user("555")
    remove.assert_called_once_with(555)


def test_delete_ignores_garbage_id():
    with patch("api.server.remove_whitelist_user") as remove:
        m._admin_delete_user("not-a-number")
    remove.assert_not_called()


def test_resolve_username_uses_stored_value_without_network():
    with patch("api.server._tg_get_chat") as chat:
        assert m._resolve_username(7, "stored") == "stored"
    chat.assert_not_called()


def test_resolve_username_fetches_and_persists_when_missing():
    with patch("api.server._tg_get_chat", return_value={"username": "neo", "first_name": "Neo"}), \
         patch("api.server.is_user_whitelisted", return_value=True), \
         patch("api.server.add_whitelist_user") as add:
        assert m._resolve_username(7, "") == "neo"
    add.assert_called_once_with(7, "neo")


def test_resolve_username_display_only_after_user_was_removed():
    """A removed user gets their name shown but is never re-inserted."""
    with patch("api.server._tg_get_chat", return_value={"username": "neo", "first_name": "Neo"}), \
         patch("api.server.is_user_whitelisted", return_value=False), \
         patch("api.server.add_whitelist_user") as add:
        assert m._resolve_username(7, "") == "neo"
    add.assert_not_called()


def test_settings_payload_includes_static_bot_ip(monkeypatch):
    monkeypatch.setattr(m, "_read_api_check", lambda uid: {
        "key_valid": True,
        "permissions": {"futures": True, "spot": False},
        "errors": [],
    })
    monkeypatch.setattr(m, "_api_status_live", lambda *args, **kwargs: "ok")
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    monkeypatch.setattr(m, "get_whitelist_username", lambda uid: "alice")
    monkeypatch.setattr(m, "is_admin", lambda uid: False)
    payload = m._settings_payload(7)
    assert payload["authorized"] is True
    assert payload["bot_ip"] == m.BOT_STATIC_IP == "174.138.24.111"


def test_admin_is_authorized_even_without_whitelist_row():
    with patch("api.server.is_admin", return_value=True), \
         patch("api.server.is_user_whitelisted", return_value=False):
        assert m._is_authorized(5920124635) is True


def test_regular_user_requires_whitelist_row():
    with patch("api.server.is_admin", return_value=False), \
         patch("api.server.is_user_whitelisted", return_value=False):
        assert m._is_authorized(1) is False


def test_whitelisted_user_is_authorized():
    with patch("api.server.is_admin", return_value=False), \
         patch("api.server.is_user_whitelisted", return_value=True):
        assert m._is_authorized(1) is True


def test_resolve_username_stays_empty_when_telegram_unknown():
    with patch("api.server._tg_get_chat", return_value=None), \
         patch("api.server.add_whitelist_user") as add:
        assert m._resolve_username(7, "") == ""
    add.assert_not_called()


def test_get_chat_returns_none_when_telegram_rejects():
    class Response:
        def json(self):
            return {"ok": False, "description": "chat not found"}

    with patch("api.server.BOT_TOKEN", "123:TEST"), \
         patch("requests.get", return_value=Response()):
        assert m._tg_get_chat(7) is None


def test_get_chat_returns_chat_result():
    class Response:
        def json(self):
            return {"ok": True, "result": {"id": 7, "username": "neo"}}

    with patch("api.server.BOT_TOKEN", "123:TEST"), \
         patch("requests.get", return_value=Response()) as get:
        assert m._tg_get_chat(7) == {"id": 7, "username": "neo"}
        assert get.call_args.kwargs["params"] == {"chat_id": 7}


def test_whitelist_username_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "DB_PATH", str(tmp_path / "wl.db"))
    monkeypatch.setattr(analyze, "DB_PATH", str(tmp_path / "wl.db"))
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    auth.init_auth_db()
    auth.add_whitelist_user(1001, "tester")
    assert auth.list_whitelist_users() == [{"user_id": 1001, "username": "tester"}]
    # Re-adding refreshes the stored username instead of keeping a stale one.
    auth.add_whitelist_user(1001, "tester2")
    assert auth.list_whitelist_users() == [{"user_id": 1001, "username": "tester2"}]
    # Legacy callers (no username) keep working without wiping the old value.
    auth.add_whitelist_user(1001)
    assert auth.list_whitelist_users() == [{"user_id": 1001, "username": "tester2"}]
    auth.remove_whitelist_user(1001)
    assert auth.list_whitelist_users() == []


def _agent_count_db(monkeypatch, tmp_path):
    db = str(tmp_path / "agent_count.db")
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    return db


def test_agent_count_defaults_to_all_agents(monkeypatch, tmp_path):
    _agent_count_db(monkeypatch, tmp_path)
    assert analyze.get_agent_count() == analyze.MINIAPP_AGENT_COUNT_MAX == 5


def test_agent_count_roundtrip(monkeypatch, tmp_path):
    _agent_count_db(monkeypatch, tmp_path)
    assert analyze.set_agent_count(3) == 3
    assert analyze.get_agent_count() == 3


def test_agent_count_rejects_out_of_range(monkeypatch, tmp_path):
    _agent_count_db(monkeypatch, tmp_path)
    for bad in (0, 6, -1, "abc", None, "12.5"):
        with pytest.raises(ValueError, match="Số lượng agent"):
            analyze.set_agent_count(bad)
    assert analyze.get_agent_count() == 5


def test_settings_payload_reports_agent_count(monkeypatch):
    monkeypatch.setattr(m, "_read_api_check", lambda uid: {
        "key_valid": False,
        "permissions": {"futures": False, "spot": False},
        "errors": [],
    })
    monkeypatch.setattr(m, "_api_status_live", lambda *args, **kwargs: "missing")
    monkeypatch.setattr(m, "_is_authorized", lambda uid: False)
    monkeypatch.setattr(m, "get_whitelist_username", lambda uid: "")
    monkeypatch.setattr(m, "is_admin", lambda uid: False)
    monkeypatch.setattr(m, "get_plan_notifications_enabled", lambda uid: False)
    monkeypatch.setattr(analyze, "get_agent_count", lambda: 3)
    payload = m._settings_payload(7)
    assert payload["agent_count"] == 3
    assert payload["is_admin"] is False


# ─── Admin gate coverage, derived from the source ─────────────────────────
# The gate is a hand-maintained set literal in Handler.do_POST, so a route can
# silently fall out of it (that is exactly what happened when /api/sleep-settings
# — a route that never had a handler — was dropped from both the allowlist and
# the gate: nothing in the test suite noticed a real route going missing either).
# These tests read do_POST itself: the routes are DISCOVERED from the branches
# that call an admin-only primitive, then compared against the gate literal, so
# a new admin endpoint cannot ship without being gated.

_ADMIN_PRIMITIVES = frozenset({
    "_admin_add_user",            # whitelist insert (other users' data)
    "_admin_delete_user",         # whitelist delete (other users' data)
    "set_agent_count",            # global agent roster for every user
    "_reset_locked_agent_configs",  # rewrites every user's locked configs
})

_PATH_RE = re.compile(r'"(/api/[^"]+)"')
_BRANCH_RE = re.compile(r'^\s*if parsed\.path == "(/api/[^"]+)":\s*$', re.MULTILINE)


def _do_post_source() -> str:
    return inspect.getsource(m.Handler.do_POST)


def _post_allowlist(source: str) -> set[str]:
    """Every path the router accepts (the `parsed.path not in {...}` set)."""
    line = next(
        line for line in source.splitlines() if "parsed.path not in" in line)
    return set(_PATH_RE.findall(line))


def _post_gate(source: str) -> tuple[set[str], int]:
    """The is_admin set literal and its line index inside do_POST."""
    for index, line in enumerate(source.splitlines()):
        if "is_admin" in line and "parsed.path in" in line:
            return set(_PATH_RE.findall(line)), index
    raise AssertionError("do_POST has no is_admin gate over a path set")


def _post_branches(source: str) -> dict[str, tuple[int, str]]:
    """path -> (line index of its branch, source of that branch)."""
    matches = list(_BRANCH_RE.finditer(source))
    branches: dict[str, tuple[int, str]] = {}
    for position, match in enumerate(matches):
        end = matches[position + 1].start() if position + 1 < len(matches) else len(source)
        branches[match.group(1)] = (
            source[:match.start()].count("\n"), source[match.end():end])
    return branches


def _admin_only_post_routes(source: str) -> set[str]:
    """Routes whose handler touches global / other-users state."""
    return {
        path for path, (_, body) in _post_branches(source).items()
        if any(primitive in body for primitive in _ADMIN_PRIMITIVES)
    }


def test_agent_count_endpoint_requires_admin(monkeypatch):
    """The admin gate covers /api/agent-count alongside the other admin routes."""
    source = _do_post_source()
    admin_routes = _admin_only_post_routes(source)

    assert admin_routes == {"/api/users", "/api/users/delete", "/api/agent-count"}
    gate_paths, gate_line = _post_gate(source)
    missing = admin_routes - gate_paths
    assert not missing, f"admin routes missing from the is_admin gate: {sorted(missing)}"

    # The gate must run BEFORE the branch that does the write.
    branches = _post_branches(source)
    for path in sorted(admin_routes):
        assert path in branches, f"{path} is gated but has no branch in do_POST"
        assert branches[path][0] > gate_line, f"{path} is handled before the gate"


def test_every_gated_post_route_exists():
    """A path in the gate with no handler is dead security config (the old
    /api/sleep-settings entry): it hides the fact that a real route is gone."""
    source = _do_post_source()
    allowlist = _post_allowlist(source)
    gate_paths, _ = _post_gate(source)
    branches = set(_post_branches(source))

    assert gate_paths, "the admin gate is empty"
    assert gate_paths <= allowlist, (
        f"gated paths the router rejects: {sorted(gate_paths - allowlist)}")
    assert gate_paths <= branches, (
        f"gated paths with no handler: {sorted(gate_paths - branches)}")
    # /api/market-agents is the documented fall-through branch, not a gated one.
    assert "/api/market-agents" not in gate_paths


def test_sleep_settings_endpoint_is_fully_removed():
    """The sleep editor was removed: the endpoint must be gone, not half-gated.

    It never had a handler — it was only advertised in the allowlist and the
    admin gate, so it fell through to the agent router. It must 404 now
    (test_miniapp_key_secrecy asserts the 404 response itself).
    """
    source = _do_post_source()
    assert "/api/sleep-settings" not in _post_allowlist(source)
    assert "/api/sleep-settings" not in _post_gate(source)[0]
    assert "/api/sleep-settings" not in _post_branches(source)
    assert "sleep-settings" not in inspect.getsource(m)


def test_get_users_endpoint_requires_admin():
    """GET /api/users is admin-only too (checked inline in the GET router)."""
    source = inspect.getsource(m.Handler._api_get)
    branch = _post_branches(source).get("/api/users")
    assert branch is not None, "GET /api/users is no longer routed"
    _, body = branch
    assert "is_admin(user_id)" in body
    assert "list_whitelist_users()" in body
    # The is_admin check must come first, before the whitelist is read.
    assert body.index("is_admin(user_id)") < body.index("list_whitelist_users()")

