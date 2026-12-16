"""Tests for the live agent enable gates (`_agent_enable_block_reason`,
`_agent_enable_capital_block`, and `set_auto_scan_market_enabled`).

`tests/conftest.py` disables `_ENABLE_CHECKS` by default for unrelated suites;
every test in this module turns `_ENABLE_CHECKS = True` back on and exercises
each fail-closed gate branch.
"""

import sqlite3
import pytest

from core import analyze
from credentials import key_store
from execution import executor as binance_executor


@pytest.fixture
def enable_db(monkeypatch, tmp_path):
    db = str(tmp_path / "enable_checks.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    analyze.init_auto_scan_db()
    return db


def test_enable_blocked_when_api_key_missing(enable_db, monkeypatch):
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: None)

    result = analyze.set_auto_scan_market_enabled(
        7, 7, "futures", True, "BTCUSDT", qty="20", leverage=20
    )

    assert result["enabled"] is False
    assert result["enable_blocked"] is True
    assert "Chưa kết nối API key" in result["error"]


def test_enable_blocked_when_api_key_broken(enable_db, monkeypatch):
    def broken_key(uid):
        raise key_store.KeyError_("Không giải mã được API key.")

    monkeypatch.setattr(key_store, "get_api_keys", broken_key)

    reason = analyze._agent_enable_block_reason(7, "futures", "BTCUSDT")

    assert reason == "Không giải mã được API key."


def test_enable_blocked_when_market_permission_disabled(enable_db, monkeypatch):
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(
        binance_executor,
        "validate_api_credentials",
        lambda keys, markets: {"futures": {"ok": False, "key_valid": True}},
    )

    result = analyze.set_auto_scan_market_enabled(
        7, 7, "futures", True, "BTCUSDT", qty="20", leverage=20
    )

    assert result["enabled"] is False
    assert result["enable_blocked"] is True
    assert "chưa bật quyền giao dịch FUTURES" in result["error"]


def test_enable_blocked_when_futures_symbol_is_cross_margin(enable_db, monkeypatch):
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(
        binance_executor,
        "validate_api_credentials",
        lambda keys, markets: {"futures": {"ok": True, "key_valid": True}},
    )
    monkeypatch.setattr(
        binance_executor,
        "get_futures_margin_type",
        lambda keys, sym: "cross",
    )

    result = analyze.set_auto_scan_market_enabled(
        7, 7, "futures", True, "BTCUSDT", qty="20", leverage=20
    )

    assert result["enabled"] is False
    assert result["enable_blocked"] is True
    assert "ISOLATED" in result["error"]


def test_enable_blocked_when_leverage_zero_explicitly_passed(enable_db):
    result = analyze.set_auto_scan_market_enabled(
        7, 7, "futures", True, "BTCUSDT", qty="20", leverage=0
    )

    assert result["enabled"] is False
    assert result["leverage_invalid"] is True


def test_enable_succeeds_when_isolated_and_wallet_funded(enable_db, monkeypatch):
    analyze.set_miniapp_agent_settings(7, "futures", "ToTo", "BTCUSDT", "50", 20, 1.0)
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(
        binance_executor,
        "validate_api_credentials",
        lambda keys, markets: {"futures": {"ok": True, "key_valid": True}},
    )
    monkeypatch.setattr(
        binance_executor,
        "get_futures_margin_type",
        lambda keys, sym: "isolated",
    )
    monkeypatch.setattr(
        binance_executor,
        "verify_order_balance",
        lambda *a, **k: {"available": 500.0},
    )
    monkeypatch.setattr(
        binance_executor,
        "required_with_fee",
        lambda uid, mkt, sym, req, keys=None: req,
    )
    monkeypatch.setattr(
        binance_executor,
        "futures_position_holdings",
        lambda keys: {},
    )
    monkeypatch.setattr(
        analyze,
        "get_auto_scan_glm_quota_state",
        lambda *a, **k: {"allowed": True},
    )

    result = analyze.set_auto_scan_market_enabled(
        7, 7, "futures", True, "BTCUSDT", qty="50", leverage=20
    )

    assert result.get("error") is None
    assert result["enabled"] is True
    with sqlite3.connect(enable_db) as conn:
        enabled = conn.execute(
            "SELECT enabled FROM auto_scan_market_settings WHERE user_id=7 AND market='futures'"
        ).fetchone()[0]
    assert enabled == 1
