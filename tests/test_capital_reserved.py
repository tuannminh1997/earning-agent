"""Capital needed in the wallet = required − the part the exchange is CURRENTLY HOLDING (a live order is never counted as0).

The bot owner's real case: ToTo has a PENDING ORDER 100@20x (required160). The exchange already holds100
of margin, the 60 of reserve margin STILL sits in the wallet (top-up only runs after the fill). Available
wallet is 366 → BoBo needs400: the real total =60 +400 =460 >366 → it must BLOCK both the save
and the enable. Previously every symbol "with an order" was counted as0 →460 read as400 → it slipped through.
"""

import math
import sqlite3

import pytest

from api import server as m
from core import analyze
from credentials import key_store
from execution import executor as binance_executor


@pytest.fixture
def db(monkeypatch, tmp_path):
    """Clean DB for each test (auto_scan_signals + miniapp_agent_settings)."""
    path = str(tmp_path / "capital_reserved.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    return path


def _cfg(user_id, market, agent, symbol, qty, leverage):
    analyze.set_miniapp_agent_settings(user_id, market, agent, symbol, qty, leverage, 0.8)


def _live_plan(user_id, symbol, market, plan_id, intent="placed", qty="100",
               leverage=36, agent="ToTo", entry_filled=0, executed_qty=None,
               margin_funded=0, order_status="NEW", exchange_symbol=None):
    """One row still live on the exchange → the symbol is part of ``committed``.

    ``entry_filled`` / ``executed_qty`` / ``margin_funded`` are the ledger evidence the
    capital layer uses to tell a FILLED+FUNDED position (money inside the position)
    from a pending LIMIT.
    """
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_price,agent,tp1_share,qty,leverage,entry_filled,"
            "executed_qty,margin_funded) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, symbol, exchange_symbol, market, "LONG", "2026-11-01T00:00:00+00:00",
             plan_id, intent, order_status, 100.0, agent, 0.8, qty, leverage,
             entry_filled, executed_qty, margin_funded),
        )
        conn.commit()


def _futures_keys(monkeypatch):
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))


def _position_risk(monkeypatch, wallets):
    """positionRisk returns ``{SYMBOL: isolatedWallet}``; count the number of reads."""
    calls = {"n": 0}

    def reader(keys):
        calls["n"] += 1
        return dict(wallets)

    monkeypatch.setattr(binance_executor, "futures_isolated_wallets", reader)
    return calls


def _wallet(monkeypatch, available):
    """Fake verify_order_balance: -2019 when needed > available; record the total."""
    seen = {"total": None, "calls": 0}

    def check(base, keys, symbol, market, total, leverage=1, **kwargs):
        seen["calls"] += 1
        seen["total"] = total
        if total > available + 1e-9:
            raise binance_executor.ExecutorError(-2019, f"cần {total:.0f}, ví có {available:.0f}")
        return {"available": available}

    monkeypatch.setattr(binance_executor, "verify_order_balance", check)
    return seen


FEE_RATE = 0.001     # taker fee the wallet demand must carry (R3)
STEP = 0.01          # quote quantum of the symbols used here (executor.demand_quantum)


def _demand(required):
    """R3 — the wallet demand for an UNCOVERED requirement: fee buffer + round UP.

    ``total`` is no longer ``required − reserved``: it is
    ``ceil((required − reserved) × (1 + fee_rate) / step) × step``, so a wallet of exactly
    ``required`` can still pay the taker fee of the entry it funds.
    """
    if required <= 0:
        return 0.0
    # `round(..., 10)` mirrors `executor._ceil_to_quantum` (float noise would otherwise
    # make 140 × 1.001 round to 140.14000000000001 instead of 140.14).
    return round(math.ceil(round(required * (1.0 + FEE_RATE) / STEP, 9)) * STEP, 10)


def _reserve(required, total):
    """Reserve implied by a demand: take the R3 fee buffer back out of ``total``."""
    return required - total / (1.0 + FEE_RATE)


def _parts(*coins) -> list[str]:
    """The fragments the server prints for ``(symbol, uncovered requirement)`` pairs.

    The amount carries its CENTS (`_capital_part_text` → `_capital_amount_text`) because the
    total is the sum of exactly these values: printing a rounded "40" next to a total of 40.04
    is the "three different numbers" family the contract closed (A9/A11).
    """
    return [analyze._capital_part_text(sym, _demand(need)) for sym, need in coins]


# ─── 1 + 2: a PENDING order holds 100/160 → the remaining 60 must sit in the wallet ──────────────────


def test_pending_entry_contributes_its_uncovered_reserve(db, monkeypatch):
    """required 180 (100 @ x36), isolatedWallet 100 → symbol contributes 80, total 530 > wallet 366 → BLOCK."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # required 180
    _cfg(9, "futures", "BoBo", "ETHUSDT", "250", 36)   # required 450
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending")
    calls = _position_risk(monkeypatch, {"BTCUSDT": 100.0})
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(530.0))   # 80 (ToTo) + 450 (BoBo)
    assert parts == _parts(("BTCUSDT", 80.0), ("ETHUSDT", 450.0))
    assert invalid == []
    assert calls["n"] == 1, "positionRisk phải đọc đúng1 lần (không lọc symbol)"

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    seen = _wallet(monkeypatch, 366.0)
    error = analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT")
    assert error is not None, "ví366 < 530 → phải chặn bật"
    assert seen["total"] == pytest.approx(_demand(530.0))
    assert "80" in error and "530" in error
    assert "BTCUSDT=80" in error


def test_same_pending_entry_allowed_when_wallet_covers_the_total(db, monkeypatch):
    """Wallet 530.53 ≥ total → allowed to enable."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "250", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending")
    _position_risk(monkeypatch, {"BTCUSDT": 100.0})
    _futures_keys(monkeypatch)
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    seen = _wallet(monkeypatch, _demand(530.0))          # exactly the demand (fee included)

    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT") is None
    assert seen["total"] == pytest.approx(_demand(530.0))


def test_pending_entry_with_zero_isolated_wallet_falls_back_to_entry_margin(db, monkeypatch):
    """Real PENDING order: positionRisk has no position yet → isolatedWallet 0 → entry margin 100."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "250", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending", intent="entry_accepted")
    _position_risk(monkeypatch, {"BTCUSDT": 0.0})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(530.0))
    assert parts == _parts(("BTCUSDT", 80.0), ("ETHUSDT", 450.0))


def test_position_risk_failure_never_frees_the_committed_symbol(db, monkeypatch, capsys):
    """positionRisk read fails → fall back to entry margin for symbols with an order + log 1 time."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-live")
    calls = {"n": 0}

    def boom(keys):
        calls["n"] += 1
        raise RuntimeError("network down")

    monkeypatch.setattr(binance_executor, "futures_isolated_wallets", boom)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    out = capsys.readouterr().out
    assert calls["n"] == 1
    assert total == pytest.approx(_demand(80.0)), "180 − 100 (fallback) = 80, không phải 0"
    assert parts == _parts(("BTCUSDT", 80.0))
    assert out.count("[CAPITAL] reserved fallback") == 1


# ─── 3: order filled + reserve fully topped up → contributes0 ─────────────────────────────


def test_filled_and_topped_up_position_contributes_nothing(db, monkeypatch):
    """isolatedWallet 180 = exactly required → the symbol with an order contributes 0."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "250", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-filled")
    _position_risk(monkeypatch, {"BTCUSDT": 180.0})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(450.0)), "180 đã nằm trong vị thế → chỉ còn BoBo 450"
    assert parts == _parts(("BTCUSDT", 0.0), ("ETHUSDT", 450.0))


# ─── 4: no order at all → keep the old formula ──────────────────────────


def test_without_live_orders_full_requirements_are_counted(db, monkeypatch):
    """No symbol has an order → the full required: 180 + 450 = 630."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "250", 36)
    calls = _position_risk(monkeypatch, {})
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(630.0))
    assert parts == _parts(("BTCUSDT", 180.0), ("ETHUSDT", 450.0))
    assert invalid == []
    assert calls["n"] == 0, "không có lệnh sống → không cần gọi positionRisk"


# ─── 5: Spot = qty (no ×1.8) ─────────────────────────────────────────────


def test_spot_requirement_is_plain_qty(db, monkeypatch):
    """Spot: required = qty. No order → 250 +100 =350 (not 490)."""
    _cfg(9, "spot", "ToTo", "ETHUSDT", "250", 0)
    _cfg(9, "spot", "BoBo", "XRPUSDT", "100", 0)
    calls = _position_risk(monkeypatch, {})
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(9, "spot", ["ETHUSDT", "XRPUSDT"])
    assert total == pytest.approx(_demand(350.0))
    assert parts == _parts(("ETHUSDT", 250.0), ("XRPUSDT", 100.0))
    assert invalid == []
    assert calls["n"] == 0, "Spot không đọc positionRisk"

    # An open Spot order holds exactly its quote part (250) → only XRP100 remains.
    _live_plan(9, "ETHUSDT", "spot", "spot-eth-live", qty="250", leverage=0)
    total, parts, _invalid = analyze.capital_needs(
        9, "spot", ["ETHUSDT", "XRPUSDT"])
    assert total == pytest.approx(_demand(100.0))
    assert parts == _parts(("ETHUSDT", 0.0), ("XRPUSDT", 100.0))


# ─── A2/J15: the config-save layer uses the same formula ─────────────────────


def _save_patches(monkeypatch, wallet_available, *, old_symbol="BTCUSDT",
                  wallets=None, session="BTCUSDT,ETHUSDT"):
    """Everything outside the DB that ``_save_agent_settings`` needs, same as the real test."""
    from unittest.mock import MagicMock, patch

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    _futures_keys(monkeypatch)
    _position_risk(monkeypatch, {"BTCUSDT": 100.0} if wallets is None else wallets)
    seen = _wallet(monkeypatch, wallet_available)
    set_settings = MagicMock()
    save_config = MagicMock()
    stack = [
        patch("api.server._read_api_permissions",
              return_value={"futures": True, "spot": True}),
        patch("core.analyze.check_binance_symbol",
              side_effect=lambda raw, market: (
                  True, f"{str(raw).strip().upper()}"
                        f"{'' if str(raw).strip().upper().endswith('USDT') else 'USDT'}")),
        patch("core.analyze.get_binance_symbols",
              return_value=frozenset({"BTCUSDT", "ETHUSDT"})),
        patch("core.analyze.auto_scan_min_order_infos",
              return_value=[{"usdt_min": 5.0}]),
        patch("core.analyze.get_auto_scan_market_settings",
              return_value={"symbol": session, "chat_id": 9}),
        patch("core.analyze.get_miniapp_agent_symbols",
              return_value={"ToTo": old_symbol, "BoBo": "ETHUSDT"}),
        patch("core.analyze.set_miniapp_agent_settings", new=set_settings),
        patch("core.analyze.save_auto_scan_market_config", new=save_config),
        patch("core.analyze.get_active_agent_plan_snapshot", return_value=None),
    ]
    return seen, stack, set_settings


