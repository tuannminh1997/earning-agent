"""Full agent on/off lifecycle matrix: awake, sleeping, low balance, wake-up."""

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from core import analyze
from credentials import auth
from execution import executor as binance_executor
from credentials import key_store
from api import server as m


@pytest.fixture(autouse=True)
def _awake_by_default(monkeypatch):
    """Sleep hours have been removed from the bot — the fixture keeps its old name and patches nothing."""


def _seed(monkeypatch, tmp_path):
    db = str(tmp_path / "agent_lifecycle.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(auth, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    analyze.set_miniapp_agent_settings(9, "futures", "ToTo", "BTCUSDT", "5", 20, 0.8)
    analyze.set_miniapp_agent_settings(9, "futures", "NiNi", "ETHUSDT", "1", 10, 0.6)
    monkeypatch.setattr(
        analyze, "get_auto_scan_glm_quota_state",
        lambda *args, **kwargs: {"allowed": True, "used": 0, "remaining": 1000},
    )
    monkeypatch.setattr(key_store, "get_api_keys", lambda *args, **kwargs: ("k", "s"))
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *args, **kwargs: True)
    analyze.set_auto_scan_market_enabled(
        9, 9, "futures", True, "BTCUSDT,ETHUSDT",
        qty="5", leverage=10, tp1_share=0.8,
    )


def _set_flags(enabled: bool, night_resume: bool) -> None:
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_market_settings SET enabled=?, night_resume=?, user_enabled=? "
            "WHERE user_id=9 AND market='futures'",
            (1 if enabled else 0, 1 if night_resume else 0,
             1 if (enabled or night_resume) else 0),
        )
        conn.commit()


def _cfg():
    return analyze.get_auto_scan_market_settings(9, "futures")


def _states(sleeping: bool):
    cfg = _cfg()
    with patch("api.server._in_sleep_window", return_value=sleeping):
        agents = m._read_agent_plans(9, "futures", cfg)
    # Roster is 5 agents per tab; this suite only seeds ToTo + NiNi.
    return [a["state"] for a in agents if a["has_config"]]


def _insert_open_plan(symbol="BTCUSDT", plan_id="futu-btc-9-1"):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_order_id,entry_filled,sl,tp1,tp2) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (9, symbol, "futures", "LONG", "2026-11-01T00:00:00+00:00",
             plan_id, "placed", "placed", 9001, 1, 99, 101, 102),
        )
        conn.commit()


def test_uncheck_agent_releases_open_plan_without_canceling_orders(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    _set_flags(enabled=True, night_resume=False)
    _insert_open_plan()

    result = m._update_market_agent_selection(9, "futures", ["ETHUSDT"])

    cfg = _cfg()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals "
            "WHERE plan_id='futu-btc-9-1'"
        ).fetchone()
    agents = m._read_agent_plans(9, "futures", cfg)
    assert result["user_controlled_symbols"] == ["BTCUSDT"]
    assert row == ("user_controlled", "user_controlled")
    assert next(a for a in agents if a["name"] == "ToTo")["has_plan"] is False
    assert next(a for a in agents if a["name"] == "ToTo")["state"] == "Nghỉ ngơi"
    assert next(a for a in agents if a["name"] == "NiNi")["state"] == "Đang quét"


def test_uncheck_all_agents_releases_all_open_plans(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    _set_flags(enabled=True, night_resume=False)
    _insert_open_plan("BTCUSDT", "futu-btc-9-1")
    _insert_open_plan("ETHUSDT", "futu-eth-9-1")

    result = m._update_market_agent_selection(9, "futures", [])

    with sqlite3.connect(analyze.DB_PATH) as conn:
        statuses = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals ORDER BY id"
        ).fetchall()
    assert result["symbols"] == []
    assert statuses == [("user_controlled", "user_controlled")] * 2


def test_automatic_pauses_never_release_open_plans(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    _set_flags(enabled=True, night_resume=False)
    _insert_open_plan()
    monkeypatch.setattr(analyze, "AUTOSCAN_SLEEP_HOUR_VN", 0)
    monkeypatch.setattr(analyze, "AUTOSCAN_WAKE_HOUR_VN", 7)
    tz7 = timezone(timedelta(hours=7))

    analyze.maintain_auto_scan_daily_window(
        datetime(2026, 10, 7, 1, 0, tzinfo=tz7))
    with sqlite3.connect(analyze.DB_PATH) as conn:
        assert conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals "
            "WHERE plan_id='futu-btc-9-1'"
        ).fetchone() == ("placed", "placed")

    # A user-style command/API disable is also not a Mini App checkbox uncheck.
    analyze.set_auto_scan_market_enabled(9, 9, "futures", False, "BTCUSDT")
    with sqlite3.connect(analyze.DB_PATH) as conn:
        assert conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals "
            "WHERE plan_id='futu-btc-9-1'"
        ).fetchone() == ("placed", "placed")


