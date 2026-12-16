"""Spot "Chế độ" (Ngắn hạn / Dài hạn): scan cadence + which frame set the analysis is fed.

`specifications/UD/spot_scan_mode.md`.

The mode lives on ONE agent row (`miniapp_agent_settings.mode`, Spot only):

  * ``short`` → 900 s slot and the SAME frame set Futures analyses (``FUTURES_TIMEFRAMES``).
  * ``long`` / missing → today's behaviour: 3600 s slot + ``SPOT_TIMEFRAMES``.
  * Futures is never affected by a Spot mode: its interval and frames stay exactly as they are.
"""

import asyncio
import sqlite3

import pytest

from core import analyze
from core.analyze_config import AUTOSCAN_INTERVAL_SECONDS, FUTURES_TIMEFRAMES, SPOT_TIMEFRAMES
from credentials import auth, key_store
from trading import autoscan, market_data

USER = 9


@pytest.fixture(autouse=True)
def _db(request, monkeypatch):
    """Isolated DB + a fresh "logged mode" state for every test."""
    tmp = request.getfixturevalue("tmp_path")
    db_path = str(tmp / "spot_mode.db")
    monkeypatch.setattr(analyze, "DB_PATH", db_path)
    monkeypatch.setattr(auth, "DB_PATH", db_path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(autoscan, "_SPOT_SCAN_MODE_LOGGED", None)
    # The cycle refuses to run inside the daily sleep window (default 00:00-07:00 VN), which
    # made the end-to-end test depend on the wall-clock hour it was run at. Pin the window
    # CLOSED (sleep == wake -> no window) so the cycle always runs; the sleep window itself is
    # covered by its own tests.
    monkeypatch.setattr(analyze, "AUTOSCAN_SLEEP_HOUR_VN", 7)
    monkeypatch.setattr(analyze, "AUTOSCAN_WAKE_HOUR_VN", 7)
    monkeypatch.setattr(analyze, "AUTOSCAN_MODES", ("futures", "spot"))
    analyze.init_auto_scan_db()
    return db_path


def _spot_agent(agent="MiMi", symbol="BTCUSDT", mode=None, user_id=USER, qty="5"):
    """Write one Spot agent card (the drawer's Save)."""
    analyze.set_miniapp_agent_settings(user_id, "spot", agent, symbol, qty, 0, 0.8, mode=mode)


# ─── storage ─────────────────────────────────────────────────────────────────────────────


def test_mode_is_stored_per_agent_and_market():
    _spot_agent(mode="short")
    analyze.set_miniapp_agent_settings(USER, "futures", "ToTo", "ETHUSDT", "5", 20, 0.8)

    spot = analyze.read_miniapp_agent_configs(USER, "spot")["MiMi"]
    futures = analyze.read_miniapp_agent_configs(USER, "futures")["ToTo"]

    assert spot["mode"] == "short"
    # A Futures card has no "Chế độ" — it always reads back as the default.
    assert futures["mode"] == "long"


def test_missing_mode_reads_as_long():
    """A row written BEFORE this feature (no argument / NULL) must behave exactly as today."""
    _spot_agent()                       # no mode → default
    assert analyze.read_miniapp_agent_configs(USER, "spot")["MiMi"]["mode"] == "long"

    with sqlite3.connect(analyze.DB_PATH) as conn:      # …and a raw NULL too
        conn.execute("UPDATE miniapp_agent_settings SET mode=NULL")
        conn.commit()
    assert analyze.read_miniapp_agent_configs(USER, "spot")["MiMi"]["mode"] == "long"


def test_an_unreadable_mode_is_stored_as_long():
    _spot_agent(mode="medium")
    assert analyze.read_miniapp_agent_configs(USER, "spot")["MiMi"]["mode"] == "long"


def test_the_order_cfg_carries_the_mode():
    """`_auto_scan_order_cfg` is what the scan reads for the coin's own agent."""
    _spot_agent(mode="short")
    cfg = analyze._auto_scan_order_cfg(USER, "spot", "BTCUSDT")
    assert cfg["mode"] == "short"

    _spot_agent(mode=None)
    assert analyze._auto_scan_order_cfg(USER, "spot", "BTCUSDT")["mode"] == "long"


# ─── cadence (seconds between two Spot scans) ───────────────────────────────────────────


def test_short_mode_scans_every_900_seconds():
    _spot_agent(mode="short")

    assert analyze._auto_scan_interval_seconds("spot") == 900
    slot = analyze._auto_scan_slot_info(market="spot")
    assert slot["interval_seconds"] == 900
    # The 15-minute grid: 00:00 → 00:15 is exactly one scan apart.
    assert analyze._auto_scan_slot_info(
        analyze.parse_utc_datetime("2026-11-07T00:00:05+00:00"), market="spot"
    )["next_slot"] == "2026-11-07T00:15:00+00:00"


def test_long_mode_keeps_the_hourly_scan():
    _spot_agent(mode="long")

    assert analyze._auto_scan_interval_seconds("spot") == 3600
    assert analyze._auto_scan_slot_info(market="spot")["interval_seconds"] == 3600


def test_default_mode_is_long_and_keeps_the_hourly_scan():
    _spot_agent()                       # missing mode

    assert analyze._auto_scan_interval_seconds("spot") == 3600


def test_futures_interval_is_untouched_by_a_spot_mode():
    # `AUTOSCAN_INTERVAL_SECONDS["futures"]` comes from the deployment env, which may itself be
    # 900 s (`.env`: AUTOSCAN_FUTURES_INTERVAL_SECONDS="900"), so the claim under test is
    # "a Spot mode never changes it" — not "it differs from Spot's 900".
    interval_before = analyze._auto_scan_interval_seconds("futures")

    _spot_agent(mode="short")

    assert analyze._auto_scan_interval_seconds("spot") == 900
    assert analyze._auto_scan_interval_seconds("futures") == interval_before
    assert analyze._auto_scan_interval_seconds("futures") == AUTOSCAN_INTERVAL_SECONDS["futures"]
    # …and a `long` Spot agent leaves it exactly the same too.
    _spot_agent(mode="long")
    assert analyze._auto_scan_interval_seconds("futures") == interval_before


def test_mode_switch_is_logged_once(capsys):
    _spot_agent(mode="short")
    for _ in range(3):
        assert analyze._auto_scan_interval_seconds("spot") == 900
    out = capsys.readouterr().out
    assert out.count("[SCAN] spot mode=short interval=900s agent=MiMi") == 1, out

    # Switching back logs the new mode exactly once as well.
    _spot_agent(mode="long")
    for _ in range(3):
        assert analyze._auto_scan_interval_seconds("spot") == 3600
    out = capsys.readouterr().out
    assert out.count("[SCAN] spot mode=long interval=3600s agent=MiMi") == 1, out


def test_mixed_roster_keeps_long_agents_on_the_hour():
    """Spot cadence is per agent, the slot is per market: a `long` agent stays hourly."""
    _spot_agent("MiMi", "BTCUSDT", mode="long", user_id=9)
    _spot_agent("ToTo", "ETHUSDT", mode="short", user_id=10)

    assert analyze._auto_scan_interval_seconds("spot") == 900   # the 15' grid must exist
    # The long agent only runs on the hour-aligned slots…
    assert analyze.spot_user_scan_due_in_slot(9, "2026-11-07T00:15:00+00:00") is False
    assert analyze.spot_user_scan_due_in_slot(9, "2026-11-07T00:30:00+00:00") is False
    assert analyze.spot_user_scan_due_in_slot(9, "2026-11-07T01:00:00+00:00") is True
    # …while the short agent uses every 15-minute slot.
    assert analyze.spot_user_scan_due_in_slot(10, "2026-11-07T00:15:00+00:00") is True


def test_all_long_roster_never_gates_a_user():
    _spot_agent(mode="long")
    assert analyze.spot_user_scan_due_in_slot(9, "2026-11-07T00:15:00+00:00") is True


def test_unreadable_slot_is_treated_as_due():
    _spot_agent("MiMi", "BTCUSDT", mode="long", user_id=9)
    _spot_agent("ToTo", "ETHUSDT", mode="short", user_id=10)

    assert analyze.spot_user_scan_due_in_slot(9, None) is True


def test_scan_cycle_skips_a_long_agent_on_a_quarter_slot(monkeypatch):
    """End to end: the 15' slot exists for the short agent, the long one is skipped in it."""
    _spot_agent("MiMi", "BTCUSDT", mode="long", user_id=9)
    _spot_agent("ToTo", "ETHUSDT", mode="short", user_id=10)

    slot = "2026-11-07T00:15:00+00:00"
    monkeypatch.setattr(analyze, "should_run_auto_scan_now",
                        lambda market: (True, {"market": market, "slot": slot,
                                               "next_slot": slot, "interval_seconds": 900}))
    monkeypatch.setattr(analyze, "claim_auto_scan_slot", lambda claimed, market: True)
    monkeypatch.setattr(analyze, "get_auto_scan_enabled_users",
                        lambda: [{"user_id": 9, "chat_id": 9, "market": "spot",
                                  "symbols": "BTCUSDT"},
                                 {"user_id": 10, "chat_id": 10, "market": "spot",
                                  "symbols": "ETHUSDT"}])
    monkeypatch.setattr(auth, "is_admin", lambda uid: True)
    monkeypatch.setattr(auth, "is_user_whitelisted", lambda uid: True)
    monkeypatch.setattr(analyze, "_send_pending_plan_close_notifications",
                        _async_noop)
    scanned = []

    async def fake_scan(symbol, mode, user_id, chat_id, scan_slot=None):
        scanned.append((user_id, symbol))
        return {"send": False}

    monkeypatch.setattr(analyze, "auto_scan_symbol_for_user", fake_scan)

    result = asyncio.run(analyze._run_auto_scan_cycle())

    assert scanned == [(10, "ETHUSDT")], result
    # The long agent's coin is still counted as "checked", it is just not scanned in this slot.
    assert result["checked"] == 2


async def _async_noop(*args, **kwargs):
    return None


# ─── the frame set fed into the analysis ───────────────────────────────────────────────


def test_short_mode_fetches_the_futures_frame_set(monkeypatch):
    """`short` reuses FUTURES_TIMEFRAMES (not a copied list) on the Spot API."""
    seen = []

    def fake_loader(symbol, interval, limit, market="futures"):
        seen.append((symbol, interval, limit, market))
        return None

    monkeypatch.setattr(market_data, "load_timeframe_data_futures", fake_loader)

    data = asyncio.run(market_data.collect_timeframe_data(
        "BTCUSDT", "spot", roles=("15m", "1H", "4H"), frames=FUTURES_TIMEFRAMES))

    assert set(data) == {"4H", "1H", "15m"}
    assert data.keys() == FUTURES_TIMEFRAMES.keys()
    assert sorted(interval for _s, interval, _l, _m in seen) == ["15m", "1h", "4h"]
    # Spot candles are still read from the Spot API.
    assert {market for _s, _i, _l, market in seen} == {"spot"}


def test_long_mode_keeps_the_spot_frame_set(monkeypatch):
    seen = []

    def fake_loader(symbol, interval, limit, market="futures"):
        seen.append(interval)
        return None

    monkeypatch.setattr(market_data, "load_timeframe_data_futures", fake_loader)

    data = asyncio.run(market_data.collect_timeframe_data("BTCUSDT", "spot"))

    assert set(data) == set(SPOT_TIMEFRAMES) == {"1D", "4H", "1H"}
    assert sorted(seen) == ["1d", "1h", "4h"]


def test_the_mode_hands_the_scan_exactly_the_futures_constant():
    from core.agent_mode import (
        normalize_spot_mode,
        spot_analysis_frames,
        spot_analysis_roles,
    )

    assert normalize_spot_mode(None) == "long"
    assert normalize_spot_mode("SHORT") == "short"
    assert spot_analysis_frames("long") is None
    assert spot_analysis_roles("long") is None
    assert spot_analysis_frames("short") is FUTURES_TIMEFRAMES, "no duplicated frame list"
    assert spot_analysis_roles("short") == ("15m", "1H", "4H")


def test_spot_short_analysis_is_fed_the_futures_frames(monkeypatch):
    """End-to-end wiring: stored mode → order_cfg → collect_timeframe_data(frames=…)."""
    _spot_agent(mode="short")
    captured = _run_scan(monkeypatch, "spot", "BTCUSDT")

    assert captured["market"] == "spot"
    assert captured["frames"] is FUTURES_TIMEFRAMES
    assert captured["roles"] == ("15m", "1H", "4H")
    assert captured["missing_roles"] == ("15m", "1H", "4H")


def test_spot_long_analysis_keeps_today_frames(monkeypatch):
    _spot_agent(mode="long")
    captured = _run_scan(monkeypatch, "spot", "BTCUSDT")

    assert captured["frames"] is None
    assert captured["roles"] is None
    assert captured["missing_roles"] is None


def test_spot_missing_mode_analysis_keeps_today_frames(monkeypatch):
    _spot_agent()
    captured = _run_scan(monkeypatch, "spot", "BTCUSDT")

    assert captured["frames"] is None
    assert captured["roles"] is None


def test_futures_analysis_is_never_handed_spot_mode_frames(monkeypatch):
    _spot_agent(mode="short")
    analyze.set_miniapp_agent_settings(USER, "futures", "ToTo", "ETHUSDT", "5", 20, 0.8)
    captured = _run_scan(monkeypatch, "futures", "ETHUSDT")

    assert captured["frames"] is None
    assert captured["roles"] is None


def _run_scan(monkeypatch, market, symbol):
    """Run one Auto Scan symbol with every Binance/LLM call stubbed out.

    Collects the frame arguments `auto_scan_symbol_for_user` feeds the analysis, then stops at
    the "no binance data" branch (the packet/prompt stage needs a live feed).
    """
    captured = {}

    async def fake_collect(symbol_, market_, roles=None, frames=None):
        captured["market"] = market_
        captured["symbol"] = symbol_
        captured["roles"] = roles
        captured["frames"] = frames
        return {}

    def fake_missing(data, mode, roles=None):
        captured["missing_roles"] = roles
        return []

    monkeypatch.setattr(analyze, "collect_timeframe_data", fake_collect)
    monkeypatch.setattr(analyze, "_missing_critical_timeframes", fake_missing)
    monkeypatch.setattr(analyze, "resolve_binance_symbol", lambda s, m: s)
    monkeypatch.setattr(analyze, "_auto_scan_symbol_has_active_plan", lambda *a, **k: False)
    monkeypatch.setattr(analyze, "_auto_scan_agent_has_active_plan", lambda *a, **k: False)
    monkeypatch.setattr(analyze, "get_agent_quota_state", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(analyze, "_autoscan_balance_preflight", lambda *a, **k: None)
    monkeypatch.setattr(analyze, "_autoscan_balance_alert_reset", lambda *a, **k: None)

    result = asyncio.run(
        analyze.auto_scan_symbol_for_user(symbol, market, USER, 99, scan_slot="slot-1"))

    assert result.get("stage") == "binance" and result.get("status") == "error", result
    return captured


# ─── the API: Save accepts/keeps the mode, the card payload carries it ─────────────────


@pytest.fixture
def save_env(monkeypatch):
    """`POST /api/agent-settings` with the exchange + permission layers stubbed."""
    from api import server as api_server
    from execution import executor as binance_executor

    monkeypatch.setattr(api_server, "_read_api_permissions",
                        lambda uid: {"futures": True, "spot": True})
    # The save asks the exchange for the wallet and fails CLOSED when it cannot (see
    # `_save_agent_settings` layer 1). That is one LIVE read: pin it so this file stays a
    # DB test, exactly like every other save test (`tests/test_capital_reserved.py`).
    monkeypatch.setattr(binance_executor, "verify_order_balance",
                        lambda *args, **kwargs: {"available": 10000.0})
    monkeypatch.setattr(analyze, "check_binance_symbol", lambda raw, market: (True, "BTCUSDT"))
    monkeypatch.setattr(analyze, "get_binance_symbols",
                        lambda market: frozenset({"BTCUSDT"}))
    monkeypatch.setattr(analyze, "auto_scan_min_order_infos",
                        lambda symbol, market, leverage=1: [{"usdt_min": 5.0}])
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))
    monkeypatch.setattr(analyze, "get_auto_scan_market_settings",
                        lambda uid, market: {"symbol": "", "chat_id": uid})
    monkeypatch.setattr(analyze, "save_auto_scan_market_config",
                        lambda *a, **k: {})
    monkeypatch.setattr(api_server, "_roster_symbols", lambda uid, market: {})
    return api_server


