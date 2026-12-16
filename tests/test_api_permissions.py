"""Live API-permission gating: Settings labels, market pause, engine preflight."""

import math
from unittest.mock import patch

import pytest

from core import analyze
from execution import executor as ex
from credentials import key_store
from api import server as m

FEE_RATE = 0.001     # taker fee the wallet demand carries (R3)
STEP = 0.01          # quote quantum the suite pins for the exchange filters (R3)


def _demand(required):
    """R3 — wallet demand for an UNCOVERED requirement: fee buffer + round UP."""
    if required <= 0:
        return 0.0
    # `round(..., 10)` mirrors `executor._ceil_to_quantum` (float noise would otherwise
    # make 140 × 1.001 round to 140.14000000000001 instead of 140.14).
    return round(math.ceil(round(required * (1.0 + FEE_RATE) / STEP, 9)) * STEP, 10)


def test_no_key_means_no_permissions():
    with patch("credentials.key_store.get_api_keys", return_value=None):
        assert m._read_api_permissions(1) == {"futures": False, "spot": False}


def test_permissions_follow_can_trade():
    checked = {"futures": {"ok": True}, "spot": {"ok": False}}
    with patch("credentials.key_store.get_api_keys", return_value=("AK", "SK")), \
         patch("execution.executor.validate_api_credentials", return_value=checked):
        assert m._read_api_permissions(1) == {"futures": True, "spot": False}


def test_validator_error_means_no_permissions():
    with patch("credentials.key_store.get_api_keys", return_value=("AK", "SK")), \
         patch("execution.executor.validate_api_credentials", side_effect=RuntimeError("net")):
        assert m._read_api_permissions(1) == {"futures": False, "spot": False}


def _market(cfg, perms, balance=100.0):
    check = {
        "local": "ok",
        "key_valid": True,
        "permissions": perms,
        "errors": {"futures": "", "spot": ""},
    }
    with patch("core.analyze.get_auto_scan_market_settings", return_value=cfg), \
         patch("api.server._read_api_check", return_value=check), \
         patch("api.server._read_balance_cached",
               return_value=(balance, "test")), \
         patch("api.server._local_key_state", return_value="ok"):
        return m._safe_market_data(999999, "futures")


def test_balance_lock_is_per_agent():
    agents = [
        {"name": "ToTo", "qty": "5", "state": "Đang quét"},
        {"name": "LuLu", "qty": "1", "state": "Đang quét"},
        {"name": "Busy", "qty": "5", "state": "Lệnh chờ"},
        {"name": "Signal", "qty": "", "state": "Đang quét"},
    ]
    locked = m._apply_agent_balance_lock(agents, 2.0)
    # Short of budget → "On hold" (on strike), not "Resting" (user turned off).
    assert [agent["state"] for agent in locked] == [
        "Tạm khóa", "Đang quét", "Lệnh chờ", "Đang quét",
    ]
    assert m._apply_agent_balance_lock(agents, None) == agents


def test_agent_status_payload_carries_the_balance_lock():
    """The 3s poll must see On hold, without being written back to Scanning on the next tick.

    Balance is read once /5s and shared by both /api/market and
    /api/agent-status → the two payloads can never disagree about the wallet.
    """
    with patch("api.server._BALANCE_CACHE", {}), \
         patch("api.server._read_balance",
               return_value=(5.0, "test")) as read_balance, \
         patch("api.server._read_agent_plans",
               return_value=[{"name": "ToTo", "state": "Đang quét", "qty": "100"}]), \
         patch("api.server._read_last_price", return_value=None), \
         patch("core.analyze.get_auto_scan_market_settings", return_value={}):
        first = m._safe_agent_status(9, "futures", focus="ToTo")
        second = m._safe_agent_status(9, "futures", focus="ToTo")

    assert first["agents"][0]["state"] == "Tạm khóa"
    assert second["agents"][0]["state"] == "Tạm khóa", \
        "tick3s không được đánh thức agent thiếu ngân sách"
    assert read_balance.call_count == 1, "balance phải cache trong5s"


def test_market_without_permission_pauses_every_agent():
    cfg = {"enabled": 1, "symbol": "BTCUSDT", "qty": "10"}
    data = _market(cfg, {"futures": False, "spot": False})
    assert data["can_trade"] is False
    assert all(agent["state"] == "Nghỉ ngơi" for agent in data["agents"])


def test_market_with_permission_keeps_engine_states():
    cfg = {"enabled": 1, "symbol": "BTCUSDT", "qty": ""}
    data = _market(cfg, {"futures": True, "spot": True})
    assert data["can_trade"] is True
    states = {agent["symbol"]: agent["state"] for agent in data["agents"]}
    assert states["BTCUSDT"] == "Đang quét"


def test_preflight_blocks_market_without_permission(monkeypatch):
    monkeypatch.setattr(analyze, "_auto_scan_order_cfg",
                        lambda uid, market, symbol: {
                            "agent": "ToTo", "qty": "24", "leverage": 20,
                            "tp1_share": 0.8,
                        })
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "validate_api_credentials",
                        lambda keys, markets: {name: {"ok": False, "error": "no trade"} for name in markets})
    error = analyze._autoscan_balance_preflight(77, "futures", "ETHUSDT")
    assert error and "quyền giao dịch" in error


def test_preflight_runs_balance_check_when_permission_ok(monkeypatch):
    monkeypatch.setattr(analyze, "_auto_scan_order_cfg",
                        lambda uid, market, symbol: {
                            "agent": "ToTo", "qty": "24", "leverage": 20,
                            "tp1_share": 0.8,
                        })
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(ex, "validate_api_credentials",
                        lambda keys, markets: {name: {"ok": True, "can_trade": True} for name in markets})
    # The cross-agent reservation block now fails CLOSED: without these local
    # reads an unreachable DB would mask the required-balance assertion below.
    monkeypatch.setattr(analyze, "get_auto_scan_market_settings", lambda uid, market: {})
    monkeypatch.setattr(analyze, "_symbols_with_live_order", lambda uid, market, **kw: set())
    calls = []
    monkeypatch.setattr(ex, "verify_order_balance",
                        lambda *args, **kwargs: calls.append(args) or {"available": 999})
    assert analyze._autoscan_balance_preflight(77, "futures", "ETHUSDT") is None
    # Before each scan cycle, check against the Total required capital: 24 × max(1, 20 × 5%) = 24.0
    # plus the R3 taker-fee buffer, rounded UP to the symbol step (24.0 × 1.001 → 24.03).
    required = calls[0][4]
    assert required == pytest.approx(_demand(24 * max(1, 20 * 0.05)))