def _force_runtime_enabled_without_intent():
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_market_settings SET enabled=1 "
            "WHERE user_id=9 AND market='futures'"
        )
        conn.commit()


def test_auto_enable_after_admin_disable_stays_off(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    analyze.disable_user_auto_scan(9)
    _force_runtime_enabled_without_intent()

    analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 10, 0, tzinfo=timezone(timedelta(hours=7))))
    cfg = _cfg()
    assert cfg["enabled"] is False
    assert cfg["user_enabled"] is False
    assert analyze.get_auto_scan_enabled_users() == []


def test_auto_enable_while_quota_paused_stays_off(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    _set_flags(enabled=False, night_resume=False)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE auto_scan_settings SET quota_resume=1 WHERE user_id=9")
        conn.commit()
    _force_runtime_enabled_without_intent()

    analyze.ensure_agent_intent_guard(datetime(2026, 11, 5, 10, 0, tzinfo=timezone(timedelta(hours=7))))
    cfg = _cfg()
    assert cfg["enabled"] is False
    assert cfg["user_enabled"] is False
    assert analyze.get_auto_scan_enabled_users() == []


@pytest.mark.parametrize("market", ["futures", "spot"])
@pytest.mark.parametrize(
    "order_status",
    [
        "NEW",
        "PARTIALLY_FILLED",
        "FILLED",
        "placed",
        "pending",
        "preparing",
        "send_failed",
        "closing",
        "recovery_required",
        "",
        None,
    ],
)
@pytest.mark.parametrize(
    "intent_status",
    [
        "entry_submitting",
        "entry_accepted",
        "partially_filled",
        "protection_submitting",
        "protected",
        "placed",
        "recovery_required",
        "",
        None,
    ],
)
def test_release_user_controlled_covers_every_real_exchange_status_matrix(
    monkeypatch, tmp_path, market, order_status, intent_status
):
    """Every non-terminal exchange/ledger state MUST detach to user_controlled when unchecked."""
    _seed(monkeypatch, tmp_path)
    if market == "spot":
        analyze.set_miniapp_agent_settings(9, "spot", "ToTo", "BTCUSDT", "50", 1, 1.0)
        analyze.set_auto_scan_market_enabled(9, 9, "spot", True, "BTCUSDT", qty="50", leverage=1, tp1_share=1.0)
    plan_id = f"{market[:4]}-btc-9-real"
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,agent,mode,direction,sent_at,plan_id,"
            "intent_status,order_status,entry_order_id,entry_filled,sl,tp1,tp2) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                9, "BTCUSDT", "BTCUSDT", "ToTo", market,
                "LONG" if market == "futures" else "BUY",
                "2026-12-19T08:00:00+00:00", plan_id,
                intent_status, order_status, "9901", 1, 95000.0, 105000.0, None,
            ),
        )
        conn.commit()

    remaining = ["ETHUSDT"] if market == "futures" else []
    result = m._update_market_agent_selection(9, market, remaining)
    assert result.get("error") is None
    assert result["user_controlled_symbols"] == ["BTCUSDT"]

    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals WHERE plan_id=?",
            (plan_id,),
        ).fetchone()
    assert row == ("user_controlled", "user_controlled")
    assert analyze._plan_is_bot_managed(9, market, plan_id) is False


