"""R3 — the wallet demand carries the TAKER FEE and is rounded UP to the symbol step.

`specifications/UD/capital_invariant.md` §3 (R3) and §6 (HOLE 7 / HOLE 8).

The suite pins the two exchange reads globally (``tests/conftest.py``) so every other test can
state its numbers offline. This module is the opposite: it puts the REAL readers back and drives
them with mocked endpoints, pinning

  * which endpoint/field each market is read from (Futures ``/fapi/v1/commissionRate`` →
    ``takerCommissionRate``; Spot ``/api/v3/account/commission`` → ``standardCommission.taker``,
    falling back to ``/api/v3/account`` → ``commissionRates.taker``);
  * the 10-minute cache and the log-once behaviour;
  * the fail-safe direction: an unreadable fee is 0.1 % (never 0) and an unreadable/too-coarse
    step is 1e-8 (never "no rounding needed"), so the demand can only be too HIGH, never low;
  * that the enable gate, the config save, the scan preflight and the Mini App card all ask the
    wallet for that same number.
"""

import math

import pytest

from core import analyze
from execution import executor
from credentials import key_store
from api import server as m

REQUIRED = 100.0      # 100 USDT @ x20 → 100 × max(1, 20 × 0.05) = 100.0
FEE_RATE = 0.001      # Binance standard taker fee
STEP = 0.01           # the quote quantum the mocked filters answer


@pytest.fixture(autouse=True)
def _real_readers(monkeypatch):
    """Undo the suite-wide pin: these tests drive the real readers."""
    monkeypatch.setattr(executor, "taker_fee_rate", executor._REAL_TAKER_FEE_RATE)
    monkeypatch.setattr(executor, "demand_quantum", executor._REAL_DEMAND_QUANTUM)
    monkeypatch.setattr(executor, "_FEE_RATE_CACHE", {})
    monkeypatch.setattr(executor, "_DEMAND_QUANTUM_CACHE", {})
    monkeypatch.setattr(executor, "_CAPITAL_LOGGED", set())
    monkeypatch.setattr(executor, "_market_filters",
                        lambda base, key, secret, symbol, spot: {"step": STEP})


def _demand(required):
    """The contract: ceil(required × (1 + fee) / step) × step."""
    return round(math.ceil(round(required * (1.0 + FEE_RATE) / STEP, 9)) * STEP, 10)


# ─── the fee rate: which endpoint, which field, cached ────────────────────────────────────


def test_futures_taker_rate_comes_from_the_commission_rate_endpoint(monkeypatch):
    calls = []

    def fake_signed(base, api_key, secret, method, path, params):
        calls.append((base, path, dict(params)))
        return {"symbol": "BTCUSDT", "makerCommissionRate": "0.00020000",
                "takerCommissionRate": "0.00040000"}

    monkeypatch.setattr(executor, "signed_request", fake_signed)

    assert executor.taker_fee_rate(("key", "secret"), "futures", "BTCUSDT") == 0.0004
    assert calls[0][1] == "/fapi/v1/commissionRate"
    assert calls[0][2] == {"symbol": "BTCUSDT"}


def test_spot_taker_rate_prefers_the_pair_endpoint(monkeypatch):
    calls = []

    def fake_signed(base, api_key, secret, method, path, params):
        calls.append(path)
        return {"symbol": "BTCUSDT",
                "standardCommission": {"maker": "0.00010000", "taker": "0.00075000"}}

    monkeypatch.setattr(executor, "signed_request", fake_signed)

    assert executor.taker_fee_rate(("key", "secret"), "spot", "BTCUSDT") == 0.00075
    assert calls == ["/api/v3/account/commission"]


def test_spot_taker_rate_falls_back_to_the_account_commission_rates(monkeypatch):
    """An older host without the pair endpoint → `/api/v3/account` `commissionRates.taker`."""
    calls = []

    def fake_signed(base, api_key, secret, method, path, params):
        calls.append(path)
        if path == "/api/v3/account/commission":
            raise executor.ExecutorError(-1000, "not found")
        return {"balances": [], "commissionRates": {"maker": "0.001",
                                                    "taker": "0.001"}}

    monkeypatch.setattr(executor, "signed_request", fake_signed)

    assert executor.taker_fee_rate(("key", "secret"), "spot", "BTCUSDT") == 0.001
    assert calls == ["/api/v3/account/commission", "/api/v3/account"]


