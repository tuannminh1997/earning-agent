"""Manual position guard (owner rule plan A — FUTURES ONLY).

A hand-opened FUTURES position shares Binance's hedge bucket with the bot's plan, so the bot's
TP/SL (conditional orders without reduceOnly in hedge mode) and its isolated-margin top-up would
act on the user's own position. Futures autoscan must therefore skip the slot BEFORE fetching
candles and BEFORE the Planner call (so a manual position never costs model quota), silently
(log + DB only) and retry on the next slot.

SPOT is NOT guarded: the user and the bot may hold the same coin at the same time, because the
bot's OCO only sells the quantity the bot bought. Spot scans must keep running.
"""

from __future__ import annotations

import pytest

from core import analyze


class _FakeExecutor:
    """Minimal stand-in for ``execution.executor`` inside the guard."""

    SPOT_API_BASE = "https://api.binance.com"
    FUTURES_API_BASE = "https://fapi.binance.com"

    def __init__(self, holdings=None, open_orders=None, open_algos=None, raise_on=None):
        self.holdings = holdings or {}
        self.open_orders = open_orders
        self.open_algos = open_algos
        self.raise_on = raise_on or set()
        self.calls: list[str] = []

    def futures_position_holdings(self, keys):
        self.calls.append("positionRisk")
        if "positionRisk" in self.raise_on:
            raise RuntimeError("network down")
        return self.holdings

    def futures_position_qty(self, keys, symbol, direction):
        row = self.holdings.get(str(symbol).upper()) or {}
        return float(row.get("qty") or 0.0)

    def open_futures_algo_orders(self, keys, symbol):
        self.calls.append("openAlgoOrders")
        if "openAlgoOrders" in self.raise_on:
            raise RuntimeError("network down")
        return self.open_algos

    def signed_request(self, base, api_key, secret, method, path, params):
        self.calls.append(path)
        if path.endswith("/fapi/v1/openOrders") and self.open_orders is not None:
            return self.open_orders
        return {"balances": []}


@pytest.fixture
def patch_executor(monkeypatch):
    def _install(fake):
        import execution.executor as real

        for name in (
            "futures_position_holdings",
            "futures_position_qty",
            "open_futures_algo_orders",
            "signed_request",
        ):
            monkeypatch.setattr(real, name, getattr(fake, name))
        monkeypatch.setattr(real, "SPOT_API_BASE", fake.SPOT_API_BASE, raising=False)
        monkeypatch.setattr(real, "FUTURES_API_BASE", fake.FUTURES_API_BASE, raising=False)
        return fake

    return _install


@pytest.fixture
def patch_keys(monkeypatch):
    def _install(keys=("k", "s")):
        monkeypatch.setattr(
            "credentials.key_store.get_api_keys", lambda user_id: keys, raising=False)
        return keys

    return _install


def test_futures_manual_position_is_detected(patch_keys, patch_executor):
    patch_keys()
    patch_executor(_FakeExecutor(
        holdings={"BTCUSDT": {"has_position": True, "qty": 0.034, "isolated_wallet": 206.0}}))
    found = analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT")
    assert found and "BTCUSDT" in found


def test_futures_flat_symbol_is_clean(patch_keys, patch_executor):
    patch_keys()
    patch_executor(_FakeExecutor(holdings={"BTCUSDT": {"has_position": False}}))
    assert analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT") is None


def test_futures_missing_symbol_row_is_clean(patch_keys, patch_executor):
    patch_keys()
    patch_executor(_FakeExecutor(holdings={}))
    assert analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT") is None


def test_unreadable_account_does_not_block(patch_keys, patch_executor):
    """A read error must not skip the slot: the balance preflight already proved readability."""
    patch_keys()
    patch_executor(_FakeExecutor(raise_on={"positionRisk"}))
    assert analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT") is None


def test_no_api_key_does_not_block(patch_keys, patch_executor):
    patch_keys(None)
    patch_executor(_FakeExecutor())
    assert analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT") is None


def test_spot_is_never_guarded_even_with_holdings(patch_keys, patch_executor):
    """Owner rule: spot may share a symbol between the user and the bot → the guard must be a
    no-op for spot (and must not even read the exchange)."""
    patch_keys()
    fake = patch_executor(_FakeExecutor(
        holdings={"BTCUSDT": {"has_position": True, "qty": 5.0}}))
    assert analyze._autoscan_manual_position_conflict(7, "spot", "BTCUSDT") is None
    assert fake.calls == [], "spot must not trigger any position read"


def test_guard_runs_before_the_planner(monkeypatch):
    """The guard must be consulted before the candle fetch / Planner call, so a manual position
    costs zero model quota. Proven from the source order inside ``auto_scan_symbol_for_user``."""
    import inspect

    source = inspect.getsource(analyze.auto_scan_symbol_for_user)
    guard_at = source.index("_autoscan_manual_position_conflict")
    fetch_at = source.index("collect_timeframe_data")
    assert guard_at < fetch_at, "the manual-position guard must run before candles/Planner"


