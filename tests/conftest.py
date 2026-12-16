"""Keep the suite isolated from production-only integrations configured in .env."""

import os

import pytest

# Tests that exercise the reviewer explicitly enable it and mock the OpenRouter call.
# The remaining pipeline tests must never contact the live Decisions API.
os.environ["PLAN_REVIEWER"] = "0"
# Tests that save/read API keys need a Fernet key; production reads it from the
# systemd EnvironmentFile, so give the suite a throwaway one.
try:
    from cryptography.fernet import Fernet as _Fernet

    os.environ.setdefault("DATA_ENCRYPTION_KEY", _Fernet.generate_key().decode())
except Exception:  # noqa: BLE001 - tests that need it will fail loudly
    pass


@pytest.fixture(autouse=True)
def _disable_enable_gate(monkeypatch):
    """Enabling an agent in tests does NOT call Binance by default (key → permission → cross).

    `tests/test_enable_checks.py` turns this switch back on and mocks each dependency
    itself to exercise every failure branch.
    """
    from core import analyze

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", False)


@pytest.fixture(autouse=True)
def _reset_capital_preview_cache():
    """A17 — `GET /api/capital-preview` memoises a plan for 1 s and rate-limits per user/s.

    Both are module state on the server, so one test's answer (and its request budget) must
    never leak into the next: the cache is dropped before AND after every test, and a test
    that needs the cache/limit itself (``tests/test_capital_reserved.py``) uses it inside one
    test body, where it still accumulates normally.
    """
    from api import server

    server._reset_capital_preview_cache()
    yield
    server._reset_capital_preview_cache()


@pytest.fixture(autouse=True)
def _no_live_daily_frame(monkeypatch):
    """C1's 1D read is the ONE extra read the gates add (`plan_gates.load_daily_frame`).

    The suite must never reach Binance: the frame is stubbed to "unreadable" here, which means
    the daily-trend block simply does not fire. A test that exercises that block (or the replay
    script) patches/feeds the frame itself. The 4H/1H inputs come from the frames the test
    already hands to the scan, so no other gate touches the network.
    """
    from trading import plan_gates

    plan_gates.reset_caches()
    monkeypatch.setattr(plan_gates, "load_daily_frame", lambda symbol, market="futures": None)


@pytest.fixture(autouse=True)
def _pin_capital_fee_and_step(monkeypatch):
    """Pin the two exchange reads behind the wallet demand (R3, ``executor.required_with_fee``).

    The demand is ``ceil((required − reserved) × (1 + fee) / step) × step``: the fee comes from
    the account's commission endpoint and the step from the symbol filters — two LIVE reads.
    They are pinned here (0.1 % taker, 0.01 USDT quantum) so every test states its numbers
    without depending on the network; ``tests/test_capital_fee_buffer.py`` puts the real
    readers back (from ``_REAL_TAKER_FEE_RATE`` / ``_REAL_DEMAND_QUANTUM`` below) and drives
    them with mocked endpoints, including their fail-safe fallbacks.
    """
    from execution import executor

    monkeypatch.setattr(executor, "_REAL_TAKER_FEE_RATE", executor.taker_fee_rate,
                        raising=False)
    monkeypatch.setattr(executor, "_REAL_DEMAND_QUANTUM", executor.demand_quantum,
                        raising=False)
    monkeypatch.setattr(executor, "taker_fee_rate", lambda keys, market, symbol="": 0.001)
    monkeypatch.setattr(executor, "demand_quantum", lambda symbol, market: 0.01)