def test_saving_bobo_is_blocked_by_totos_pending_reserve(db, monkeypatch):
    """Wallet 366: BoBo 450 matches per agent? No, ToTo's 80 + BoBo 450 = 530 → BLOCK the save."""
    from contextlib import ExitStack

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending")
    seen, stack, set_settings = _save_patches(monkeypatch, 366.0)

    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "250", "leverage": 36, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, payload)

    assert result is None
    assert error is not None and "Tổng vốn cần 530" in error
    assert "BTCUSDT=80" in error and "ETHUSDT=450" in error
    assert seen["total"] == pytest.approx(_demand(530.0))
    set_settings.assert_not_called()


def test_saving_bobo_is_allowed_when_wallet_covers_the_total(db, monkeypatch):
    """Same case but with a wallet covering 530 + fee → it can be saved (no wrongful block)."""
    from contextlib import ExitStack

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending")
    seen, stack, set_settings = _save_patches(monkeypatch, _demand(530.0))

    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "250", "leverage": 36, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, payload)

    assert error is None and result is not None, error
    assert seen["total"] == pytest.approx(_demand(530.0))
    set_settings.assert_called_once()


def test_raising_qty_only_needs_the_part_the_exchange_does_not_hold(db, monkeypatch):
    """BTC pending order holds 100 → raising $100 to $200 at x36 (360) only needs another 260."""
    from contextlib import ExitStack

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending")
    seen, stack, _set_settings = _save_patches(monkeypatch, _demand(260.0))

    payload = {"market": "futures", "agent": "ToTo", "symbol": "BTC",
               "qty": "200", "leverage": 36, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, payload)

    # 360 − 100 (what the exchange holds) = 260, not 360 and not 0.
    assert seen["total"] == pytest.approx(_demand(260.0))
    assert error is None and result is not None, error


# ─── A3: the scan-session preflight uses the same formula ───────────────────────


def test_autoscan_preflight_reserves_the_uncovered_part(db, monkeypatch):
    """Scanning ETH while ToTo's BTC is pending: 80 must be reserved, not 0."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "250", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending")
    _futures_keys(monkeypatch)
    _position_risk(monkeypatch, {"BTCUSDT": 100.0})
    monkeypatch.setattr(binance_executor, "validate_api_credentials",
                        lambda keys, markets: {x: {"ok": True} for x in markets})
    monkeypatch.setattr(binance_executor, "verify_order_balance",
                        lambda *a, **k: {"available": 380.0})
    monkeypatch.setattr(analyze, "get_auto_scan_market_settings",
                        lambda uid, market: {"symbol": "BTCUSDT,ETHUSDT"})

    # Wallet 380: 300 left after reserving 80 for ToTo < BoBo's own 450 → block the scan.
    error = analyze._autoscan_balance_preflight(9, "futures", "ETHUSDT")
    assert error is not None
    assert f"{_demand(80.0):.2f}" in error, error


# ─── GAP1: a position in LOSS must be counted by equity, not isolatedWallet ───


def _position_holdings(monkeypatch, holdings):
    """positionRisk returns the new shape: wallet + unrealized P/L + has position."""
    calls = {"n": 0}

    def reader(keys):
        calls["n"] += 1
        return {symbol: dict(row) for symbol, row in holdings.items()}

    monkeypatch.setattr(binance_executor, "futures_isolated_wallets", reader)
    return calls


def test_losing_position_reserves_the_lower_equity(db, monkeypatch):
    """isolatedWallet 100 + P/L −30 → the exchange only holds 70 → the wallet must cover 110."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # required 180
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-loss")
    calls = _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 100.0, "unrealized": -30.0,
                    "has_position": True}})
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(110.0)), "180 − (100 − 30) = 110, không phải 80"
    assert parts == _parts(("BTCUSDT", 110.0))
    assert invalid == []
    assert calls["n"] == 1, "vẫn đúng1 lần đọc positionRisk"


def test_profitable_position_reserves_the_higher_equity(db, monkeypatch):
    """isolatedWallet 100 + P/L +20 → equity 120 → only 60 must be covered."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # required 180
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-win")
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 100.0, "unrealized": 20.0,
                    "has_position": True}})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(60.0)), "180 − max(0, 100 + 20) = 60"
    assert parts == _parts(("BTCUSDT", 60.0))


def test_pending_entry_without_position_row_keeps_the_entry_margin_fallback(db, monkeypatch):
    """Row without a position yet (has_position=False, wallet 0) → still falls back to entry margin 100."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # required 180
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-waiting", intent="entry_accepted")
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 0.0, "unrealized": 0.0,
                    "has_position": False}})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(80.0)), "180 − 100 (ký quỹ entry) = 80"
    assert parts == _parts(("BTCUSDT", 80.0))


def test_losing_position_can_block_an_agent_the_old_formula_let_through(db, monkeypatch):
    """Wallet 80: holding 100 read as 80; equity 70 → needs 110 → BLOCK."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-loss2")
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 100.0, "unrealized": -30.0,
                    "has_position": True}})
    _futures_keys(monkeypatch)
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    seen = _wallet(monkeypatch, 80.0)

    error = analyze._agent_enable_capital_block(9, "futures", "BTCUSDT")
    assert seen["total"] == pytest.approx(_demand(110.0))
    assert error is not None and "110" in error


# ─── H13: Qty "1,000" / "1.000" / "1000" / "1 000" ───────────────────


@pytest.mark.parametrize("raw,expected", [
    ("1,000", 1000.0),        # comma + exactly3 trailing digits → thousands separator
    ("1.000", 1.0),           # dot only → decimal point
    ("1000", 1000.0),
    ("1 000", 1000.0),        # space = thousands separator
    ("1,5", 1.5),
    ("1.000,50", 1000.5),     # both marks → the LAST mark is the decimal one
    ("1,000.50", 1000.5),     # both marks → the LAST mark is the decimal one
    ("1,000,000", 1000000.0),
])
def test_capital_parse_qty_reads_every_separator_style(raw, expected):
    assert analyze._capital_parse_qty(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw,expected", [
    ("1,000", 1000.0), ("1.000", 1.0), ("1000", 1000.0), ("1 000", 1000.0),
])
@pytest.mark.parametrize("market,multiplier", [("futures", 1.8), ("spot", 1.0)])
def test_capital_needs_parses_qty_the_same_on_both_markets(
        db, monkeypatch, raw, expected, market, multiplier):
    """Same Qty string → same 1 number in Futures and Spot."""
    _futures_keys(monkeypatch)
    total, parts, invalid = analyze.capital_needs(
        9, market, ["BTCUSDT"], overrides={"BTCUSDT": (raw, 36)})
    # `multiplier` is the REQUIREMENT (1.8 at x36 = 36 × 5%, 1.0 on Spot); the demand adds R3.
    assert total == pytest.approx(_demand(expected * multiplier))
    assert parts == _parts(("BTCUSDT", expected * multiplier))
    assert invalid == []


def test_required_order_usdt_uses_the_same_parser():
    """The Mini App card also reads "1,000" as1000 (it used to read it as1.0)."""
    from api import readers

    assert readers._required_order_usdt({"qty": "1,000"}) == pytest.approx(1000.0)
    assert readers._required_order_usdt({"qty": "1.000"}) == pytest.approx(1.0)
    assert readers._required_order_usdt({"qty": "1 000"}) == pytest.approx(1000.0)
    assert readers._required_order_usdt({"qty": "abc"}) is None


# ─── K16 / I14: a bad Qty on an ON/SAVED agent must BLOCK ───────


def test_invalid_qty_on_the_agent_being_enabled_is_blocked(db, monkeypatch):
    """garbage qty on a symbol that is on → BLOCK (it used to be dropped from the total and let through)."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "abc", 20)
    _futures_keys(monkeypatch)
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)

    error = analyze._agent_enable_capital_block(9, "futures", "BTCUSDT")
    assert error == "Cấu hình BTCUSDT không hợp lệ — kiểm tra lại Khối lượng."


def test_zero_or_nan_qty_on_the_agent_being_enabled_is_blocked(db, monkeypatch):
    """qty=0 and qty=nan are invalid too → block, no "total<=0 so let it through"."""
    _futures_keys(monkeypatch)
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    for bad in ("0", "nan", "inf", ""):
        _cfg(9, "futures", "ToTo", "BTCUSDT", bad, 20)
        error = analyze._agent_enable_capital_block(9, "futures", "BTCUSDT")
        assert error == "Cấu hình BTCUSDT không hợp lệ — kiểm tra lại Khối lượng.", bad


def test_invalid_qty_on_the_saved_agent_is_blocked_in_the_save_path(db, monkeypatch):
    """Save layer: capital_needs reports the symbol being saved as invalid → BLOCK, do not write the DB."""
    from contextlib import ExitStack
    from unittest.mock import patch

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 20)
    _seen, stack, set_settings = _save_patches(monkeypatch, 1000.0)

    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "250", "leverage": 20, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        with patch("core.analyze.capital_needs",
                   return_value=(0.0, [], ["ETHUSDT"])):
            error, result = m._save_agent_settings(9, payload)

    assert result is None
    assert error == "Cấu hình BoBo/ETHUSDT không hợp lệ — kiểm tra lại Khối lượng."
    set_settings.assert_not_called()


def test_invalid_qty_of_another_session_agent_stays_non_blocking(db, monkeypatch, capsys):
    """A symbol that merely ALREADY sits in the session but is invalid is only logged, it does NOT block the save."""
    from contextlib import ExitStack

    _cfg(9, "futures", "ToTo", "BTCUSDT", "", 20)      # another agent, no Qty yet
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 20)
    _seen, stack, set_settings = _save_patches(monkeypatch, 1000.0)

    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "250", "leverage": 20, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, payload)

    out = capsys.readouterr().out
    assert error is None and result is not None, error
    assert "[CAPITAL] skip BTCUSDT" in out
    set_settings.assert_called_once()


# ─── G11/G12: Futures missing leverage → 20 ────────────────────────────────────