def test_futures_manual_resting_limit_order_is_detected(patch_keys, patch_executor, monkeypatch, tmp_path):
    monkeypatch.setattr(analyze, "DB_PATH", str(tmp_path / "mp.db"))
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    patch_keys()
    patch_executor(_FakeExecutor(
        holdings={"BTCUSDT": {"has_position": False}},
        open_orders=[{"symbol": "BTCUSDT", "clientOrderId": "web_abc123", "type": "LIMIT", "side": "BUY"}],
    ))
    found = analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT")
    assert found and "lệnh chờ thủ công" in found and "BTCUSDT" in found


def test_futures_manual_conditional_algo_order_is_detected(patch_keys, patch_executor, monkeypatch, tmp_path):
    monkeypatch.setattr(analyze, "DB_PATH", str(tmp_path / "mp.db"))
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    patch_keys()
    patch_executor(_FakeExecutor(
        holdings={"BTCUSDT": {"has_position": False}},
        open_orders=[],
        open_algos=[{"symbol": "BTCUSDT", "clientAlgoId": "ios_stop_99", "type": "STOP_MARKET"}],
    ))
    found = analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT")
    assert found and "lệnh điều kiện thủ công" in found


def test_futures_user_controlled_resting_order_blocks_new_scan_while_stale_bot_algo_does_not(
    patch_keys, patch_executor, monkeypatch, tmp_path
):
    import sqlite3

    monkeypatch.setattr(analyze, "DB_PATH", str(tmp_path / "mp.db"))
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,order_status) "
            "VALUES(7,'BTCUSDT','futures','LONG','2026-12-19T00:00:00+00:00','futu-btc-7-uc','user_controlled','user_controlled')"
        )
        conn.commit()
    patch_keys()

    # 1) A leftover stale algo from an OLD closed bot plan (`futu-btc-7-old-tp2`) must NOT block:
    patch_executor(_FakeExecutor(
        holdings={},
        open_orders=[],
        open_algos=[{"symbol": "BTCUSDT", "clientAlgoId": "futu-btc-7-old-tp2", "type": "TAKE_PROFIT_MARKET"}],
    ))
    assert analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT") is None

    # 2) A still-open `user_controlled` resting entry or algo MUST block stacking:
    patch_executor(_FakeExecutor(
        holdings={},
        open_orders=[{"symbol": "BTCUSDT", "clientOrderId": "futu-btc-7-uc-e", "type": "LIMIT", "side": "BUY"}],
        open_algos=[],
    ))
    found = analyze._autoscan_manual_position_conflict(7, "futures", "BTCUSDT")
    assert found and "user tự quản lý" in found


def test_guard_also_runs_immediately_before_placement_for_mid_llm_race(monkeypatch, tmp_path):
    """If the user opens a manual position/order WHILE the LLM is thinking, placement is aborted
    without calling place_plan and without leaving a ghost entry_submitting row."""
    import asyncio
    import sqlite3
    from core import analyze_scan
    from execution import executor as real_executor

    monkeypatch.setattr(analyze, "DB_PATH", str(tmp_path / "race.db"))
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    monkeypatch.setattr(
        analyze, "get_auto_scan_glm_quota_state",
        lambda *a, **k: {"allowed": True, "used": 0, "remaining": 100},
    )
    analyze.set_miniapp_agent_settings(7, "futures", "ToTo", "BTCUSDT", "50", 10, 1.0)
    analyze.set_auto_scan_market_enabled(7, 7, "futures", True, "BTCUSDT", qty="50", leverage=10, tp1_share=1.0)
    monkeypatch.setattr("credentials.key_store.get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze_scan, "get_current_price_raw", lambda sym, mkt: 100000.0)
    monkeypatch.setattr(real_executor, "min_order_usdt", lambda *a, **k: {"usdt_min": 5.0})
    monkeypatch.setattr(real_executor, "open_futures_algo_orders", lambda *a, **k: [])
    monkeypatch.setattr(
        analyze, "_autoscan_manual_position_conflict",
        lambda uid, mkt, sym: "đang mở vị thế 0.05 BTCUSDT",
    )
    placed_calls: list = []
    monkeypatch.setattr(real_executor, "place_plan", lambda *a, **k: placed_calls.append(1))

    _block, info = asyncio.run(analyze._auto_execute_plan(
        user_id=7, mode="futures", symbol="BTCUSDT", direction="LONG",
        plan={"entry_thap": 99800.0, "entry_cao": 100000.0, "sl": 97500.0, "tp1": 103500.0, "muc_tieu_chot": "TP1"},
        plan_id="futu-btc-7-race", current_price=100000.0,
    ))
    assert info["status"] == "aborted"
    assert info.get("manual_conflict") is True
    assert placed_calls == [], "place_plan MUST NEVER be called when a manual position appeared!"
    with sqlite3.connect(analyze.DB_PATH) as conn:
        leftover = conn.execute("SELECT COUNT(*) FROM auto_scan_signals").fetchone()[0]
    assert leftover == 0, "unsent entry_submitting row must be cleaned up!"