def _payload(**overrides):
    body = {"market": "spot", "agent": "MiMi", "symbol": "BTC",
            "qty": "50", "tp1_percent": "50"}
    body.update(overrides)
    return body


def test_save_stores_the_chosen_mode(save_env):
    error, result = save_env._save_agent_settings(USER, _payload(mode="short"))

    assert error is None and result is not None, error
    assert result["mode"] == "short"
    assert analyze.read_miniapp_agent_configs(USER, "spot")["MiMi"]["mode"] == "short"


def test_save_defaults_to_long_and_keeps_a_stored_mode(save_env):
    error, result = save_env._save_agent_settings(USER, _payload())

    assert error is None, error
    assert result["mode"] == "long"

    # A second save from an OLDER client (no `mode` field) keeps what is already stored.
    error, result = save_env._save_agent_settings(USER, _payload(mode="short"))
    assert error is None
    error, result = save_env._save_agent_settings(USER, _payload())
    assert error is None
    assert result["mode"] == "short"
    assert analyze.read_miniapp_agent_configs(USER, "spot")["MiMi"]["mode"] == "short"


def test_save_rejects_an_unknown_mode(save_env):
    error, result = save_env._save_agent_settings(USER, _payload(mode="medium"))

    assert result is None
    assert "Chế độ" in error
    assert analyze.read_miniapp_agent_configs(USER, "spot") == {}