def test_futures_unreadable_leverage_assumes_the_app_default(db, monkeypatch, capsys):
    """leverage 0/unreadable → 20 → required = 100 × max(1, 20 × 5%) = 100."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 0)
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(100.0)), "100 × max(1, 20×5%) = 100"
    assert parts == _parts(("BTCUSDT", 100.0))
    assert invalid == []
    out = capsys.readouterr().out
    assert "[CAPITAL] leverage fallback sym=BTCUSDT" in out


def test_futures_override_without_leverage_assumes_the_app_default(db):
    total, _parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], overrides={"BTCUSDT": ("100", None)})
    assert total == pytest.approx(_demand(100.0))


def test_spot_unknown_leverage_stays_one(db):
    """Spot has no leverage → always1, required = qty."""
    total, parts, _invalid = analyze.capital_needs(
        9, "spot", ["BTCUSDT"], overrides={"BTCUSDT": ("100", 0)})
    assert total == pytest.approx(_demand(100.0))
    assert parts == _parts(("BTCUSDT", 100.0))


def test_agent_card_lock_uses_the_futures_default_leverage():
    """Mini App card: a missing leverage falls back to x20 (100 × max(1, 20 × 5%) = 100)."""
    agent = [{"name": "ToTo", "state": "Đang quét", "qty": "100"}]
    assert m._agent_required_usdt(agent[0], "futures") == pytest.approx(_demand(100.0))
    assert m._apply_agent_balance_lock(agent, _demand(100.0) - 1.0, "futures")[0]["state"] == "Tạm khóa"
    assert m._apply_agent_balance_lock(agent, _demand(100.0), "futures")[0]["state"] == "Đang quét"


# ─── C5: the card must show "On hold" like the preflight when the wallet is short for the TOTAL ───


def test_card_lock_reserves_the_other_enabled_agents_first(db):
    """Wallet 450: ToTo 180 + BoBo 360 = 540 at x36. Each fits alone, total does not."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # 180
    _cfg(9, "futures", "BoBo", "ETHUSDT", "200", 36)   # 360
    agents = [
        {"name": "ToTo", "symbol": "BTCUSDT", "state": "Đang quét",
         "qty": "100", "leverage": 36},
        {"name": "BoBo", "symbol": "ETHUSDT", "state": "Đang quét",
         "qty": "200", "leverage": 36},
    ]

    # No user_id → keep the per-agent calculation (no DB/Binance read).
    assert [a["state"] for a in m._apply_agent_balance_lock(agents, 450.0)] == [
        "Đang quét", "Đang quét"]

    # With user_id → the other agents' part is subtracted first, exactly like the preflight.
    assert [a["state"] for a in m._apply_agent_balance_lock(
        agents, 540.0, "futures", user_id=9)] == ["Tạm khóa", "Tạm khóa"]
    assert [a["state"] for a in m._apply_agent_balance_lock(
        agents, 590.0, "futures", user_id=9)] == ["Đang quét", "Đang quét"]

    # An agent that is off (Resting) holds no money → it does not drag other agents into the lock.
    off = [agents[0], {**agents[1], "state": "Nghỉ ngơi"}]
    assert [a["state"] for a in m._apply_agent_balance_lock(
        off, 450.0, "futures", user_id=9)] == ["Đang quét", "Nghỉ ngơi"]


# ─── E9/E10: fail closed when the balance cannot be checked ──────────────────────


def test_save_path_unexpected_exception_is_fail_closed(db, monkeypatch, capsys):
    """Unexpected error in the total-check block → BLOCK the save (there used to be a pass branch).

    Both layers are computed by ONE snapshot (`core.analyze.capital_save_plan`, the same call
    `GET /api/capital-preview` makes), so a crash while reading the session symbols is caught by
    the layer-1 handler. What matters for the money gate is unchanged: nothing is written and
    the user gets the "cannot check the balance" message instead of a silent save.
    """
    from contextlib import ExitStack
    from unittest.mock import patch

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 20)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending")
    _seen, stack, set_settings = _save_patches(monkeypatch, 1000.0)

    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "250", "leverage": 20, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        with patch("core.analyze._session_capital_symbols",
                   side_effect=RuntimeError("boom")):
            error, result = m._save_agent_settings(9, payload)

    out = capsys.readouterr().out
    assert result is None
    assert error == "Không kiểm tra được số dư lúc này, thử lại sau."
    assert "balance pre-check crashed" in out
    set_settings.assert_not_called()


def test_preflight_others_need_exception_is_fail_closed(db, monkeypatch, capsys):
    """Cannot read the other agents' commitment → BLOCK the scan, do not let it through."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 20)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 20)
    _futures_keys(monkeypatch)
    monkeypatch.setattr(binance_executor, "validate_api_credentials",
                        lambda keys, markets: {x: {"ok": True} for x in markets})
    monkeypatch.setattr(binance_executor, "verify_order_balance",
                        lambda *a, **k: {"available": 1000.0})
    monkeypatch.setattr(analyze, "get_auto_scan_market_settings",
                        lambda uid, market: {"symbol": "BTCUSDT,ETHUSDT"})
    monkeypatch.setattr(analyze, "capital_needs",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))

    error = analyze._autoscan_balance_preflight(9, "futures", "ETHUSDT")

    out = capsys.readouterr().out
    assert error == "Không kiểm tra được số dư của các agent khác, thử lại sau."
    assert "cross-agent reservation failed" in out


# ─── D7 + L17: ``closing`` is no longer a commitment, ``user_controlled`` contributes0 ────


def test_closing_plan_is_not_counted_as_committed(db, monkeypatch):
    """``closing`` = the position is closing, the money is on its way back → do not hold entry margin."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # required 180
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-closing", intent="closing")
    calls = _position_risk(monkeypatch, {"BTCUSDT": 100.0})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(180.0)), "không trừ phần đang được trả lại"
    assert parts == _parts(("BTCUSDT", 180.0))
    assert calls["n"] == 0, "closing không còn là lệnh sống → không đọc positionRisk"


def test_a7_closing_writer_releases_the_coins_requirement(db, monkeypatch):
    """A7 — the REAL closing writer is not a commitment any more."""
    from trading import recovery

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # required 180, entry margin 100
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-closing", intent="protected",
               entry_filled=1, executed_qty=0.05, margin_funded=1)
    # ── the REAL writer, not a hand-inserted intent_status ────────────────────────────────
    recovery._mark_futures_plan_closing(9, "futu-btc-closing", "PROTECTION_CLEANUP")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        intent, order = conn.execute(
            "SELECT intent_status, order_status FROM auto_scan_signals WHERE plan_id=?",
            ("futu-btc-closing",)).fetchone()
    assert (intent, order) == ("recovery_required", "closing"), \
        "the writer must keep the recovery intent and mark the ORDER as closing"
    assert analyze._symbols_with_live_order(9, "futures") == set(), \
        "order_status='closing' must not read as a commitment"
    assert analyze._capital_ledger_fill_states(9, "futures") == (set(), set(), set())
    assert analyze._capital_ledger_entry_margins(9, "futures") == {}

    # ── Phase 1: the position is GONE (the read worked and lists another coin only) ───────
    _position_risk(monkeypatch, {"ETHUSDT": 120.0})
    _futures_keys(monkeypatch)
    detail: dict = {}
    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"), detail=detail)
    assert invalid == []
    assert detail["BTCUSDT"]["reserved"] == pytest.approx(0.0), \
        "nothing is held → no phantom reserve from the closing plan's ledger row"
    assert detail["BTCUSDT"]["required"] == pytest.approx(180.0)
    assert total == pytest.approx(_demand(180.0)), "the coin's full requirement is counted again"
    assert parts == _parts(("BTCUSDT", 180.0))

    # ── Phase 2: the position is still OPEN while the cleanup is unconfirmed ─────────────
    _position_risk(monkeypatch, {"BTCUSDT": {"isolated_wallet": 100.0, "unrealized": 0.0,
                                            "has_position": True}})
    detail = {}
    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"), detail=detail)
    assert detail["BTCUSDT"]["reserved"] == pytest.approx(0.0), \
        "a closing plan never credits its margin: that money may already be on its way back"
    assert total == pytest.approx(_demand(180.0)), "the coin stays in the total (re-counted)"

    # ── Phase 3: cleanup confirmed — the plan is no longer unwinding ──────────────────────
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE auto_scan_signals SET order_status='FILLED' WHERE plan_id=?",
                     ("futu-btc-closing",))
        conn.commit()
    _position_risk(monkeypatch, {"BTCUSDT": {"isolated_wallet": 180.0, "unrealized": 0.0,
                                            "has_position": True}})
    detail = {}
    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"), detail=detail)
    assert detail["BTCUSDT"]["reserved"] == pytest.approx(180.0), \
        "filled + funded, position readable → the ledger credit is counted again"
    assert total == 0.0 and parts == ["BTCUSDT=đã có lệnh"]


def test_user_controlled_plan_contributes_nothing(db, monkeypatch):
    """A user_controlled plan is still a commitment but reserved = required → contributes 0."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 36)
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-user", intent="user_controlled")
    calls = _position_risk(monkeypatch, {})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(180.0)), "chỉ còn BoBo180, BTC góp0"
    assert parts == _parts(("BTCUSDT", 0.0), ("ETHUSDT", 180.0))
    assert calls["n"] == 0, "không cần đọc positionRisk cho plan user_controlled"


# ─── D8/M18: agents outside the admin quota are not added to the total ─────────────


def test_symbols_of_agents_beyond_the_admin_count_are_not_summed(db, monkeypatch, capsys):
    """agent_count=2 → NiNi/BeBe/ZoZo (outside the quota) are no longer counted for money."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)   # within quota → 180
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 36)   # within quota → 180
    _cfg(9, "futures", "NiNi", "BNBUSDT", "100", 36)   # outside quota → dropped
    analyze.set_agent_count(2)
    _futures_keys(monkeypatch)

    kept = analyze._session_capital_symbols(
        9, "futures", ["BTCUSDT", "ETHUSDT", "BNBUSDT"])
    assert kept == ["BTCUSDT", "ETHUSDT"]

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    seen = _wallet(monkeypatch, _demand(360.0))
    assert analyze._agent_enable_capital_block(
        9, "futures", "BTCUSDT,ETHUSDT,BNBUSDT") is None
    assert seen["total"] == pytest.approx(_demand(360.0))
    assert "ngoài hạn mức" in capsys.readouterr().out


# ─── PRODUCTION BUG: FILLED + top-up done must read as EQUITY, never `required / 1.8` ──
#
# Owner-confirmed semantics for one symbol with a live plan (required = 180, i.e. 100 @ x20):
#   no plan                                    → reserved 0
#   LIMIT placed, not filled                   → reserved = required / 1.8 = 100 → need 60
#   FILLED, top-up not done / failed           → reserved = required / 1.8 = 100 → need 60
#   FILLED + top-up done (money in position)   → reserved = equity → need 0
#   FILLED + funded but positionRisk has NOTHING for the coin → reserved = required → need 0
# The last line is the bug: it used to take the pending-LIMIT fallback and report
# "BTCUSDT=60" for a position that was already paid for → BoBo's save was rejected
# although the wallet (83) covered everything BoBo needed (64).