def test_release_user_controlled_keeps_terminal_history_untouched(monkeypatch, tmp_path):
    """Already closed/canceled/expired/failed history rows must NOT be rewritten to user_controlled."""
    _seed(monkeypatch, tmp_path)
    terminal_cases = [
        ("p-closed", "closed", "closed"),
        ("p-canceled", "canceled", "canceled"),
        ("p-expired", "expired", "expired"),
        ("p-failed", "failed", "failed"),
        ("p-manual", "manual_canceled", "manual_canceled"),
        ("p-sig", "signal_only", "signal_only"),
    ]
    with sqlite3.connect(analyze.DB_PATH) as conn:
        for pid, ist, ost in terminal_cases:
            conn.execute(
                "INSERT INTO auto_scan_signals"
                "(user_id,symbol,mode,direction,sent_at,plan_id,intent_status,order_status) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (9, "BTCUSDT", "futures", "LONG", "2026-12-19T08:00:00+00:00", pid, ist, ost),
            )
        conn.commit()

    m._update_market_agent_selection(9, "futures", ["ETHUSDT"])

    with sqlite3.connect(analyze.DB_PATH) as conn:
        got = conn.execute(
            "SELECT plan_id, intent_status, order_status FROM auto_scan_signals ORDER BY id"
        ).fetchall()
    assert got == terminal_cases


def _http_post_market_agents(monkeypatch, body, user_id=9):
    import io
    import json

    class _Sock:
        def __init__(self):
            self.data = b""

        def write(self, chunk):
            self.data += chunk

    monkeypatch.setattr(m, "_validate_init_data", lambda raw: user_id)
    monkeypatch.setattr(m.Handler, "_api_guard", lambda self, **kwargs: True)
    monkeypatch.setattr(m, "_is_authorized", lambda uid: True)
    monkeypatch.setattr(m, "is_admin", lambda uid: False)
    raw = json.dumps(body).encode()
    handler = m.Handler.__new__(m.Handler)
    handler.command = "POST"
    handler.path = "/api/market-agents"
    handler.headers = {"Content-Length": str(len(raw)), "X-Telegram-Init-Data": "ok"}
    handler.rfile = io.BytesIO(raw)
    handler.wfile = _Sock()
    handler.client_address = ("127.0.0.1", 12345)
    handler.status = None
    handler.response_headers = {}
    handler.send_response = lambda status, message=None: setattr(handler, "status", status)
    handler.send_header = lambda k, v: handler.response_headers.__setitem__(k, v)
    handler.end_headers = lambda: None
    handler.do_POST()
    return handler.status, json.loads(handler.wfile.data.decode())


def test_http_post_turn_off_agent_succeeds_even_with_revoked_permission_and_zero_wallet(
    monkeypatch, tmp_path
):
    """POST /api/market-agents turning OFF an agent MUST return 200 and release to user_controlled
    even when API trade permission is False, wallet is 0, or a remaining agent config is incomplete."""
    _seed(monkeypatch, tmp_path)
    _set_flags(enabled=True, night_resume=False)
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,agent,mode,direction,sent_at,plan_id,"
            "intent_status,order_status,entry_order_id,entry_filled,sl,tp1,tp2) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                9, "BTCUSDT", "BTCUSDT", "ToTo", "futures", "SHORT",
                "2026-12-19T08:00:00+00:00", "futu-btc-9-http",
                "protected", "FILLED", "9902", 1, 104000.0, 96000.0, None,
            ),
        )
        # Wipe NiNi's qty to simulate an incomplete remaining sibling config:
        conn.execute(
            "UPDATE miniapp_agent_settings SET qty='' WHERE user_id=9 AND agent='NiNi'"
        )
        conn.commit()

    monkeypatch.setattr(m, "_read_api_permissions", lambda uid: {"futures": False, "spot": False})
    monkeypatch.setattr(m, "_unlocked_agent_names", lambda mkt: {"ToTo", "NiNi", "BoBo"})
    monkeypatch.setattr(
        analyze, "_agent_enable_block_reason",
        lambda *a, **kw: "Cross margin — MUST NOT run when turning OFF!",
    )
    monkeypatch.setattr(
        analyze, "_agent_enable_capital_block",
        lambda *a, **kw: "Thiếu vốn — MUST NOT run when turning OFF!",
    )

    status, payload = _http_post_market_agents(
        monkeypatch, {"market": "futures", "symbols": ["ETHUSDT"]},
    )
    assert status == 200, payload
    assert payload["symbols"] == ["ETHUSDT"]
    assert payload["user_controlled_symbols"] == ["BTCUSDT"]

    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT order_status, intent_status FROM auto_scan_signals WHERE plan_id='futu-btc-9-http'"
        ).fetchone()
    assert row == ("user_controlled", "user_controlled")

    # Conversely, turning ON a NEW agent ("SOLUSDT" / BoBo) while permission is False MUST still return 400!
    analyze.set_miniapp_agent_settings(9, "futures", "BoBo", "SOLUSDT", "50", 10, 1.0)
    status_on, payload_on = _http_post_market_agents(
        monkeypatch, {"market": "futures", "symbols": ["ETHUSDT", "SOLUSDT"]},
    )
    assert status_on == 400
    assert "Chưa bật quyền giao dịch" in payload_on["error"]