def test_the_fee_read_is_cached_for_ten_minutes(monkeypatch):
    calls = []

    def fake_signed(base, api_key, secret, method, path, params):
        calls.append(path)
        return {"takerCommissionRate": "0.00050000"}

    monkeypatch.setattr(executor, "signed_request", fake_signed)

    for _ in range(5):
        assert executor.taker_fee_rate(("key", "secret"), "futures", "BTCUSDT") == 0.0005
    assert calls == ["/fapi/v1/commissionRate"], "one read per account per TTL"

    # After the TTL the account is read again (a fee-tier change must land eventually).
    for key, (rate, when) in list(executor._FEE_RATE_CACHE.items()):
        assert rate == 0.0005
        executor._FEE_RATE_CACHE[key] = (rate, when - executor.FEE_RATE_TTL_SECONDS - 1)
    executor.taker_fee_rate(("key", "secret"), "futures", "BTCUSDT")
    assert calls == ["/fapi/v1/commissionRate"] * 2


def test_unreadable_fee_falls_back_to_0_1_percent_and_logs_once(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(executor, "signed_request", boom)

    for _ in range(3):
        assert executor.taker_fee_rate(("key", "secret"), "futures", "BTCUSDT") \
            == executor.DEFAULT_TAKER_FEE_RATE == 0.001

    out = capsys.readouterr().out
    assert out.count("[CAPITAL] fee fallback") == 1, out


def test_missing_key_never_calls_binance_and_still_buffers(monkeypatch, capsys):
    def boom(*args, **kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("no exchange call without a key")

    monkeypatch.setattr(executor, "signed_request", boom)

    assert executor.taker_fee_rate(None, "spot", "BTCUSDT") == 0.001
    assert "[CAPITAL] fee fallback" in capsys.readouterr().out


def test_a_nonsense_payload_is_not_a_fee(monkeypatch):
    """A payload whose only numbers are quantities must not become the fee rate."""
    monkeypatch.setattr(executor, "signed_request",
                        lambda *a, **k: {"symbol": "BTCUSDT", "makerCommissionRate": "0",
                                         "takerCommissionRate": "0"})
    assert executor.taker_fee_rate(("key", "secret"), "futures", "BTCUSDT") == 0.001


# ─── the quantum: the symbol step, with the fail-safe direction ───────────────────────────


def test_quantum_is_the_symbol_step():
    assert executor.demand_quantum("BTCUSDT", "futures") == STEP
    assert executor.demand_quantum("BTCUSDT", "spot") == STEP


def test_a_coin_sized_step_is_not_a_quote_quantum(monkeypatch, capsys):
    """`stepSize 1` describes the COIN, not a USDT amount: round up at 1e-8 instead."""
    monkeypatch.setattr(executor, "_market_filters",
                        lambda base, key, secret, symbol, spot: {"step": 1.0})

    assert executor.demand_quantum("DOGEUSDT", "futures") == executor.DEMAND_QUANTUM_MIN
    out = capsys.readouterr().out
    assert out.count("[CAPITAL] step fallback") == 1, out


def test_unreadable_filters_fall_back_to_the_smallest_usdt_unit(monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise executor.ExecutorError(-1000, "network down")

    monkeypatch.setattr(executor, "_market_filters", boom)

    for _ in range(3):
        assert executor.demand_quantum("BTCUSDT", "spot") == executor.DEMAND_QUANTUM_MIN
    out = capsys.readouterr().out
    assert out.count("[CAPITAL] step fallback") == 1, out


# ─── the demand itself ───────────────────────────────────────────────────────────────────


def test_demand_adds_the_fee_and_rounds_up(monkeypatch):
    monkeypatch.setattr(executor, "_market_filters",
                        lambda base, key, secret, symbol, spot: {"step": 0.01})
    monkeypatch.setattr(executor, "signed_request",
                        lambda *a, **k: {"takerCommissionRate": "0.001"})

    assert executor.required_with_fee(9, "futures", "BTCUSDT", REQUIRED) == _demand(REQUIRED)
    assert _demand(REQUIRED) == pytest.approx(100.10)
    # Never understated: the demand always covers the fee of the entry it funds.
    assert executor.required_with_fee(9, "futures", "BTCUSDT", REQUIRED) \
        >= REQUIRED * (1.0 + FEE_RATE) - 1e-9


def test_nothing_is_charged_twice(monkeypatch):
    """A commitment the exchange already holds fully asks the wallet for 0 — not for a fee."""
    monkeypatch.setattr(executor, "signed_request",
                        lambda *a, **k: {"takerCommissionRate": "0.001"})

    assert executor.required_with_fee(9, "futures", "BTCUSDT", 0.0) == 0.0
    assert executor.required_with_fee(9, "futures", "BTCUSDT", -5.0) == 0.0
    assert executor.required_with_fee(9, "futures", "BTCUSDT", None) == 0.0
    assert executor.required_with_fee(9, "futures", "BTCUSDT", float("nan")) == 0.0


def test_rounding_never_understates_a_fraction_of_a_step(monkeypatch):
    monkeypatch.setattr(executor, "_market_filters",
                        lambda base, key, secret, symbol, spot: {"step": 0.005})
    monkeypatch.setattr(executor, "signed_request",
                        lambda *a, **k: {"takerCommissionRate": "0.001"})

    demand = executor.required_with_fee(9, "futures", "BTCUSDT", 100.03)

    assert demand == pytest.approx(100.135)         # 100.03 × 1.001 = 100.13003 → up to 100.135
    assert demand >= 100.03 * (1.0 + FEE_RATE)


def test_spot_demand_is_plain_qty_plus_the_fee(monkeypatch):
    """Spot has no leverage → required = qty; only the fee/step layer is added."""
    monkeypatch.setattr(executor, "signed_request",
                        lambda *a, **k: {"commissionRates": {"taker": "0.001"}})

    required = executor.required_balance_usdt(100.0, 20, "spot")
    assert required == 100.0
    assert executor.required_with_fee(9, "spot", "BTCUSDT", required) == _demand(100.0)


# ─── one demand for every gate ───────────────────────────────────────────────────────────


@pytest.fixture
def gate_env(monkeypatch, tmp_path):
    """One enabled Futures agent (100 @ x20 → 160) with a mocked wallet, like production."""
    db = str(tmp_path / "fee_buffer.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "100", 20, 0.8)
    # The session row is the tab intent + the ticked agents (the capital layer reads it).
    analyze.set_auto_scan_market_enabled(
        9, 9, "futures", True, "BTCUSDT", qty="100", leverage=20, tp1_share=0.8)
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))
    monkeypatch.setattr(executor, "validate_api_credentials",
                        lambda keys, markets: {name: {"ok": True} for name in markets})
    monkeypatch.setattr(executor, "futures_isolated_wallets", lambda keys: {})
    monkeypatch.setattr(executor, "signed_request",
                        lambda *a, **k: {"takerCommissionRate": "0.001"})
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    asked = []

    def check(base, keys, symbol, market, total, leverage=1, **kwargs):
        asked.append(total)
        return {"available": 10_000.0}

    monkeypatch.setattr(executor, "verify_order_balance", check)
    return asked


def test_every_gate_asks_for_the_same_demand(gate_env):
    total, parts, invalid = analyze.capital_needs(
        9, "futures", ["BTCUSDT"], keys=("key", "secret"))
    assert invalid == []
    assert total == pytest.approx(_demand(REQUIRED)), parts

    assert analyze._agent_enable_capital_block(9, "futures", "BTCUSDT") is None
    assert gate_env[-1] == pytest.approx(total), "the enable gate uses `capital_needs`"

    card = m._agent_required_usdt(
        {"name": "ToTo", "qty": "100", "leverage": 20, "symbol": "BTCUSDT"},
        "futures", 9)
    assert card == pytest.approx(total), "the Mini App card uses the same demand"

    # …and the scan preflight probes the wallet with exactly that number.
    assert analyze._autoscan_balance_preflight(9, "futures", "BTCUSDT") is None
    assert gate_env[-1] == pytest.approx(total)


def test_a_wallet_of_exactly_required_is_blocked(gate_env, monkeypatch):
    """The R3 contract end to end: "100 %" cannot pay the fee, `100 % + fee` can."""
    wallet = {"available": REQUIRED}

    def check(base, keys, symbol, market, total, leverage=1, **kwargs):
        if total > wallet["available"] + 1e-9:
            raise executor.ExecutorError(-2019, f"cần {total:.2f}, ví có {wallet['available']:.2f}")
        return {"available": wallet["available"]}

    monkeypatch.setattr(executor, "verify_order_balance", check)

    assert analyze._agent_enable_capital_block(9, "futures", "BTCUSDT") is not None

    wallet["available"] = _demand(REQUIRED)
    assert analyze._agent_enable_capital_block(9, "futures", "BTCUSDT") is None
