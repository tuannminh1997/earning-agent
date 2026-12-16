"""Regression: Futures margin top-up calls _detect_hedge with the CORRECT api_key + secret.

Previously analyze._futures_topup_isolated_margin called
`executor._detect_hedge(FUTURES_API_BASE, keys)` — missing `secret` → TypeError
every10 seconds in the journal (`[MARGIN_TOPUP] ... missing1 required positional
argument: 'secret'`) and the top-up NEVER ran.

The target is derived from the ENTRY leverage stored on the ledger row (`auto_scan_signals
.leverage`), never from the current agent config — so every fake row below carries it.
"""
from types import SimpleNamespace

import pytest

from execution import executor as ex


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, row):
        self._row = row
        self.row_factory = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        return _FakeCursor(self._row)


def test_topup_passes_api_key_and_secret_to_detect_hedge(monkeypatch):
    from core import analyze as an

    row = {"symbol": "BTCUSDT", "exchange_symbol": "BTCUSDT",
           "direction": "LONG", "qty": "100", "leverage": 5, "entry_price": "100"}
    monkeypatch.setattr(an, "init_auto_scan_db", lambda: None)
    monkeypatch.setattr(
        an, "sqlite3",
        SimpleNamespace(connect=lambda *a, **k: _FakeConn(row), Row=object),
    )
    monkeypatch.setattr(an, "_auto_scan_order_cfg", lambda *a: {"leverage": 5})
    monkeypatch.setattr(ex, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(ex, "required_balance_usdt", lambda *a: 100.0)
    # Wallet holding10 → 90 still missing → it must top up (but the test only needs to reach detect_hedge).
    monkeypatch.setattr(
        ex, "signed_request",
        lambda *a, **k: [{"symbol": "BTCUSDT", "positionSide": "LONG",
                          "isolatedWallet": "10", "positionAmt": "1"}],
    )
    monkeypatch.setattr(
        ex, "add_isolated_position_margin",
        lambda *a, **k: {"ok": True},
    )

    seen = {}

    def _spy_detect_hedge(base, api_key, secret):
        seen.update({"base": base, "api_key": api_key, "secret": secret})
        return False

    monkeypatch.setattr(ex, "_detect_hedge", _spy_detect_hedge)

    result = an._futures_topup_isolated_margin(42, ("KEY", "SECRET"), "plan-1")

    assert seen.get("api_key") == "KEY", seen
    assert seen.get("secret") == "SECRET", seen
    assert result["plan"] == "plan-1"


def test_topup_target_uses_capital_not_notional(monkeypatch):
    """`auto_scan_signals.qty` is NOTIONAL → the target must be computed on CAPITAL.

    Real plan: qty=3000 (notional), leverage=30 → capital=100 → total capital needed
    = 100 × max(1, 30 × FUTURES_BALANCE_RISK_PCT) = 150 → top up 50 (150 − 100 the wallet
    already holds). Previously it multiplied notional directly → Binance returned -4050 and
    the order was wrongly closed.
    """
    from core import analyze as an

    row = {"symbol": "BTCUSDT", "exchange_symbol": "BTCUSDT",
           "direction": "SHORT", "qty": "3000.0", "leverage": 30, "entry_price": "100"}
    monkeypatch.setattr(an, "init_auto_scan_db", lambda: None)
    monkeypatch.setattr(
        an, "sqlite3",
        SimpleNamespace(connect=lambda *a, **k: _FakeConn(row), Row=object),
    )
    monkeypatch.setattr(an, "_auto_scan_order_cfg", lambda *a: {"leverage": 30})
    monkeypatch.setattr(ex, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(
        ex, "signed_request",
        lambda *a, **k: [{"symbol": "BTCUSDT", "positionSide": "SHORT",
                          "isolatedWallet": "100", "positionAmt": "0.032"}],
    )
    monkeypatch.setattr(
        ex, "add_isolated_position_margin",
        lambda *a, **k: {"ok": False, "reason": "-4050: Cross balance insufficient"},
    )
    monkeypatch.setattr(ex, "_detect_hedge", lambda *a: False)
    monkeypatch.setattr(an.time, "sleep", lambda *_: None)

    seen = {}

    def _required(capital, leverage, market):
        seen.update(capital=capital, leverage=leverage, market=market)
        return float(capital) * max(1.0, int(leverage) * ex.FUTURES_BALANCE_RISK_PCT)

    monkeypatch.setattr(ex, "required_balance_usdt", _required)

    result = an._futures_topup_isolated_margin(42, ("KEY", "SECRET"), "plan-1")

    assert seen["capital"] == 100.0, f"phải tính trên vốn 100, không phải 3000: {seen}"
    assert seen["capital"] * max(1.0, 20 * ex.FUTURES_BALANCE_RISK_PCT) == pytest.approx(100.0)
    assert seen["capital"] * max(1.0, 30 * ex.FUTURES_BALANCE_RISK_PCT) == pytest.approx(150.0)
    assert "thiếu tiền bơm" in result.get("reason", "")


def test_topup_signature_matches_every_call_site():
    """Every place that calls _detect_hedge must pass all of (base, api_key, secret)."""
    import inspect

    assert len(inspect.signature(ex._detect_hedge).parameters) == 3


def test_topup_failure_keeps_the_position_open(monkeypatch):
    """A failed top-up must NOT remove TP/SL or close the position.

    On2026-11-20 plan futu-btc-...-33 (ToTo, BTC SHORT) was market closed
    midway just because the wallet could not fund the top-up (-4050) — while SL/TP were still valid.
    """
    from core import analyze as an

    row = {"symbol": "BTCUSDT", "exchange_symbol": "BTCUSDT",
           "direction": "SHORT", "qty": "100", "leverage": 5, "entry_price": "100"}
    monkeypatch.setattr(an, "init_auto_scan_db", lambda: None)
    monkeypatch.setattr(
        an, "sqlite3",
        SimpleNamespace(connect=lambda *a, **k: _FakeConn(row), Row=object),
    )
    monkeypatch.setattr(an, "_auto_scan_order_cfg", lambda *a: {"leverage": 5})
    monkeypatch.setattr(ex, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(ex, "required_balance_usdt", lambda *a: 100.0)
    monkeypatch.setattr(
        ex, "signed_request",
        lambda *a, **k: [{"symbol": "BTCUSDT", "positionSide": "SHORT",
                          "isolatedWallet": "10", "positionAmt": "0.5"}],
    )
    monkeypatch.setattr(
        ex, "add_isolated_position_margin",
        lambda *a, **k: {"ok": False, "reason": "-4050: Cross balance insufficient"},
    )
    monkeypatch.setattr(ex, "_detect_hedge", lambda *a: False)
    monkeypatch.setattr(an.time, "sleep", lambda *_: None)

    killed = {}
    monkeypatch.setattr(
        ex, "emergency_close_futures_quantity",
        lambda *a, **k: killed.setdefault("closed", True),
    )
    monkeypatch.setattr(
        an, "_cleanup_futures_plan_algos",
        lambda *a, **k: killed.setdefault("cleaned", True),
    )

    result = an._futures_topup_isolated_margin(42, ("KEY", "SECRET"), "plan-1")

    assert killed == {}, f"vị thế bị giết oan: {killed}"
    assert result.get("closed") is not True
    assert "thiếu tiền bơm" in result.get("reason", "")


def test_failed_pump_makes_one_post_and_no_sleep(monkeypatch):
    """F12: the protection tick issues ONE POST and never sleeps (it runs for every user)."""
    from core import analyze as an

    row = {"symbol": "BTCUSDT", "exchange_symbol": "BTCUSDT",
           "direction": "LONG", "qty": "2000", "leverage": 20, "entry_price": "100",
           "executed_qty": 20}
    monkeypatch.setattr(an, "init_auto_scan_db", lambda: None)
    monkeypatch.setattr(
        an, "sqlite3",
        SimpleNamespace(connect=lambda *a, **k: _FakeConn(row), Row=object),
    )
    monkeypatch.setattr(ex, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(ex, "required_balance_usdt", lambda *a: 140.0)
    monkeypatch.setattr(
        ex, "signed_request",
        lambda *a, **k: [{"symbol": "BTCUSDT", "positionSide": "LONG",
                          "isolatedWallet": "100", "positionAmt": "20"}],
    )
    monkeypatch.setattr(ex, "_detect_hedge", lambda *a: False)
    posts = []
    monkeypatch.setattr(
        ex, "add_isolated_position_margin",
        lambda keys, sym, side, amount: (posts.append(amount),
                                         {"ok": False, "reason": "-4050"})[1],
    )
    sleeps = []
    monkeypatch.setattr(an.time, "sleep", lambda *a, **k: sleeps.append(a))

    result = an._futures_topup_isolated_margin(42, ("KEY", "SECRET"), "plan-1")

    assert posts == [40.0], f"một POST mỗi tick: {posts}"
    assert sleeps == [], f"không sleep trong tick protection: {sleeps}"
    assert "thiếu tiền bơm" in result.get("reason", "")


def test_unknown_entry_leverage_never_pumps(monkeypatch):
    """F2: no stored target AND no entry leverage → refuse instead of using the config."""
    from core import analyze as an

    row = {"symbol": "BTCUSDT", "exchange_symbol": "BTCUSDT",
           "direction": "LONG", "qty": "2000", "entry_price": "100"}   # no leverage column
    monkeypatch.setattr(an, "init_auto_scan_db", lambda: None)
    monkeypatch.setattr(
        an, "sqlite3",
        SimpleNamespace(connect=lambda *a, **k: _FakeConn(row), Row=object),
    )
    # The CURRENT config says x5 — it must never be used to invent a target.
    monkeypatch.setattr(an, "_auto_scan_order_cfg", lambda *a: {"leverage": 5})
    monkeypatch.setattr(ex, "get_futures_margin_type", lambda *a: "isolated")
    posts = []
    monkeypatch.setattr(
        ex, "add_isolated_position_margin",
        lambda keys, sym, side, amount: (posts.append(amount), {"ok": True})[1],
    )

    result = an._futures_topup_isolated_margin(42, ("KEY", "SECRET"), "plan-1")

    assert posts == [], f"không có đòn bẩy vào lệnh → không bơm: {posts}"
    assert "mục tiêu" in result.get("reason", ""), result