def _funded_plan(user_id=9, symbol="BTCUSDT", plan_id="futu-btc-funded"):
    """ToTo BTC: entry FILLED and the isolated top-up already put the reserve inside the position."""
    _live_plan(user_id, symbol, "futures", plan_id, intent="protected",
               entry_filled=1, executed_qty=0.05, margin_funded=1)


def test_filled_and_funded_position_reserves_its_equity(db, monkeypatch):
    """(a) isolatedWallet = required (180), unrealized 0 → equity 180 → need 0 (not 80)."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)     # required 180
    _funded_plan()
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 180.0, "unrealized": 0.0, "has_position": True}})
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(0.0)), "vốn đã nằm trong vị thế → không cần thêm đồng nào"
    assert parts == ["BTCUSDT=đã có lệnh"]
    assert invalid == []


def test_filled_and_funded_position_without_position_risk_row_contributes_nothing(db, monkeypatch):
    """(b) filled+funded but positionRisk has NOTHING for the coin → reserved = required → need 0."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)     # required 180
    _funded_plan()
    calls = _position_risk(monkeypatch, {})              # empty payload: no row for BTCUSDT
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(0.0)), "vị thế đã bơm vốn → không phải entry_margin (=80)"
    assert parts == ["BTCUSDT=đã có lệnh"]
    assert calls["n"] == 1


def test_filled_and_funded_position_survives_an_unreadable_position_risk(db, monkeypatch):
    """(b2) positionRisk read FAILS on a filled+funded plan → still required (need 0), not 80."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _funded_plan()

    def boom(keys):
        raise RuntimeError("network down")

    monkeypatch.setattr(binance_executor, "futures_isolated_wallets", boom)
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(0.0))
    assert parts == ["BTCUSDT=đã có lệnh"]


def test_filled_and_funded_position_found_under_the_exchange_ticker(db, monkeypatch):
    """(b3) positionRisk answers a BASE/BASEUSDT variant of the config symbol → equity is used."""
    _cfg(9, "futures", "ToTo", "BTC", "100", 36)         # config keeps the bare base
    _live_plan(9, "BTC", "futures", "futu-btc-funded", intent="protected",
               entry_filled=1, executed_qty=0.05, margin_funded=1,
               exchange_symbol="BTCUSDT")
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 180.0, "unrealized": 0.0, "has_position": True}})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTC"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(0.0)), "phải tìm ra vị thế dù tên coin khác dạng"
    assert parts == ["BTC=đã có lệnh"]


def test_pending_limit_entry_still_reserves_the_entry_margin(db, monkeypatch):
    """(c) LIMIT placed, NOT filled → margin locked, reserve still in the wallet → need 80."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)     # required 180 → entry_margin 100
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-pending",
               intent="entry_accepted", entry_filled=0, order_status="NEW")
    _position_risk(monkeypatch, {})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(80.0)), "180 − 100 (ký quỹ entry) = 80"
    assert parts == _parts(("BTCUSDT", 80.0))


def test_filled_but_not_topped_up_still_reserves_the_entry_margin(db, monkeypatch):
    """(d) FILLED but the top-up never ran / failed → only the entry margin is inside."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)     # required 180, entry margin 100
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-unfunded",
               intent="placed", entry_filled=1, executed_qty=0.05, margin_funded=0)
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 100.0, "unrealized": 0.0, "has_position": True}})
    _futures_keys(monkeypatch)

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(80.0)), "180 − 100 = 80, phần dự phòng vẫn còn trong ví"
    assert parts == _parts(("BTCUSDT", 80.0))

    # …and when positionRisk cannot be read the conservative entry margin is kept too.
    monkeypatch.setattr(
        binance_executor, "futures_isolated_wallets",
        lambda keys: {})
    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(80.0)), "chưa bơm vốn → entry_margin 100, không phải 0"
    assert parts == _parts(("BTCUSDT", 80.0))


def test_saving_bobo_is_allowed_while_totos_btc_is_filled_and_funded(db, monkeypatch):
    """(e) END-TO-END: ToTo BTC filled+funded + BoBo 72 (qty 40 @ x36) with a wallet of 83 → SAVE OK."""
    from contextlib import ExitStack

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)     # required 180, filled + funded
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 36)
    _funded_plan()
    # positionRisk cannot see the coin (the exact production symptom) → ledger decides.
    seen, stack, set_settings = _save_patches(monkeypatch, 83.0, wallets={})

    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "40", "leverage": 36, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, payload)

    assert error is None and result is not None, error
    assert seen["total"] == pytest.approx(_demand(72.0)), "chỉ còn BoBo 72, BTC đã bơm vốn góp 0"
    set_settings.assert_called_once()


def test_filled_and_funded_total_is_the_same_in_save_enable_and_preflight(db, monkeypatch):
    """Same state → the save path, the enable path and the scan preflight quote ONE number."""
    from contextlib import ExitStack

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)     # 180, filled + funded
    _cfg(9, "futures", "BoBo", "ETHUSDT", "40", 36)      # 72
    _funded_plan()
    _position_risk(monkeypatch, {})
    _futures_keys(monkeypatch)
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)

    # 1) one shared helper → 72.08 for the pair.
    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(72.0))
    assert parts == _parts(("BTCUSDT", 0.0), ("ETHUSDT", 72.0))

    # 2) enable path (agent enable gate) uses the same number.
    seen = _wallet(monkeypatch, 83.0)
    assert analyze._agent_enable_capital_block(9, "futures", "BTCUSDT,ETHUSDT") is None
    assert seen["total"] == pytest.approx(_demand(72.0))

    # 3) scan preflight: nothing is held back for ToTo → BoBo's ETH scan runs.
    monkeypatch.setattr(binance_executor, "validate_api_credentials",
                        lambda keys, markets: {x: {"ok": True} for x in markets})
    monkeypatch.setattr(binance_executor, "verify_order_balance",
                        lambda *a, **k: {"available": 83.0})
    monkeypatch.setattr(analyze, "get_auto_scan_market_settings",
                        lambda uid, market: {"symbol": "BTCUSDT,ETHUSDT"})
    assert analyze._autoscan_balance_preflight(9, "futures", "ETHUSDT") is None

    # 4) the save message quotes the SAME computation (no "BTCUSDT=60" anymore).
    _seen, stack, set_settings = _save_patches(monkeypatch, 55.0, wallets={})
    payload = {"market": "futures", "agent": "BoBo", "symbol": "ETH",
               "qty": "40", "leverage": 36, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, payload)
    assert result is None, "ví55 < 72 → phải chặn"
    assert error is not None and "72" in error, error
    assert "60" not in error, f"không còn phần dự phòng ảo của BTC trong thông báo: {error}"
    set_settings.assert_not_called()


def test_margin_topup_marks_the_plan_funded_and_unblocks_the_next_agent(db, monkeypatch):
    """The top-up writes `margin_funded=1` → the same plan stops reserving entry margin."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "40", 36)            # 72
    _live_plan(9, "BTCUSDT", "futures", "futu-btc-topup",
               intent="placed", entry_filled=1, executed_qty=0.05, margin_funded=0)
    _position_risk(monkeypatch, {})
    _futures_keys(monkeypatch)

    # Before the top-up: only the entry margin is inside the position → 80 + 72 = 152.
    total, _before_parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(152.0))

    # The recovery loop tops the ISOLATED margin up to the target (180) and flags the plan.
    monkeypatch.setattr(binance_executor, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a: False)
    monkeypatch.setattr(binance_executor, "signed_request",
                        lambda *a, **k: [{"symbol": "BTCUSDT", "positionSide": "BOTH",
                                          "isolatedWallet": "180", "positionAmt": "0.7"}])
    monkeypatch.setattr(analyze.time, "sleep", lambda *_: None)
    result = analyze._futures_topup_isolated_margin(9, ("key", "secret"), "futu-btc-topup")
    assert "đủ vốn" in result["reason"], result

    with sqlite3.connect(analyze.DB_PATH) as conn:
        assert conn.execute(
            "SELECT margin_funded FROM auto_scan_signals WHERE plan_id='futu-btc-topup'"
        ).fetchone()[0] == 1

    # Now the whole requirement sits inside the position → only BoBo's 72 remains.
    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT", "ETHUSDT"], keys=("key", "secret"))
    assert total == pytest.approx(_demand(72.0))
    assert parts == _parts(("BTCUSDT", 0.0), ("ETHUSDT", 72.0))


# ─── PARTIAL-FILL row of the capital truth table ─────────────────────────────────────


def _half_filled_plan(user_id=9, symbol="BTCUSDT", plan_id="futu-btc-half",
                      margin_funded=0):
    """ToTo BTC 100 @ x36: 50% executed, entry NOT fully filled, top-up still pending."""
    _live_plan(user_id, symbol, "futures", plan_id, intent="partially_filled",
               entry_filled=0, executed_qty=50, margin_funded=margin_funded,
               order_status="PARTIALLY_FILLED")


def test_partial_fill_reserves_the_whole_entry_margin(db, monkeypatch):
    """(i) 50% filled + margin_funded=0 + positionRisk shows the filled half (50) → reserved 100, need 80."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)     # required 180, entry margin 100
    _half_filled_plan()
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 50.0, "unrealized": 0.0, "has_position": True}})
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(80.0)), "reserved 100 (không phải 50) → need 180 − 100"
    assert _reserve(180.0, total) == pytest.approx(100.0), "reserved = max(50, 100) = 100"
    assert parts == _parts(("BTCUSDT", 80.0))
    assert invalid == []
    # The ledger evidence is classified as PARTIAL (not funded): the top-up never ran.
    funded, partial, funded_partial = analyze._capital_ledger_fill_states(9, "futures")
    assert partial == {"BTCUSDT"}, "entry chỉ khớp một phần → partial (chưa funded)"
    assert funded == set() and funded_partial == set()


def test_partial_fill_without_position_risk_row_keeps_the_entry_margin(db, monkeypatch):
    """(ii) same partial fill, positionRisk has NOTHING for the coin → entry_margin = 100 → need 80."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _half_filled_plan()
    calls = _position_risk(monkeypatch, {})              # empty payload: no row for BTCUSDT
    _futures_keys(monkeypatch)

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))

    assert total == pytest.approx(_demand(80.0)), "180 − 100 (ký quỹ entry) = 80, không phải 0"
    assert _reserve(180.0, total) == pytest.approx(100.0), "reserved = entry_margin = 100"
    assert parts == _parts(("BTCUSDT", 80.0))
    assert invalid == []
    assert calls["n"] == 1, "vẫn đọc positionRisk đúng1 lần"


