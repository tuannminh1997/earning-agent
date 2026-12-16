"""Wallet shrinking / topping up again: the card must go On hold and then return to Scanning by itself, never get stuck.

Three guarantees covered here:

1. Withdraw → the card rests on "On hold"; deposit → it scans again on its own
   (both /api/market and the 3s /api/agent-status poll), no manual toggle.
2. A wallet / config read that blows up must never kill the payload: the Mini App
   keeps the last painted card on a failed refresh, so a 500 would freeze the
   agent forever (e.g. "On hold" after the user already deposited).
3. GET /api/* always answers JSON — a dead socket looks like a network error to
   the Mini App and freezes every card with it.
"""

import io
import json
import sqlite3

import pytest

from api import readers
from api import server as m
from core import analyze
from credentials import auth
from execution import executor as binance_executor


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "wallet_resilience.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(auth, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    return path


def _wire(monkeypatch, balance_box):
    """One configured Futures agent (100 USDT @ x20 → 140 required) + a live wallet."""
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 20, 0.8)
    monkeypatch.setattr(
        analyze, "get_auto_scan_market_settings",
        lambda uid, market: {"enabled": 1, "user_enabled": 1, "symbol": "BTCUSDT"})
    monkeypatch.setattr(m, "_read_api_check", lambda uid: {
        "local": "ok", "key_valid": True,
        "permissions": {"futures": True, "spot": True},
        "errors": {"futures": "", "spot": ""}})
    monkeypatch.setattr(m, "_local_key_state", lambda uid: "ok")
    monkeypatch.setattr(m, "_BALANCE_CACHE", {})
    monkeypatch.setattr(readers, "_AGENT_NEED_CACHE", {})
    monkeypatch.setattr(m, "_read_balance",
                        lambda uid, market: (balance_box[0], "test"))
    monkeypatch.setattr(m, "_read_last_price", lambda *a: None)


def _poll_state():
    payload = m._safe_agent_status(9, "futures", focus="ToTo")
    return next(a for a in payload["agents"] if a["name"] == "ToTo")["state"]


def _market_states():
    payload = m._safe_market_data(9, "futures")
    return [a["state"] for a in payload["agents"] if a["has_config"]]


def test_withdraw_locks_the_card_and_deposit_wakes_it_without_a_toggle(db, monkeypatch):
    box = [500.0]
    _wire(monkeypatch, box)
    assert _poll_state() == "Đang quét", "ví500 đủ cho 140 → đang quét"

    # ── Withdraw: the wallet can no longer fund one scan ──
    m._BALANCE_CACHE.clear()
    reader_need_cache = readers._AGENT_NEED_CACHE
    reader_need_cache.clear()
    box[0] = 50.0
    assert _poll_state() == "Tạm khóa"
    assert _market_states() == ["Tạm khóa"], "/api/market phải nói cùng một trạng thái"

    # ── Deposit again: both payloads wake the agent on their own ──
    m._BALANCE_CACHE.clear()
    reader_need_cache.clear()
    box[0] = 500.0
    assert _poll_state() == "Đang quét", "nạp lại tiền là agent quét lại, không cần bật tay"
    assert _market_states() == ["Đang quét"]


def test_balance_crash_keeps_both_payloads_alive(db, monkeypatch, capsys):
    box = [500.0]
    _wire(monkeypatch, box)

    def boom(uid, market):
        raise RuntimeError("binance hiccup")

    monkeypatch.setattr(m, "_read_balance", boom)
    m._BALANCE_CACHE.clear()

    poll = m._safe_agent_status(9, "futures", focus="ToTo")
    assert [a["name"] for a in poll["agents"]][:1] == ["ToTo"]
    # Unknown wallet → no lock (fail-open for display only; the engine preflight
    # is still authoritative) instead of an exception that freezes the cards.
    assert _poll_state() != "Tạm khóa"
    market = m._safe_market_data(9, "futures")
    assert market["balance"] is None
    assert market["balance_note"] == "Không tải được số dư lúc này"
    assert "[MINIAPP] balance read crashed" in capsys.readouterr().out

    # A dead exchange is not hammered: the failure is cached for the same TTL.
    calls = {"n": 0}

    def counted(uid, market_):
        calls["n"] += 1
        raise RuntimeError("still down")

    monkeypatch.setattr(m, "_read_balance", counted)
    m._BALANCE_CACHE.clear()
    m._safe_agent_status(9, "futures", focus="ToTo")
    m._safe_agent_status(9, "futures", focus="ToTo")
    assert calls["n"] == 1


