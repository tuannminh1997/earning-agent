"""The two numbers on the wallet card ("Số dư khả dụng" / "PNL hôm nay") are
polled every 3s by the Mini App, so the server-side caches that feed them must
never hand out a value older than 3s.

These tests pin that contract:

1. ``_BALANCE_CACHE_TTL`` (balance) is <= 3s, and the cache really re-reads once
   that window has passed.
2. ``_AGENT_NEED_TTL`` (cross-agent capital need, which can cost one signed
   positionRisk call) is <= 3s, with the same expiry behaviour.
3. The narrow ``/api/market`` variant used by that poll carries only the wallet
   numbers — the heavy payload that feeds the rest of the page is untouched.
"""

import pytest

from api import readers
from api import server as m
from core import analyze

MAX_AGE = 3.0


class _Clock:
    """Controllable stand-in for ``time.monotonic`` (no real sleeping)."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(readers.time, "monotonic", clock)
    return clock


def test_balance_cache_ttl_is_three_seconds():
    assert readers._BALANCE_CACHE_TTL <= MAX_AGE, (
        "số dư khả dụng poll 3s: cache cũ hơn 3s là quá cũ")


def test_agent_need_cache_ttl_is_three_seconds():
    assert readers._AGENT_NEED_TTL <= MAX_AGE, (
        "khóa ví theo agent cũng phải tươi trong 3s")


def test_balance_cache_expires_within_three_seconds(monkeypatch, clock):
    reads = []

    def fake_read(user_id, market):
        reads.append((user_id, market))
        return 100.0 + len(reads), "test"

    monkeypatch.setattr(m, "_BALANCE_CACHE", {})
    monkeypatch.setattr(m, "_read_balance", fake_read)

    assert readers._read_balance_cached(9, "futures") == (101.0, "test")
    assert len(reads) == 1

    # Still inside the window: the second poll reuses the cached value.
    clock.now += 2.9
    assert readers._read_balance_cached(9, "futures") == (101.0, "test")
    assert len(reads) == 1

    # 3s after the read the cached value is too old: the wallet is read again.
    clock.now += 0.1
    assert readers._read_balance_cached(9, "futures") == (102.0, "test")
    assert len(reads) == 2


def test_agent_need_cache_expires_within_three_seconds(monkeypatch, clock):
    calls = []

    def fake_capital_needs(user_id, market, symbols):
        calls.append(list(symbols))
        return 10.0 * len(calls), [], []

    monkeypatch.setattr(readers, "_AGENT_NEED_CACHE", {})
    monkeypatch.setattr(analyze, "capital_needs", fake_capital_needs)
    agents = [{"state": "Đang quét", "symbol": "BTCUSDT"}]

    assert readers._agent_session_need(agents, "futures", 9) == 10.0
    assert len(calls) == 1

    clock.now += 2.9
    assert readers._agent_session_need(agents, "futures", 9) == 10.0
    assert len(calls) == 1, "trong 3s thì dùng lại tổng đã tính"

    clock.now += 0.1
    assert readers._agent_session_need(agents, "futures", 9) == 20.0
    assert len(calls) == 2


def test_light_market_payload_is_only_the_two_wallet_numbers(monkeypatch):
    """The 3s poll must not pay for agent rows, the PNL series or the guard alert."""
    monkeypatch.setattr(m, "_read_balance_cached", lambda uid, market: (500.0, "test"))
    monkeypatch.setattr(
        m, "_read_pnl_detail",
        lambda uid, market, balance=None: {"today": {"pnl": 12.5}},
    )

    payload = m._safe_market_portfolio(9, "futures")

    assert payload["market"] == "futures"
    assert payload["balance"] == 500.0
    assert payload["balance_note"] == "test"
    assert payload["pnl_today"] == 12.5
    assert "balance_updated_at" in payload
    # Nothing heavy rides along.
    assert set(payload) == {
        "market", "balance", "balance_updated_at", "balance_note", "pnl_today"}