def test_partial_fill_manually_funded_contributes_nothing(db, monkeypatch):
    """(iii) 50% filled but margin_funded=1 (user topped the partial position up) → reserved 180, need 0."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _half_filled_plan(margin_funded=1)
    # positionRisk still reports only the filled half (50): the ledger wins, the money
    # was topped up INTO the position and the coin holds its whole requirement.
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 50.0, "unrealized": 0.0, "has_position": True}})
    _futures_keys(monkeypatch)

    detail: dict = {}
    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"), detail=detail)

    assert total == pytest.approx(_demand(0.0)), "FILLED + funded → need 0, không phải 110"
    assert 180.0 - total == pytest.approx(180.0), "reserved = required = 180"
    assert parts == _parts(("BTCUSDT", 0.0))
    assert invalid == []
    funded, partial, funded_partial = analyze._capital_ledger_fill_states(9, "futures")
    assert funded == {"BTCUSDT"}, "FILLED + margin_funded=1 → funded"
    assert partial == set(), "đã bơm vốn → không còn là partial-fill"
    assert funded_partial == {"BTCUSDT"}, "entry chỉ khớp một phần rồi được bơm tay"
    # `_capital_partial_fill_symbols` is gone: `funded_partial` (the third element of
    # `_capital_ledger_fill_states`) is the ONE statement of "partial, funded by hand", and
    # the row it produces is what keeps the reserve at the WHOLE requirement — the position
    # is smaller than the commitment, so its equity (50) must not be read as the hold.
    assert detail["BTCUSDT"]["required"] == pytest.approx(180.0)
    assert detail["BTCUSDT"]["reserved"] == pytest.approx(180.0), \
        "funded_partial → reserved = required, không phải equity 50"
    assert detail["BTCUSDT"]["need"] == pytest.approx(0.0)


# ─── PRODUCTION BUG: a plan whose agent is switched OFF must never be counted ────────
#
# Owner-reported (money): Spot wallet 33 USDT. MiMi buys 30 USDT of XAUTUSDT → the save
# is REJECTED with "Tổng vốn cần 40 USDT (XAUTUSDT=30, ETHUSDT=10)" because KiKi's 10 USDT
# ETH plan is still summed in — while KiKi's agent is TURNED OFF.
#
# The enabled roster is NOT a new flag: `auto_scan_market_settings.user_enabled` is the tab
# intent and `auto_scan_market_settings.symbol` is the comma list of the coins whose agent is
# ticked in the Mini App (the same list `agent_selection_allows` guards every order with, and
# the same one `_read_agent_plans` paints "Nghỉ ngơi" from). A coin of an unticked agent that
# is still in that list (the disable path keeps the old coin list) must not spend money.
#
# Spot/Futures reservation note: a LIVE plan of a genuinely ENABLED agent already contributes
# 0 need (Spot: the locked quote part; Futures: `required / 1.8`), so the 10 USDT that used to
# leak into the total was the *configured* plan of the disabled agent — the disabled case
# below therefore still holds a live ETH row (it must be ignored either way), while the
# enabled case (which must be counted in full) is the same DB state minus that row.


def _session(user_id: int, market: str, symbols: str, *, user_enabled: int = 1) -> None:
    """``auto_scan_market_settings`` = tab intent + the coins of the TICKED agents (the ON/OFF source)."""
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auto_scan_market_settings"
            "(user_id,market,chat_id,enabled,symbol,night_resume,qty,leverage,tp1_share,"
            " user_enabled,selection_epoch,updated_at) "
            "VALUES (?,?,?,?,?,0,'',0,0.8,?,1,'2026-11-01T00:00:00+00:00')",
            (user_id, market, user_id, 1 if user_enabled else 0, symbols, user_enabled),
        )
        conn.commit()


def _reset_capital_warned() -> None:
    """Clear the capital layer's process-wide "log once" guard.

    The guard lives in ``core.analyze_capital`` (``analyze._CAPITAL_WARNED`` is only a
    re-exported reference to the same set), so it has to be cleared IN PLACE — rebinding the
    name on the facade would leave the real set untouched and any log-contract assertion
    would then depend on the order the suite happens to run in.
    """
    from core.analyze_capital import _CAPITAL_WARNED

    _CAPITAL_WARNED.clear()


def _save_env(monkeypatch, wallet_available):
    """Everything ``_save_agent_settings`` touches OUTSIDE the DB.

    ``get_auto_scan_market_settings`` is deliberately NOT patched: the enabled roster must be
    read from the real session row the fixture seeded, exactly like production.
    """
    from unittest.mock import MagicMock, patch

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    _reset_capital_warned()
    _futures_keys(monkeypatch)
    seen = _wallet(monkeypatch, wallet_available)
    set_settings = MagicMock()
    stack = [
        patch("api.server._read_api_permissions",
              return_value={"futures": True, "spot": True}),
        patch("core.analyze.check_binance_symbol",
              side_effect=lambda raw, market: (
                  True, f"{str(raw).strip().upper()}"
                        f"{'' if str(raw).strip().upper().endswith('USDT') else 'USDT'}")),
        patch("core.analyze.get_binance_symbols",
              return_value=frozenset({"XAUTUSDT", "ETHUSDT", "BTCUSDT"})),
        patch("core.analyze.auto_scan_min_order_infos",
              return_value=[{"usdt_min": 5.0}]),
        patch("core.analyze.set_miniapp_agent_settings", new=set_settings),
        patch("core.analyze.save_auto_scan_market_config", new=MagicMock()),
        patch("core.analyze.get_active_agent_plan_snapshot", return_value=None),
    ]
    return seen, stack, set_settings


def _mimi_kiki_spot():
    """MiMi 30 USDT XAUTUSDT (the save being attempted) + KiKi 10 USDT ETHUSDT."""
    _cfg(9, "spot", "MiMi", "XAUTUSDT", "30", 1)     # Spot: required = qty = 30
    _cfg(9, "spot", "KiKi", "ETHUSDT", "10", 1)      # Spot: required = qty = 10


def _totofutures():
    """Same shape on the Futures tab (its roster is ToTo/BoBo/…): x1 → required = qty."""
    _cfg(9, "futures", "ToTo", "XAUTUSDT", "30", 1)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "10", 1)


def test_spot_disabled_agent_plan_is_not_counted_so_the_save_is_allowed(db, monkeypatch, capsys):
    """(a) Spot wallet 33: MiMi 30 XAUTUSDT + KiKi OFF with a live 10 USDT ETH plan → total 30 = ALLOWED."""
    from contextlib import ExitStack

    _mimi_kiki_spot()
    # A plan placed while KiKi was still ON: `intent_status` stays 'placed' after the user
    # switches her agent off, so the ledger alone cannot tell it is off.
    _live_plan(9, "ETHUSDT", "spot", "spot-eth-kiki", intent="placed",
               qty="10", leverage=1, agent="KiKi")
    # Agents OFF: `user_enabled=0` is the tab intent every card is painted "Nghỉ ngơi" from,
    # and the disable path KEEPS the old coin list ("XAUTUSDT,ETHUSDT") — that stale list is
    # exactly what the save path still evaluates.
    _session(9, "spot", "XAUTUSDT,ETHUSDT", user_enabled=0)
    _reset_capital_warned()   # the "log once" guard is per-process
    assert analyze._enabled_agent_names(9, "spot") == set()
    assert analyze._disabled_agent_symbols(9, "spot") == {"XAUTUSDT", "ETHUSDT"}

    total, parts, invalid = analyze.capital_needs(
        9, "spot", ["XAUTUSDT", "ETHUSDT"], {"XAUTUSDT": ("30", 1)},
        keys=("key", "secret"), always_count=["XAUTUSDT"])

    assert total == pytest.approx(_demand(30.0)), "KiKi tắt → 10 USDT ETH không được cộng vào"
    assert parts == _parts(("XAUTUSDT", 30.0)), "ETHUSDT phải biến mất khỏi tổng"
    assert invalid == []
    assert "agent đang TẮT" in capsys.readouterr().out

    # The whole save path (layer 1 + layer 2) must let it through against a 33 USDT wallet.
    seen, stack, set_settings = _save_env(monkeypatch, 33.0)
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, {
            "market": "spot", "agent": "MiMi", "symbol": "XAUT",
            "qty": "30", "tp1_percent": "50",
        })

    assert error is None, error
    assert result is not None and result["symbol"] == "XAUTUSDT"
    assert seen["total"] == pytest.approx(_demand(30.0)), "total gửi tới verify_order_balance = 30"
    set_settings.assert_called_once()


def test_spot_disabled_kiki_alone_is_dropped_from_the_stale_session(db, monkeypatch):
    """(a2) MiMi ON, KiKi's agent OFF: her coin is no longer ticked, a stale ETH coin must not count."""
    from contextlib import ExitStack

    _mimi_kiki_spot()
    _live_plan(9, "ETHUSDT", "spot", "spot-eth-kiki", intent="placed",
               qty="10", leverage=1, agent="KiKi")
    _session(9, "spot", "XAUTUSDT")                  # only MiMi is ticked
    _reset_capital_warned()

    assert analyze._enabled_agent_names(9, "spot") == {"MiMi"}
    assert analyze._disabled_agent_symbols(9, "spot") == {"ETHUSDT"}
    # Even when a stale caller still passes the old coin, the disabled agent's plan is dropped.
    total, parts, _invalid = analyze.capital_needs(
        9, "spot", ["XAUTUSDT", "ETHUSDT"], {"XAUTUSDT": ("30", 1)},
        keys=("key", "secret"), always_count=["XAUTUSDT"])
    assert total == pytest.approx(_demand(30.0))
    assert parts == _parts(("XAUTUSDT", 30.0))

    # The reported production flow: MiMi ON (tab on, only her coin ticked), wallet 33 USDT.
    # KiKi's 10 USDT ETH must not appear anywhere in the rejection message — there is none.
    seen, stack, set_settings = _save_env(monkeypatch, 33.0)
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, {
            "market": "spot", "agent": "MiMi", "symbol": "XAUT",
            "qty": "30", "tp1_percent": "50",
        })

    assert error is None, error
    assert result is not None and result["symbol"] == "XAUTUSDT"
    assert seen["total"] == pytest.approx(_demand(30.0))
    assert "10" not in str(error or "")
    set_settings.assert_called_once()


def test_spot_enabled_agent_plan_is_counted_and_blocks_the_save(db, monkeypatch):
    """(b) Same but KiKi ENABLED (10 USDT ETH counted) → total 40 > 33 → BLOCKED, message quotes both."""
    from contextlib import ExitStack

    _mimi_kiki_spot()
    _session(9, "spot", "XAUTUSDT,ETHUSDT")          # both agents ticked → KiKi ON
    assert analyze._disabled_agent_symbols(9, "spot") == set()
    assert analyze._enabled_agent_names(9, "spot") == {"MiMi", "KiKi"}

    total, parts, _invalid = analyze.capital_needs(
        9, "spot", ["XAUTUSDT", "ETHUSDT"], {"XAUTUSDT": ("30", 1)},
        keys=("key", "secret"), always_count=["XAUTUSDT"])
    assert total == pytest.approx(_demand(40.0)), "agent BẬT → vẫn phải cộng 10 USDT của KiKi"
    assert parts == _parts(("XAUTUSDT", 30.0), ("ETHUSDT", 10.0))

    seen, stack, set_settings = _save_env(monkeypatch, 33.0)
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, {
            "market": "spot", "agent": "MiMi", "symbol": "XAUT",
            "qty": "30", "tp1_percent": "50",
        })

    assert result is None and error is not None
    assert "Tổng vốn cần 40" in error
    assert "XAUTUSDT=30" in error and "ETHUSDT=10" in error
    assert seen["total"] == pytest.approx(_demand(40.0))
    set_settings.assert_not_called()