def test_futures_save_ignores_the_mode_field(save_env):
    error, result = save_env._save_agent_settings(
        USER, _payload(market="futures", agent="ToTo", leverage="20", mode="short"))

    assert error is None, error
    assert "mode" not in result
    assert analyze.read_miniapp_agent_configs(USER, "futures")["ToTo"]["mode"] == "long"


def test_the_card_payload_carries_the_saved_mode():
    from api import readers

    _spot_agent(mode="short")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auto_scan_market_settings"
            "(user_id,market,chat_id,enabled,symbol,night_resume,qty,leverage,tp1_share,"
            " user_enabled,selection_epoch,updated_at) "
            "VALUES (?,?,?,?,?,0,'',0,0.8,1,1,'2026-11-01T00:00:00+00:00')",
            (USER, "spot", USER, 1, "BTCUSDT"),
        )
        conn.commit()

    rows = readers._read_agent_plans(USER, "spot")
    mimi = next(row for row in rows if row["name"] == "MiMi")
    assert mimi["mode"] == "short"
    # Spot never reports leverage, whatever the stored row says.
    assert mimi["leverage"] == 0


def test_a_card_without_a_mode_reads_as_long():
    from api import readers

    _spot_agent(mode=None)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE miniapp_agent_settings SET mode=NULL")
        conn.commit()

    rows = readers._read_agent_plans(USER, "spot")
    mimi = next(row for row in rows if row["name"] == "MiMi")
    assert mimi["mode"] == "long"