def test_balance_crash_does_not_leave_a_deposited_agent_locked(db, monkeypatch):
    """Wallet read fails after funds were deposited: the card must not get stuck on On hold."""
    box = [50.0]
    _wire(monkeypatch, box)
    assert _poll_state() == "Tạm khóa"

    def boom(uid, market):
        raise RuntimeError("binance hiccup")

    monkeypatch.setattr(m, "_read_balance", boom)
    m._BALANCE_CACHE.clear()
    assert _poll_state() == "Đang quét", (
        "không đọc được ví thì không được giữ lệnh khóa cũ — payload vẫn phải trả về")


def test_one_broken_agent_row_does_not_blank_the_other_cards(db, monkeypatch):
    agents = [
        {"name": "ToTo", "symbol": "BTCUSDT", "state": "Đang quét",
         "qty": "100", "leverage": 20},
        {"name": "BoBo", "symbol": "ETHUSDT", "state": "Đang quét",
         "qty": "100", "leverage": 20},
    ]
    real_required = binance_executor.required_balance_usdt

    def half_broken(qty, leverage, market):
        if float(qty) == 100 and str(market) == "futures" and half_broken.calls == 0:
            half_broken.calls += 1
            raise ValueError("bad leverage row")
        return real_required(qty, leverage, market)

    half_broken.calls = 0
    monkeypatch.setattr(binance_executor, "required_balance_usdt", half_broken)
    # No DB → no cross-agent total, so each card is judged on its own need (140).
    locked = readers._apply_agent_balance_lock(agents, 100.0, "futures")
    assert [a["state"] for a in locked] == ["Đang quét", "Tạm khóa"], (
        "row lỗi được bỏ qua, row còn lại vẫn bị khóa đúng")


# ─── GET /api/* must answer JSON, never drop the connection ────────────────


class _FakeSocket:
    def __init__(self):
        self.data = b""

    def write(self, chunk):
        self.data += chunk


def _get_handler(path):
    handler = m.Handler.__new__(m.Handler)
    handler.command = "GET"
    handler.path = path
    handler.headers = {}
    handler.client_address = ("127.0.0.1", 12345)
    handler.wfile = _FakeSocket()
    handler.status = None
    handler.send_response = lambda status, message=None: setattr(handler, "status", status)
    handler.send_header = lambda *a, **k: None
    handler.end_headers = lambda: None
    return handler


def _drive_get(monkeypatch, path):
    monkeypatch.setattr(m, "_validate_init_data", lambda raw: 9)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    handler = _get_handler(path)
    handler.do_GET()
    body = handler.wfile.data.decode()
    return handler.status, (json.loads(body) if body else None)


def test_get_api_answers_a_json_500_instead_of_dropping_the_socket(monkeypatch):
    def boom(user_id, market):
        raise RuntimeError("db is locked")

    monkeypatch.setattr(m, "_safe_market_data", boom)
    status, payload = _drive_get(monkeypatch, "/api/market?market=futures")

    assert status == 500
    assert payload == {"error": "Máy chủ gặp sự cố, vui lòng thử lại sau."}


def test_get_api_still_answers_200_on_the_happy_path(monkeypatch):
    monkeypatch.setattr(m, "_safe_market_data", lambda uid, market: {"market": market})
    status, payload = _drive_get(monkeypatch, "/api/market?market=futures")

    assert status == 200
    assert payload == {"market": "futures"}


def test_light_market_variant_answers_only_the_wallet_numbers(monkeypatch):
    """/api/market?light=1 is the 3s wallet-card poll: narrow, never the full page."""
    monkeypatch.setattr(m, "_safe_market_portfolio",
                        lambda uid, market: {"market": market, "balance": 500.0})
    monkeypatch.setattr(m, "_safe_market_data",
                        lambda uid, market: {"market": market, "agents": [], "pnl_series": []})

    status, payload = _drive_get(monkeypatch, "/api/market?market=futures&light=1")
    assert status == 200
    assert payload == {"market": "futures", "balance": 500.0}

    # Without the flag the Mini App still gets the full (60s) payload.
    status, payload = _drive_get(monkeypatch, "/api/market?market=futures")
    assert status == 200
    assert "agents" in payload