def test_futures_disabled_agent_plan_is_not_counted(db, monkeypatch, capsys):
    """(c1) Futures wallet 33: ToTo 30 XAUTUSDT + BoBo OFF 10 USDT ETH → total 30, save ALLOWED."""
    from contextlib import ExitStack

    _totofutures()
    _live_plan(9, "ETHUSDT", "futures", "futu-eth-bobo", intent="placed",
               qty="10", leverage=1, agent="BoBo")
    _session(9, "futures", "XAUTUSDT,ETHUSDT", user_enabled=0)   # agents OFF, stale coin list
    _position_risk(monkeypatch, {})                  # no position held for either coin
    _reset_capital_warned()
    assert analyze._enabled_agent_names(9, "futures") == set()

    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["XAUTUSDT", "ETHUSDT"], {"XAUTUSDT": ("30", 1)},
        keys=("key", "secret"), always_count=["XAUTUSDT"])
    assert total == pytest.approx(_demand(30.0))
    assert parts == _parts(("XAUTUSDT", 30.0))
    assert invalid == []
    assert "agent đang TẮT" in capsys.readouterr().out

    seen, stack, set_settings = _save_env(monkeypatch, 33.0)
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, {
            "market": "futures", "agent": "ToTo", "symbol": "XAUT",
            "qty": "30", "leverage": 1, "tp1_percent": "50",
        })
    assert error is None, error
    assert result is not None
    assert seen["total"] == pytest.approx(_demand(30.0))
    set_settings.assert_called_once()


def test_futures_enabled_agent_plan_is_counted_and_blocks_the_save(db, monkeypatch):
    """(c2) Same on Futures with BoBo ENABLED → total 40 > 33 → BLOCKED quoting both."""
    from contextlib import ExitStack

    _totofutures()
    _session(9, "futures", "XAUTUSDT,ETHUSDT")
    _position_risk(monkeypatch, {})
    assert analyze._enabled_agent_names(9, "futures") == {"ToTo", "BoBo"}

    total, parts, _invalid = analyze.capital_needs(
        9, "futures", ["XAUTUSDT", "ETHUSDT"], {"XAUTUSDT": ("30", 1)},
        keys=("key", "secret"), always_count=["XAUTUSDT"])
    assert total == pytest.approx(_demand(40.0))
    assert parts == _parts(("XAUTUSDT", 30.0), ("ETHUSDT", 10.0))

    seen, stack, set_settings = _save_env(monkeypatch, 33.0)
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, {
            "market": "futures", "agent": "ToTo", "symbol": "XAUT",
            "qty": "30", "leverage": 1, "tp1_percent": "50",
        })
    assert result is None and error is not None
    assert "Tổng vốn cần 40" in error
    assert "XAUTUSDT=30" in error and "ETHUSDT=10" in error
    assert seen["total"] == pytest.approx(_demand(40.0))
    set_settings.assert_not_called()


def test_agent_beyond_the_admin_agent_count_is_not_counted(db, monkeypatch):
    """(d) agent_count=1 → only MiMi may run: KiKi (ticked but over quota) is excluded too."""
    _mimi_kiki_spot()
    analyze.set_agent_count(1)                       # Spot roster: ("MiMi",) only
    _session(9, "spot", "XAUTUSDT,ETHUSDT")          # her coin is still in the session list

    assert analyze._enabled_agent_names(9, "spot") == {"MiMi"}
    assert analyze._disabled_agent_symbols(9, "spot") == {"ETHUSDT"}

    total, parts, _invalid = analyze.capital_needs(
        9, "spot", ["XAUTUSDT", "ETHUSDT"], {"XAUTUSDT": ("30", 1)},
        keys=("key", "secret"), always_count=["XAUTUSDT"])
    assert total == pytest.approx(_demand(30.0)), "agent ngoài hạn mức agent_count không tiêu tiền"
    assert parts == _parts(("XAUTUSDT", 30.0))


def test_spot_card_lock_ignores_the_disabled_agent_plan(db, monkeypatch):
    """The Spot card (``_apply_agent_balance_lock`` → ``capital_needs``) inherits the exclusion."""
    from unittest.mock import patch

    _mimi_kiki_spot()
    agents = [
        {"name": "MiMi", "symbol": "XAUTUSDT", "state": "Đang quét",
         "qty": "30", "leverage": 1},
        {"name": "KiKi", "symbol": "ETHUSDT", "state": "Tạm khóa",
         "qty": "10", "leverage": 1},
    ]
    # KiKi UNTICKED: only MiMi's coin is in the enabled list, KiKi's card still carries her
    # 10 USDT ETH size (the user did not clear the config when she switched the agent off).
    _session(9, "spot", "XAUTUSDT")
    with patch("api.readers._AGENT_NEED_CACHE", {}):
        locked = m._apply_agent_balance_lock(agents, 33.0, "spot", user_id=9)
    # KiKi is OFF → her 10 USDT is not reserved, so MiMi's 30 fits the 33 USDT wallet.
    assert [row["state"] for row in locked] == ["Đang quét", "Tạm khóa"]

    # Same cards with KiKi ticked ON: 30 + 10 = 40 > 33 → MiMi must show "Tạm khóa".
    _session(9, "spot", "XAUTUSDT,ETHUSDT")
    with patch("api.readers._AGENT_NEED_CACHE", {}):
        enabled_rows = m._apply_agent_balance_lock(
            [dict(row) for row in agents], 33.0, "spot", user_id=9)
    assert enabled_rows[0]["state"] == "Tạm khóa"


def test_enable_gate_still_counts_the_agent_being_enabled(db, monkeypatch):
    """Enable path: the agents being enabled are ALWAYS counted (never dropped as "disabled").

    The session is OFF right now, so a naive "drop every coin of a disabled agent" would make
    the total 0 and let the enable through with no money in the wallet — fail-OPEN. The gate
    must still ask for MiMi's 30 USDT and block a 20 USDT wallet.
    """
    _mimi_kiki_spot()
    _session(9, "spot", "XAUTUSDT,ETHUSDT", user_enabled=0)
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    # The gate stops at "no API key" before it ever quotes a total, so the wallet
    # comparison below needs a connected key (the real key store has none in tests).
    _futures_keys(monkeypatch)

    seen = _wallet(monkeypatch, 20.0)                # too small for 30
    error = analyze._agent_enable_capital_block(9, "spot", "XAUTUSDT")
    assert error is not None, "ví 20 < 30 → phải chặn bật agent"
    assert seen["total"] == pytest.approx(_demand(30.0)), "coin đang bật luôn được tính"

    _wallet(monkeypatch, 33.0)                       # exactly enough
    _reset_capital_warned()
    assert analyze._agent_enable_capital_block(9, "spot", "XAUTUSDT") is None


def test_scan_preflight_ignores_the_disabled_agent_plan(db, monkeypatch):
    """Scan preflight: the OTHER agents' need excludes a disabled agent's plan."""
    _mimi_kiki_spot()
    _session(9, "spot", "XAUTUSDT,ETHUSDT", user_enabled=0)   # stale list, agents OFF
    _futures_keys(monkeypatch)
    monkeypatch.setattr(binance_executor, "validate_api_credentials",
                        lambda keys, markets: {x: {"ok": True} for x in markets})
    monkeypatch.setattr(binance_executor, "verify_order_balance",
                        lambda *a, **k: {"available": 33.0})
    _reset_capital_warned()

    # Wallet 33 covers MiMi's own 30. With KiKi's disabled 10 reserved it read 23 < 30 → blocked.
    assert analyze._autoscan_balance_preflight(9, "spot", "XAUTUSDT") is None


# ─── PRODUCTION BUG: the Config Drawer preview IS the save gate ─────────────────────
#
# Owner-reported (money): agent ToTo holds ONE futures order whose reserve + volume = 180 and
# the position is at a LOSS. He opens "Thay đổi", sets x20 / capital 200 → "Tổng vốn yêu cầu"
# correctly shows 360 (200 × 1.8), but the RED error under "Khối lượng mỗi lệnh" said he only
# needed to add 220 = 320 − 100, where 100 came from the DRAWER's own `reserved` estimate
# (`agent.volume`, or `locked / 2` on Spot). With the position at a loss the exchange holds
# `equity = isolatedWallet + unRealizedProfit` (e.g. 60), so the real shortfall is
# `320 − 60 = 260`: the drawer under-stated the money and a wallet that could NOT cover the
# change was still allowed to save.
#
# The fix: one server function (`analyze.capital_save_plan`) computes `required`, `reserved`,
# `need` and the message for BOTH `GET /api/capital-preview` (what the drawer paints) and
# `_save_agent_settings` (what decides). The tests below pin that they agree for the same
# candidate, including a losing position.