def test_user_controlled_plan_is_completely_immune_to_all_bot_subsystems(monkeypatch, tmp_path):
    """Once handed to user_controlled, ZERO bot background tasks may cancel, modify, top-up, or close the order."""
    from trading import protection, recovery

    _seed(monkeypatch, tmp_path)
    _set_flags(enabled=True, night_resume=False)
    analyze.set_miniapp_agent_settings(9, "spot", "ToTo", "BTCUSDT", "100", 1, 1.0)
    analyze.set_auto_scan_market_enabled(9, 9, "spot", True, "BTCUSDT", qty="100", leverage=1, tp1_share=1.0)

    fut_plan = "futu-btc-9-uc"
    spot_plan = "spot-btc-9-uc"
    with sqlite3.connect(analyze.DB_PATH) as conn:
        fut_cur = conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,agent,mode,direction,sent_at,plan_id,"
            "intent_status,order_status,entry_order_id,entry_new_client_order_id,"
            "tp_algo_id,sl_algo_id,tp_client_algo_id,sl_client_algo_id,"
            "entry_filled,executed_qty,qty,leverage,entry_price,sl,tp1,tp2,tp1_share,"
            "margin_target,margin_funded) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                9, "BTCUSDT", "BTCUSDT", "ToTo", "futures", "LONG",
                "2026-12-19T07:00:00+00:00", fut_plan,
                "protected", "FILLED", "77001", f"{fut_plan}-e",
                "88001", "88002", f"{fut_plan}-tp", f"{fut_plan}-sl",
                1, 0.01, "1000", 20, 100000.0, 97000.0, 104000.0, None, 1.0,
                50.0, 0,
            ),
        )
        fut_sig_id = int(fut_cur.lastrowid)
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,agent,mode,direction,sent_at,plan_id,"
            "intent_status,order_status,entry_order_id,entry_new_client_order_id,"
            "tp_algo_id,list_client_order_id,above_client_order_id,below_client_order_id,"
            "entry_filled,executed_qty,sellable_qty,qty,leverage,entry_price,sl,tp1,tp2,tp1_share) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                9, "BTCUSDT", "BTCUSDT", "ToTo", "spot", "BUY",
                "2026-12-19T07:00:00+00:00", spot_plan,
                "entry_accepted", "NEW", "77002", None,  # legacy NULL entry_new_client_order_id!
                "99001", f"{spot_plan}-list", f"{spot_plan}-tp", f"{spot_plan}-sl",
                0, 0.0, 0.0, "100", 1, 100000.0, 97000.0, 104000.0, None, 1.0,
            ),
        )
        conn.execute(
            "INSERT INTO plan_event_notifications(user_id,chat_id,signal_id,kind,event_key,payload,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (9, 9, fut_sig_id, "entry_filled", f"{fut_sig_id}:entry_filled", "{}", "2026-12-19T07:01:00+00:00"),
        )
        conn.execute(
            "INSERT INTO plan_close_notifications(user_id,chat_id,signal_id,payload,created_at) "
            "VALUES(?,?,?,?,?)",
            (9, 9, fut_sig_id, "{}", "2026-12-19T07:02:00+00:00"),
        )
        conn.commit()

    # User turns OFF ToTo in both Futures and Spot:
    m._update_market_agent_selection(9, "futures", ["ETHUSDT"])
    m._update_market_agent_selection(9, "spot", [])

    # 1. Queued unsent event + close notifications were purged on handoff:
    with sqlite3.connect(analyze.DB_PATH) as conn:
        pending_evt = conn.execute(
            "SELECT COUNT(*) FROM plan_event_notifications WHERE signal_id=?", (fut_sig_id,)
        ).fetchone()[0]
        pending_cls = conn.execute(
            "SELECT COUNT(*) FROM plan_close_notifications WHERE signal_id=?", (fut_sig_id,)
        ).fetchone()[0]
    assert pending_evt == 0
    assert pending_cls == 0

    # Track any exchange mutations — MUST remain empty!
    exchange_mutations: list[str] = []
    monkeypatch.setattr(
        binance_executor, "cancel_futures_algo_orders",
        lambda *a, **kw: exchange_mutations.append("cancel_futures_algo_orders") or [],
    )
    monkeypatch.setattr(
        binance_executor, "spot_cancel_oco",
        lambda *a, **kw: exchange_mutations.append("spot_cancel_oco"),
    )
    monkeypatch.setattr(
        binance_executor, "add_isolated_position_margin",
        lambda *a, **kw: exchange_mutations.append("add_isolated_position_margin"),
    )
    monkeypatch.setattr(
        binance_executor, "cancel_spot_entry_remainder",
        lambda *a, **kw: exchange_mutations.append("cancel_spot_entry_remainder") or {"confirmed": True},
    )
    monkeypatch.setattr(
        binance_executor, "cancel_futures_entry_remainder",
        lambda *a, **kw: exchange_mutations.append("cancel_futures_entry_remainder") or {"confirmed": True},
    )

    # 2. Stale sweeps MUST keep user_controlled TP/SL algos and Spot OCOs untouched:
    monkeypatch.setattr(
        binance_executor, "open_futures_algo_orders",
        lambda keys, sym: [
            {"algoId": "88001", "clientAlgoId": f"{fut_plan}-tp"},
            {"algoId": "88002", "clientAlgoId": f"{fut_plan}-sl"},
        ],
    )
    monkeypatch.setattr(
        binance_executor, "open_spot_oco_lists",
        lambda keys, sym: [
            {"orderListId": 99001, "listClientOrderId": f"{spot_plan}-list"},
        ],
    )
    assert protection.cancel_stale_futures_algos(9, "BTCUSDT", ("k", "s")) == []
    assert protection.cancel_stale_spot_ocos(9, "BTCUSDT", ("k", "s")) == []

    # 3. Entry cOID exclusion includes `{plan_id}-e` even when entry_new_client_order_id was NULL:
    assert f"{fut_plan}-e" in recovery._user_controlled_entry_coids(9, "futures")
    assert f"{spot_plan}-e" in recovery._user_controlled_entry_coids(9, "spot")

    # 4. Isolated-margin top-up MUST NOT pump or call Binance:
    topup = protection._futures_topup_isolated_margin(9, ("k", "s"), fut_plan)
    assert topup["topped"] == 0.0
    assert topup["closed"] is False
    assert "user_controlled" in topup["reason"]

    # 5. User-stream events, REST reconcile, Spot protection, TP-before-entry, and intent recovery MUST no-op:
    evt_fut = protection.handle_futures_algo_update(
        9, ("k", "s"),
        {"e": "ALGO_UPDATE", "o": {"s": "BTCUSDT", "aid": "88001", "caid": f"{fut_plan}-tp", "X": "FILLED"}},
    )
    assert evt_fut["handled"] is False

    evt_spot = protection.handle_spot_user_event(
        9, ("k", "s"),
        {"e": "listStatus", "s": "BTCUSDT", "g": 99001, "C": f"{spot_plan}-list", "L": "ALL_DONE"},
    )
    assert evt_spot["handled"] is False

    assert protection.reconcile_futures_plan_protection(9)["triggered"] == 0
    assert analyze.ensure_spot_protection(9)["protected"] == 0
    assert recovery.cancel_waiting_entries_hit_tp(9)["cancelled"] == []
    assert analyze.recover_intent_ledger(9, ("k", "s"), "futures") == []
    assert analyze.recover_intent_ledger(9, ("k", "s"), "spot") == []

    # 6. Late background `update_signal_orders` or `_upsert_intent` MUST NOT overwrite user_controlled:
    assert recovery.update_signal_orders(fut_plan, user_id=9, order_status="placed") == 0
    analyze._upsert_intent(
        9, "futures", "BTCUSDT", "BTCUSDT", "LONG", fut_plan,
        f"{fut_plan}-e", f"{fut_plan}-tp", None, f"{fut_plan}-sl",
        1000.0, 100000.0, 104000.0, None, 97000.0, "placed",
    )

    with sqlite3.connect(analyze.DB_PATH) as conn:
        rows = conn.execute(
            "SELECT plan_id, order_status, intent_status FROM auto_scan_signals ORDER BY plan_id"
        ).fetchall()
    assert rows == [
        (fut_plan, "user_controlled", "user_controlled"),
        (spot_plan, "user_controlled", "user_controlled"),
    ]
    assert exchange_mutations == []



