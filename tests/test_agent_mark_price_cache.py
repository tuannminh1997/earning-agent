"""`mark_price` on the 3 s poll: the FOCUSED agent refreshes its live price, every other
card keeps the LAST KNOWN price of its coin.

The owner's rule (same one PnL already follows): the price on a card the user is not looking
at may be STALE, but it must not be `None` when the coin was priced a moment ago, and no
extra Binance call may ever be spent on a non-focused agent. A coin nobody ever priced stays
`None` — a price is never invented.

Implementation: `api/readers._LAST_PRICE_CACHE` (per user + market + symbol), filled by every
price read (focused row, detail modal, /api/price) and emitted by `_read_agent_plans` /
`api.server._safe_agent_status`.
"""

import sqlite3
from datetime import datetime, timezone

import pytest

from api import readers
from api import server as m
from core import analyze
from credentials import auth

USER = 9
# (agent, coin) — the first three Futures agents of api.server.AGENT_DEFAULTS.
AGENTS = (("ToTo", "BTCUSDT"), ("BoBo", "ETHUSDT"), ("NiNi", "BNBUSDT"))


@pytest.fixture
def db(monkeypatch, tmp_path):
    path = str(tmp_path / "mark_price.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(auth, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.execute("DELETE FROM auto_scan_signals")
        conn.commit()
    return path


def _plan(symbol, agent) -> None:
    """One live, FILLED plan for that agent (a card that has a coin to price)."""
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,order_status,"
            "entry_price,sl,tp1,tp2,agent,tp1_share,qty,leverage,entry_filled,completed,"
            "updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
            (USER, symbol, "futures", "LONG",
             datetime.now(timezone.utc).isoformat(), f"mp-{agent}", "placed", "placed",
             100.0, 95.0, 110.0, 120.0, agent, 0.8, "2000", 20, 1,
             datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()


@pytest.fixture
def env(db, monkeypatch):
    """Three agents with a live plan + a fake price feed that records every read."""
    for agent, symbol in AGENTS:
        analyze.set_miniapp_agent_settings(USER, "futures", agent, symbol, "100", 20, 0.8)
        _plan(symbol, agent)
    monkeypatch.setattr(
        analyze, "get_auto_scan_market_settings",
        lambda uid, market: {"enabled": 1, "user_enabled": 1,
                             "symbol": ",".join(symbol for _a, symbol in AGENTS)})
    monkeypatch.setattr(m, "_BALANCE_CACHE", {})
    monkeypatch.setattr(readers, "_AGENT_NEED_CACHE", {})
    monkeypatch.setattr(readers, "_LAST_PRICE_CACHE", {})
    monkeypatch.setattr(m, "_read_balance", lambda uid, market: (1000.0, "test"))
    monkeypatch.setattr(analyze, "capital_needs", lambda *a, **k: (0.0, [], []))
    monkeypatch.setattr(m, "_read_futures_unrealized", lambda *a, **k: 0.0)
    prices = {symbol: 100.0 * (index + 1) for index, (_a, symbol) in enumerate(AGENTS)}
    reads: list[str] = []

    def read_price(market, symbol):
        reads.append(str(symbol).upper())
        return prices.get(str(symbol).upper())

    monkeypatch.setattr(m, "_read_last_price", read_price)
    return {"prices": prices, "reads": reads}


def _poll(focus: str) -> dict:
    """One /api/agent-status tick → ``{agent: mark_price}`` for the three agents of this file."""
    payload = m._safe_agent_status(USER, "futures", focus=focus)
    tick = {row["name"]: row["mark_price"] for row in payload["agents"]}
    return {name: tick[name] for name, _symbol in AGENTS}


def _cfg() -> dict:
    return {"enabled": 1, "user_enabled": 1,
            "symbol": ",".join(symbol for _a, symbol in AGENTS)}


def test_non_focused_row_keeps_the_previously_seen_price(env):
    """A card that is not focused shows the LAST KNOWN price — never None once it was read."""
    assert _poll("ToTo") == {"ToTo": 100.0, "BoBo": None, "NiNi": None}
    assert env["reads"] == ["BTCUSDT"], "chỉ agent đang xem mới được đọc giá"

    env["prices"]["BTCUSDT"] = 111.0
    before = len(env["reads"])
    tick = _poll("ToTo")
    assert tick["ToTo"] == 111.0, "agent đang xem: giá cập nhật mỗi 3s"
    assert tick["BoBo"] is None, "coin chưa từng đọc giá → vẫn None (không bịa giá)"
    assert env["reads"][before:] == ["BTCUSDT"], "không đọc thêm giá cho agent khác"

    # The user switches to BoBo: it pays ONE read, and ToTo keeps the price it was left at.
    before = len(env["reads"])
    assert _poll("BoBo") == {"ToTo": 111.0, "BoBo": 200.0, "NiNi": None}
    assert env["reads"][before:] == ["ETHUSDT"], "chỉ BoBo được đọc giá"

    env["prices"]["ETHUSDT"] = 222.0
    before = len(env["reads"])
    assert _poll("BoBo") == {"ToTo": 111.0, "BoBo": 222.0, "NiNi": None}
    assert env["reads"][before:] == ["ETHUSDT"]
    assert env["reads"].count("BTCUSDT") == 2, (
        "ToTo không bị đọc lại: mỗi tick chỉ một lần đọc cho agent đang xem")


def test_focused_row_refreshes_the_price_on_every_poll(env):
    """The focused card keeps the existing 3 s refresh of price (and PnL)."""
    seen = []
    for price in (100.0, 105.5, 106.25):
        env["prices"]["BTCUSDT"] = price
        before = len(env["reads"])
        seen.append(_poll("ToTo")["ToTo"])
        assert env["reads"][before:] == ["BTCUSDT"], "mỗi tick đúng một lần đọc"
    assert seen == [100.0, 105.5, 106.25]


def test_coin_never_priced_stays_none(env):
    """A coin no focused read ever touched keeps `None` on every tick."""
    for focus in ("ToTo", "ToTo", "BoBo"):
        assert _poll(focus)["NiNi"] is None
    assert "BNBUSDT" not in env["reads"]


def test_failed_focused_read_falls_back_to_the_last_known_price(env):
    """An unreadable exchange does not blank a card that already had a price."""
    assert _poll("ToTo")["ToTo"] == 100.0
    env["prices"]["BTCUSDT"] = None      # the read fails → None from _read_last_price
    assert _poll("ToTo")["ToTo"] == 100.0, "giữ giá đã biết thay vì xoá trắng thẻ"


def test_a_row_without_a_plan_never_gets_a_price(env):
    """No plan → nothing to mark, even when the coin's price is already cached."""
    readers._remember_last_price(USER, "futures", "XRPUSDT", 0.55)
    analyze.set_miniapp_agent_settings(USER, "futures", "BeBe", "XRPUSDT", "100", 20, 0.8)
    payload = m._safe_agent_status(USER, "futures", focus="ToTo")
    bebe = next(row for row in payload["agents"] if row["name"] == "BeBe")
    assert bebe["has_plan"] is False
    assert bebe["mark_price"] is None, "agent không có lệnh thì không có giá niêm yết"


def test_market_payload_also_emits_the_cached_price(env):
    """/api/market (`_read_agent_plans`, no price read of its own) reuses the cache."""
    assert _poll("ToTo")["ToTo"] == 100.0
    env["prices"]["BTCUSDT"] = 111.0
    assert _poll("ToTo")["ToTo"] == 111.0

    rows = {row["name"]: row for row in
            readers._read_agent_plans(USER, "futures", _cfg(), sleep_state=False)}
    assert rows["ToTo"]["mark_price"] == 111.0
    assert rows["BoBo"]["mark_price"] is None, "coin của BoBo chưa từng được đọc giá"