def _losing_funded_position(monkeypatch, equity_isolated=100.0, unrealized=-40.0):
    """ToTo BTC 100 @ x36: FILLED + topped up, now at a LOSS (equity < 180)."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)      # required 180, entry margin 100
    _funded_plan()
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": equity_isolated, "unrealized": unrealized,
                    "has_position": True}})
    _futures_keys(monkeypatch)


def test_preview_of_the_stored_config_uses_the_equity_of_the_losing_position(db, monkeypatch):
    """Current config 100@x36, wallet 140 with −40 unrealised (equity 100) → need 80."""
    _losing_funded_position(monkeypatch, equity_isolated=140.0, unrealized=-40.0)

    plan = analyze.capital_save_plan(9, "futures", "ToTo", "BTCUSDT", "100", 36)

    assert plan["required"] == pytest.approx(180.0)
    assert plan["reserved"] == pytest.approx(100.0), "equity, not the configured volume"
    assert plan["need"] == pytest.approx(_demand(80.0))
    # A9/A11: the fragment carries the CENTS of the printed demand, so the headline
    # (`_capital_amount_text(need)`) and `sum(parts)` can never disagree.
    assert plan["parts"] == [{
        "symbol": "BTCUSDT", "required": 180.0, "reserved": 100.0,
        "need": pytest.approx(_demand(80.0)), "text": "BTCUSDT=80.08",
    }]
    assert plan["message"].startswith("Tổng vốn cần 80.08 USDT (BTCUSDT=80.08)"), plan["message"]


def test_preview_need_is_required_minus_equity_never_minus_the_volume(db, monkeypatch):
    """The reported scenario: x36 / capital 200 on a losing position → need = 360 − equity."""
    _losing_funded_position(monkeypatch, equity_isolated=100.0, unrealized=-40.0)

    plan = analyze.capital_save_plan(9, "futures", "ToTo", "BTCUSDT", "200", 36)

    assert plan["required"] == pytest.approx(360.0), "200 × max(1, 36 × 5%)"
    assert plan["reserved"] == pytest.approx(60.0), "equity = 100 − 40"
    assert plan["need"] == pytest.approx(_demand(300.0)), "360 − 60 (equity)"
    assert plan["parts"][0]["text"] == "BTCUSDT=300.3", "A9/A11: the printed demand, cents included"
    # …and a flat position (no loss) reports the same 360 − 100 = 260 the owner saw only by luck.
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 100.0, "unrealized": 0.0, "has_position": True}})
    flat = analyze.capital_save_plan(9, "futures", "ToTo", "BTCUSDT", "200", 36)
    assert flat["reserved"] == pytest.approx(100.0)
    assert flat["need"] == pytest.approx(_demand(260.0))


def test_preview_equals_the_save_gate_for_the_same_candidate(db, monkeypatch):
    """Losing position + a second enabled agent: the preview quotes the save's exact number."""
    from contextlib import ExitStack

    _losing_funded_position(monkeypatch, equity_isolated=100.0, unrealized=-40.0)
    _cfg(9, "futures", "BoBo", "ETHUSDT", "100", 36)      # required 180 → demand 180.18
    _session(9, "futures", "BTCUSDT,ETHUSDT")             # both agents ON (layer 2 runs)
    holdings = {"BTCUSDT": {"isolated_wallet": 100.0, "unrealized": -40.0,
                            "has_position": True}}
    seen, stack, set_settings = _save_patches(monkeypatch, _demand(360.0), wallets=holdings)

    candidate = {"market": "futures", "agent": "ToTo", "symbol": "BTC",
                 "qty": "200", "leverage": 36, "tp1_percent": "50"}
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        plan = analyze.capital_save_plan(9, "futures", "ToTo", "BTCUSDT", "200", 36)
        error, result = m._save_agent_settings(9, dict(candidate))

    # ToTo 300 (360 − equity 60) + BoBo 180 (nothing held) = 480.48 with the R3 fee buffer.
    assert plan["enabled"] is True
    assert plan["need"] == pytest.approx(_demand(480.0))
    assert plan["texts"] == ["BTCUSDT=300.3", "ETHUSDT=180.18"]
    assert seen["total"] == pytest.approx(plan["need"]), \
        "giao diện và cổng lưu phải hỏi ví ĐÚNG một con số"
    assert result is None and error is not None
    assert error.startswith(plan["message"]), f"{error!r} vs {plan['message']!r}"
    assert "Tổng vốn cần 480.48 USDT (BTCUSDT=300.3, ETHUSDT=180.18)" in error
    set_settings.assert_not_called()

    # Same candidate, wallet that covers the preview number → the save goes through.
    seen2, stack2, set_settings2 = _save_patches(monkeypatch, plan["need"], wallets=holdings)
    with ExitStack() as ctx:
        for patcher in stack2:
            ctx.enter_context(patcher)
        error2, result2 = m._save_agent_settings(9, dict(candidate))
    assert error2 is None and result2 is not None, error2
    assert seen2["total"] == pytest.approx(plan["need"])
    set_settings2.assert_called_once()


def test_preview_endpoint_route_answers_the_save_numbers(db, monkeypatch):
    """`GET /api/capital-preview` is wired to the same function (no second formula)."""
    import io
    from urllib.parse import urlparse

    _losing_funded_position(monkeypatch)
    # The wallet the preview compares (A13: the same live `_read_balance` the save uses).
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (1000.0, "ok"))

    handler = m.Handler.__new__(m.Handler)
    handler.command = "GET"
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = type("W", (), {"write": lambda self, b: None})()
    handler.client_address = ("127.0.0.1", 1)
    sent: dict = {}
    handler._send = lambda status, payload, *a, **k: sent.update(status=status, payload=payload)
    monkeypatch.setattr(m, "_validate_init_data", lambda raw: 9)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    monkeypatch.setattr(analyze, "check_binance_symbol",
                        lambda raw, market: (True, "BTCUSDT"))

    handler.path = "/api/capital-preview?market=futures&agent=ToTo&symbol=BTC&qty=200&leverage=36"
    handler._api_get(urlparse(handler.path))

    assert sent["status"] == 200, sent
    payload = sent["payload"]
    assert payload["symbol"] == "BTCUSDT"
    assert payload["required"] == pytest.approx(360.0)
    assert payload["reserved"] == pytest.approx(60.0)
    assert payload["need"] == pytest.approx(_demand(300.0))
    assert payload["blocked"] is False, payload
    assert payload["message"].startswith("Tổng vốn cần 300.3 USDT (BTCUSDT=300.3)"), payload
    assert payload["parts"][0]["text"] == "BTCUSDT=300.3"

    # A coin the exchange list does not know is a 400, never a silent "0 needed".
    monkeypatch.setattr(analyze, "get_binance_symbols",
                        lambda market, refresh=False: frozenset({"BTCUSDT"}))
    monkeypatch.setattr(analyze, "check_binance_symbol",
                        lambda raw, market: (False, str(raw).upper()))
    handler.path = "/api/capital-preview?market=futures&agent=ToTo&symbol=L&qty=200&leverage=36"
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 400, sent


def test_market_rows_carry_the_servers_capital_numbers(db, monkeypatch):
    """/api/market rows expose required/reserved/need for the STORED config (item 1)."""
    from api import readers

    _losing_funded_position(monkeypatch)
    rows = [{"name": "ToTo", "symbol": "BTCUSDT", "state": "Long", "qty": "100"}]

    with_test_map = readers._agent_capital_map(9, "futures", ["BTCUSDT"])
    assert with_test_map["BTCUSDT"]["required"] == pytest.approx(180.0)
    assert with_test_map["BTCUSDT"]["reserved"] == pytest.approx(60.0)
    assert with_test_map["BTCUSDT"]["need"] == pytest.approx(_demand(120.0))

    enriched = m._attach_agent_capital(rows, "futures", 9)
    assert enriched[0]["required"] == pytest.approx(180.0)
    assert enriched[0]["reserved"] == pytest.approx(60.0)
    assert enriched[0]["need"] == pytest.approx(_demand(120.0))
    assert enriched[0]["capital_parts"] == [{
        "symbol": "BTCUSDT", "required": 180.0, "reserved": 60.0,
        "need": pytest.approx(_demand(120.0)), "text": "BTCUSDT=120.12",
    }]

    # A coin the server cannot score emits explicit nulls — never a fabricated 0.
    empty = m._attach_agent_capital([{"name": "NiNi", "symbol": ""}], "futures", 9)
    assert empty[0]["required"] is None and empty[0]["need"] is None


# ─── The owner's scenario, end to end: preview == save for a LOSING funded position ───────────


def test_owner_scenario_preview_equals_the_save_for_a_losing_funded_position(db, monkeypatch):
    """`capital_save_plan` (preview) and `_save_agent_settings` (gate) demand the same 300.3."""
    from contextlib import ExitStack

    _losing_funded_position(monkeypatch, equity_isolated=140.0, unrealized=-80.0)
    holdings = {"BTCUSDT": {"isolated_wallet": 140.0, "unrealized": -80.0,
                            "has_position": True}}

    plan = analyze.capital_save_plan(9, "futures", "ToTo", "BTCUSDT", "200", 36)
    assert plan["required"] == pytest.approx(360.0), "200 × max(1, 36 × 5 %)"
    assert plan["reserved"] == pytest.approx(60.0), "equity 140 − 80, KHÔNG phải volume 100"
    assert plan["need"] == pytest.approx(_demand(300.0)), "360 − 60 (equity)"
    assert plan["parts"][0]["text"] == "BTCUSDT=300.3"
    assert plan["need"] > 220.0

    candidate = {"market": "futures", "agent": "ToTo", "symbol": "BTC",
                 "qty": "200", "leverage": 36, "tp1_percent": "50"}
    # A wallet of exactly the OLD 220 → the save rejects, quoting the preview's number.
    seen, stack, set_settings = _save_patches(
        monkeypatch, 220.0, wallets=holdings, session="BTCUSDT")
    with ExitStack() as ctx:
        for patcher in stack:
            ctx.enter_context(patcher)
        error, result = m._save_agent_settings(9, dict(candidate))
    assert result is None and error is not None, error
    assert seen["total"] == pytest.approx(plan["need"]), \
        "cổng lưu phải hỏi ví ĐÚNG con số mà drawer đang hiển thị"
    assert f"{plan['need']:.2f}" in error or plan["parts"][0]["text"] in error, error
    set_settings.assert_not_called()

    # …and a wallet of exactly the preview's need goes through (one number, both readers).
    seen2, stack2, set_settings2 = _save_patches(
        monkeypatch, plan["need"], wallets=holdings, session="BTCUSDT")
    with ExitStack() as ctx:
        for patcher in stack2:
            ctx.enter_context(patcher)
        error2, result2 = m._save_agent_settings(9, dict(candidate))
    assert error2 is None and result2 is not None, error2
    assert seen2["total"] == pytest.approx(plan["need"])
    set_settings2.assert_called_once()


def test_preview_endpoint_reports_the_wallet_and_the_spot_mode(db, monkeypatch):
    """`/api/capital-preview` completes the drawer's contract: `balance` (+ Spot `mode`)."""
    import io
    from urllib.parse import urlparse

    _losing_funded_position(monkeypatch)
    # A13 — the preview reads the wallet with `_read_balance` (the live
    # `/fapi/v2/account.availableBalance` / Spot `free` read `verify_order_balance` compares),
    # NOT with the 3 s cached card read: that one answers `None` when its cache is cold, and a
    # preview built on it could paint an unverified config as affordable.
    monkeypatch.setattr(m, "_read_balance_cached",
                        lambda uid, market: (_ for _ in ()).throw(
                            AssertionError("preview must not use the cached card read")))
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (366.0, "ok"))

    handler = m.Handler.__new__(m.Handler)
    handler.command = "GET"
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = type("W", (), {"write": lambda self, b: None})()
    handler.client_address = ("127.0.0.1", 1)
    sent: dict = {}
    handler._send = lambda status, payload, *a, **k: sent.update(status=status, payload=payload)
    monkeypatch.setattr(m, "_validate_init_data", lambda raw: 9)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    monkeypatch.setattr(analyze, "check_binance_symbol",
                        lambda raw, market: (True, "BTCUSDT"))

    handler.path = "/api/capital-preview?market=futures&agent=ToTo&symbol=BTC&qty=200&leverage=36"
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 200, sent
    payload = sent["payload"]
    # The wallet the save gate compares (`/fapi/v2/account.availableBalance`) — the drawer
    # uses it while its own 3 s poll has no value yet.
    assert payload["balance"] == pytest.approx(366.0)
    assert payload["need"] == pytest.approx(_demand(300.0))
    assert payload["blocked"] is False, payload
    assert payload["mode"] is None, "Futures has no «Chế độ»"

    # Spot: the candidate's mode is echoed and never moves the numbers (scored at x1).
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (120.0, "ok"))
    handler.path = ("/api/capital-preview?market=spot&agent=MiMi&symbol=BTC"
                    "&qty=250&leverage=50&mode=short")
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 200, sent
    payload = sent["payload"]
    assert payload["mode"] == "short"
    assert payload["required"] == pytest.approx(250.0), "Spot = plain qty, leverage ignored"
    assert payload["balance"] == pytest.approx(120.0)
    assert payload["need"] == pytest.approx(_demand(250.0))
    assert "ví hiện tại không đủ" in payload["message"]
    assert payload["blocked"] is True, "120 < 250 → the save would reject, so the preview does"
    assert payload["reason"].startswith("Tổng vốn cần 250.25 USDT (BTCUSDT=250.25)"), payload

    # A13 fail-closed: an UNREADABLE wallet is never painted as affordable.
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (None, "lỗi đọc số dư"))
    handler.path = ("/api/capital-preview?market=spot&agent=MiMi&symbol=BTC"
                    "&qty=250&leverage=50&mode=short")
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 200, sent
    payload = sent["payload"]
    assert payload["balance"] is None
    assert payload["blocked"] is True and payload["reason"] == m.CAPITAL_BALANCE_UNREADABLE_REASON

    # An unknown mode is rejected exactly like the save does.
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (120.0, "ok"))
    handler.path = ("/api/capital-preview?market=spot&agent=MiMi&symbol=BTC"
                    "&qty=250&leverage=50&mode=swing")
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 400, sent


# ─── A17: one compute per candidate per second, one budget per user ─────────────────────────


def test_preview_caches_one_compute_per_candidate_and_rate_limits(db, monkeypatch):
    """A17 — a burst of keystrokes costs ONE `capital_save_plan` (i.e. 2 positionRisk reads).

    The drawer fires a preview for every settled keystroke and for every wallet change. The
    endpoint memoises the PLAN for `CAPITAL_PREVIEW_CACHE_TTL` (1 s, keyed by
    `user/market/symbol/qty/leverage/mode`) and applies a per-second budget per user — while the
    WALLET is still read live on every call, so an unreadable wallet keeps blocking the save
    immediately (A13).
    """
    import io
    from urllib.parse import urlparse

    _losing_funded_position(monkeypatch)
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (1000.0, "ok"))
    real_plan = analyze.capital_save_plan
    calls = {"n": 0}

    def counted(*args, **kwargs):
        calls["n"] += 1
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(analyze, "capital_save_plan", counted)

    handler = m.Handler.__new__(m.Handler)
    handler.command = "GET"
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = type("W", (), {"write": lambda self, b: None})()
    handler.client_address = ("127.0.0.1", 1)
    sent: dict = {}
    handler._send = lambda status, payload, *a, **k: sent.update(status=status, payload=payload)
    monkeypatch.setattr(m, "_validate_init_data", lambda raw: 9)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    monkeypatch.setattr(analyze, "check_binance_symbol",
                        lambda raw, market: (True, "BTCUSDT"))

    handler.path = "/api/capital-preview?market=futures&agent=ToTo&symbol=BTC&qty=200&leverage=20"
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 200, sent
    first = sent["payload"]

    # Same candidate again inside the second → answered from the cache, no second compute.
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 200 and calls["n"] == 1
    assert sent["payload"]["need"] == first["need"]

    # …but the wallet is NEVER cached: an unreadable wallet blocks on the very next call.
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (None, "lỗi đọc số dư"))
    handler._api_get(urlparse(handler.path))
    assert sent["payload"]["balance"] is None
    assert sent["payload"]["blocked"] is True
    assert sent["payload"]["reason"] == m.CAPITAL_BALANCE_UNREADABLE_REASON

    # A different candidate is a different key → one more compute.
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (1000.0, "ok"))
    handler.path = "/api/capital-preview?market=futures&agent=ToTo&symbol=BTC&qty=250&leverage=20"
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 200 and calls["n"] == 2

    # The per-second budget: with N=2 the third request inside the second is a 429.
    m._reset_capital_preview_cache()
    monkeypatch.setattr(m, "CAPITAL_PREVIEW_RATE_LIMIT", 2)
    handler._api_get(urlparse(handler.path))
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 200
    handler._api_get(urlparse(handler.path))
    assert sent["status"] == 429, sent


# ─── REGRESSION: the owner's LIVE numbers (isolatedWallet 140, uPnL −100, candidate 200 @x20) ───
#
# Owner-reported (money, live VPS): agent ToTo holds ONE futures position. At the moment of the
# config change the position showed −100 USDT unrealised and the owner accounted 140 as "what the
# exchange holds for that order". Setting volume 200 (x20) made "Tổng vốn yêu cầu" show 320
# correctly, but the red line said he was short only 212 — i.e. the code had subtracted 108.
#
# By the owner's rule the real shortfall is `320 − (140 − 100) = 280`: `reserved` must be the
# EQUITY `max(0, isolatedWallet + unRealizedProfit)` = 40, never the wallet (140), never the
# configured volume (100), never `wallet − something else` (108). These tests pin 320 / 40 / 280
# at every layer that produces a `reserved`: the positionRisk row, `capital_needs` (detail),
# `capital_save_plan` (`/api/capital-preview`) and its sentence.


def test_owner_live_numbers_140_held_minus_100_loss_needs_280(db, monkeypatch):
    """isolatedWallet 140, uPnL −100, candidate 200 @x36 → required 360, reserved 40, need 320."""
    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)      # required 180 (the old config)
    _funded_plan()                                        # FILLED + already topped up
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 140.0, "unrealized": -100.0, "has_position": True}})
    _futures_keys(monkeypatch)

    # 1) the ONE definition, fed with the internal shape AND the raw positionRisk spelling.
    assert analyze.capital_position_reserved(
        {"isolated_wallet": 140.0, "unrealized": -100.0, "has_position": True}
    ) == pytest.approx(40.0)
    assert analyze.capital_position_reserved(
        {"isolatedWallet": "140", "unRealizedProfit": "-100", "positionAmt": "-0.03"}
    ) == pytest.approx(40.0)
    assert analyze.capital_position_reserved(
        {"isolatedWallet": "140", "unrealizedProfit": "-100"}
    ) == pytest.approx(40.0), "newer payloads spell it unrealizedProfit"
    # A loss bigger than the wallet is floored at 0 (never a negative reserve).
    assert analyze.capital_position_reserved(
        {"isolated_wallet": 40.0, "unrealized": -100.0}) == pytest.approx(0.0)

    # 2) capital_needs — the map every gate reads (save, enable, preflight, cards).
    detail: dict = {}
    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], {"BTCUSDT": (200, 36)}, detail=detail)
    assert detail["BTCUSDT"]["required"] == pytest.approx(360.0)
    assert detail["BTCUSDT"]["reserved"] == pytest.approx(40.0)
    assert (detail["BTCUSDT"]["required"] - detail["BTCUSDT"]["reserved"]
            == pytest.approx(320.0))
    assert detail["BTCUSDT"]["need"] == pytest.approx(_demand(320.0))
    assert total == pytest.approx(_demand(320.0)) and parts == _parts(("BTCUSDT", 320.0))
    assert invalid == []

    # 3) capital_save_plan — the payload `GET /api/capital-preview` returns and the save gate
    #    compares: required / reserved / need of the SAME scope, no second subtraction.
    plan = analyze.capital_save_plan(9, "futures", "ToTo", "BTCUSDT", "200", 36)
    assert plan["required"] == pytest.approx(360.0), "200 × max(1, 36 × 5 %)"
    assert plan["reserved"] == pytest.approx(40.0), "140 + (−100), never 140 and never 108"
    assert plan["required"] - plan["reserved"] == pytest.approx(320.0)
    assert plan["need"] == pytest.approx(_demand(320.0)), "360 − 40 (+ the R3 fee buffer)"
    assert plan["texts"] == ["BTCUSDT=320.32"]
    assert plan["message"].startswith("Tổng vốn cần 320.32 USDT (BTCUSDT=320.32)"), plan["message"]
    assert plan["need"] > 280.0 > 220.0
    assert round(320.0 - 108.0, 2) != plan["need"]


def test_owner_live_numbers_through_the_preview_endpoint(db, monkeypatch):
    """`GET /api/capital-preview` answers 360 / 40 / 320.32 for the owner's live position."""
    import io
    from urllib.parse import urlparse

    _cfg(9, "futures", "ToTo", "BTCUSDT", "100", 36)
    _funded_plan()
    _position_holdings(monkeypatch, {
        "BTCUSDT": {"isolated_wallet": 140.0, "unrealized": -100.0, "has_position": True}})
    _futures_keys(monkeypatch)
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (366.0, "ok"))

    handler = m.Handler.__new__(m.Handler)
    handler.command = "GET"
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = type("W", (), {"write": lambda self, b: None})()
    handler.client_address = ("127.0.0.1", 1)
    sent: dict = {}
    handler._send = lambda status, payload, *a, **k: sent.update(status=status, payload=payload)
    monkeypatch.setattr(m, "_validate_init_data", lambda raw: 9)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    monkeypatch.setattr(analyze, "check_binance_symbol",
                        lambda raw, market: (True, "BTCUSDT"))

    handler.path = ("/api/capital-preview?market=futures&agent=ToTo&symbol=BTC"
                    "&qty=200&leverage=36")
    handler._api_get(urlparse(handler.path))

    assert sent["status"] == 200, sent
    payload = sent["payload"]
    assert payload["required"] == pytest.approx(360.0)
    assert payload["reserved"] == pytest.approx(40.0)
    # The triple (A9): `shortfall` is gone, `required − reserved` of the printed numbers is
    # the 240 the drawer shows and `need` is that plus the R3 fee buffer.
    assert payload["required"] - payload["reserved"] == pytest.approx(320.0)
    assert payload["need"] == pytest.approx(_demand(320.0))
    assert payload["parts"][0]["text"] == "BTCUSDT=320.32"
    assert "BTCUSDT=320.32" in payload["message"]
    assert payload["blocked"] is False, payload



