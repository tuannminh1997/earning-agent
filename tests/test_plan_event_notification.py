"""The two plan-event messages (`entry filled` / `entry cancelled before the fill`).

They reuse the plan-close plumbing end to end — the `plan_event_notifications` queue, the
`sent_at` marker, the per-item-tolerant drain and a 60 s scheduler job — so the tests here
mirror `tests/test_plan_close_notification.py` and pin the five properties that matter:

  (a) a fill queues exactly one message, whose text is `format_entry_filled_notification`, and
      a second tick (or a restarted watcher) sends nothing;
  (b) a TP-hit cancel queues exactly one `format_entry_cancelled_notification`, naming TP1 vs
      TP2 from the level that was actually hit;
  (c) a failed send stays queued and retries without blocking another plan's message;
  (d) the header follows style B per market: Spot renders no `x{lev}` segment at all;
  (e) no chat id ⇒ no send at all, and the reason is logged once (never per tick).
"""

import asyncio
import json
import os
import sqlite3

import pytest

from core import analyze
from core import analyze_protection
from credentials import auth
from credentials import key_store
from execution import executor as binance_executor
from scheduler import symbol_control as sc
from scheduler.miniapp_telegram import (
    format_entry_cancelled_notification,
    format_entry_filled_notification,
    format_plan_notification,
)
from trading import recovery


def _fresh(monkeypatch, tmp_path):
    db = os.path.join(tmp_path, "plan_events.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    # The "log once" sets are module state: every test starts with a clean slate.
    monkeypatch.setattr(recovery, "_PLAN_EVENT_SKIP_LOGGED", set())
    monkeypatch.setattr(analyze_protection, "_PLAN_EVENT_SKIPPED_LOGGED", set())
    return db


def _set_notifications(monkeypatch, enabled: bool):
    monkeypatch.setattr(
        auth, "get_plan_notifications_enabled", lambda user_id: enabled)


def _insert_plan(db, *, plan_id="spot-7-1", mode="spot", user_id=7, chat_id=99,
                 direction="BUY", symbol="ETHUSDT", agent="ToTo", entry=2710.0,
                 sl=2600.0, tp1=2750.0, tp2=2800.0, tp1_share=0.8, qty=2000.0,
                 leverage=20, executed_qty=0.01, entry_filled=1,
                 order_status="protected", intent_status="protected",
                 entry_order_id=None):
    with sqlite3.connect(db) as conn:
        cursor = conn.execute(
            """
            INSERT INTO auto_scan_signals
                (user_id, chat_id, symbol, exchange_symbol, mode, direction, plan_id,
                 agent, sent_at, order_status, intent_status, entry_filled,
                 executed_qty, entry_price, sl, tp1, tp2, tp1_share, qty, leverage,
                 entry_order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, chat_id, symbol, symbol, mode, direction, plan_id, agent,
             "2026-11-08T10:00:00+00:00", order_status, intent_status,
             entry_filled, executed_qty, entry, sl, tp1, tp2, tp1_share, qty,
             leverage, entry_order_id or f"{plan_id}-oid"),
        )
        conn.commit()
        return int(cursor.lastrowid)


class _FakeBot:
    """Telegram stand-in: records messages, can fail for ONE chat id only."""

    def __init__(self, fail_chat_ids=()):
        self.fail_chat_ids = set(fail_chat_ids)
        self.messages = []

    async def send_message(self, chat_id, text, reply_markup=None):
        if int(chat_id) in self.fail_chat_ids:
            raise RuntimeError("telegram down")
        self.messages.append((chat_id, text))


def _drain(bot):
    return asyncio.run(analyze._send_pending_plan_event_notifications(bot))


def _queued(kind=None, user_id=7):
    items = analyze.pending_plan_event_notifications(user_id)
    if kind is not None:
        items = [item for item in items if item["kind"] == kind]
    return items


# ─── (a) entry filled: one message, exact text, sent once ───────────────────────────────

class _Clock:
    """`core.analyze.time` stand-in: each read jumps forward so the watcher exits fast."""

    def __init__(self, step=400.0):
        self.now = 1000.0
        self.step = step

    def time(self):
        self.now += self.step
        return self.now


def _run_spot_fill_watcher(monkeypatch, *, plan_id, user_id=7):
    """Drive the REAL spot fill watcher until it attaches the OCO (= the fill is resolved)."""
    monkeypatch.setattr(analyze, "time", _Clock())
    monkeypatch.setattr(analyze, "_plan_is_bot_managed", lambda *a, **k: True)
    monkeypatch.setattr(
        binance_executor, "spot_order_state",
        lambda *a, **k: {"status": "FILLED", "executed": "1.5", "order_id": 555,
                         "sellable_qty": "1.5"})
    monkeypatch.setattr(
        binance_executor, "attach_spot_oco",
        lambda *a, **k: {"oco_list_id": 11, "tp2_oco_list_id": None})
    asyncio.run(analyze._watch_spot_fill_and_protect(
        user_id=user_id, symbol="ETHUSDT", plan_id=plan_id,
        client_order_id=f"{plan_id}-e", sl=2600.0, tp1=2750.0, tp2=2800.0,
        tp1_share=0.8, prediction_id=None, keys=("k", "s"),
    ))


def test_entry_filled_queues_exactly_one_formatted_message(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    _insert_plan(db, plan_id="spot-7-1")

    _run_spot_fill_watcher(monkeypatch, plan_id="spot-7-1")

    queued = _queued("entry_filled")
    assert len(queued) == 1, "the fill must queue exactly one message"
    payload = json.loads(queued[0]["payload"])
    assert queued[0]["chat_id"] == 99
    assert payload["qty"] == pytest.approx(1.5), "the FILLED quantity, not the ordered one"
    assert payload["mode"] == "spot"
    assert payload["entry"] == pytest.approx(2710.0)
    # `auto_scan_signals.qty` is TEXT (the notional the agent opened with); the message layer
    # parses it, so the payload keeps the raw ledger value.
    assert float(payload["usdt"]) == pytest.approx(2000.0)
    assert payload["tp1_share"] == pytest.approx(0.8)
    assert format_entry_filled_notification(payload).splitlines()[2] == (
        "✅ Entry khớp 2,710.00 · 1.5000 ETH")

    bot = _FakeBot()
    assert _drain(bot) == 1
    assert len(bot.messages) == 1
    assert bot.messages[0][0] == 99
    assert bot.messages[0][1] == format_entry_filled_notification(payload)
    assert _queued() == [], "the sent marker must clear the queue"

    # A second tick sends nothing …
    assert _drain(bot) == 0
    assert len(bot.messages) == 1
    # … and a RESTARTED watcher (the row is still there) cannot queue it again either.
    _run_spot_fill_watcher(monkeypatch, plan_id="spot-7-1")
    assert _queued() == []
    assert _drain(bot) == 0
    assert len(bot.messages) == 1


def test_entry_filled_topup_amount_is_reported(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db, plan_id="futu-7-1", mode="futures", direction="LONG",
                             symbol="BTCUSDT", entry=100.0, sl=95.0, tp1=110.0,
                             tp2=120.0)

    analyze.enqueue_plan_event_notification(
        "entry_filled", signal_id=signal_id, extra={"qty": 0.5, "topup": 40.0})

    payload = json.loads(_queued("entry_filled")[0]["payload"])
    assert payload["topup"] == pytest.approx(40.0)
    assert format_entry_filled_notification(payload).splitlines()[-1] == (
        "Đã gắn TP/SL · đã bơm 40.00 USDT")


# ─── (b) TP hit before the entry filled ─────────────────────────────────────────────────

def _cancel_setup(monkeypatch, db, prices):
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze, "get_current_price_raw",
                        lambda symbol, market="futures": prices[market])
    monkeypatch.setattr(
        binance_executor, "cancel_futures_entry_remainder",
        lambda *a, **k: {"confirmed": True, "status": "CANCELED", "executed": 0.0})
    monkeypatch.setattr(
        binance_executor, "cancel_spot_entry_remainder",
        lambda *a, **k: {"confirmed": True, "status": "CANCELED", "executed": 0.0})


def test_tp_hit_before_entry_queues_one_message_naming_the_level(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    _insert_plan(db, plan_id="futu-tp2-hit", mode="futures", direction="LONG",
                 symbol="BTCUSDT", entry=100.0, sl=90.0, tp1=110.0, tp2=120.0,
                 qty=200.0, leverage=5, executed_qty=0.0, entry_filled=0,
                 order_status="placed", intent_status="entry_accepted")
    _insert_plan(db, plan_id="futu-tp1-hit", mode="futures", direction="LONG",
                 symbol="ETHUSDT", entry=50.0, sl=40.0, tp1=60.0, tp2=None,
                 qty=200.0, leverage=5, executed_qty=0.0, entry_filled=0,
                 order_status="placed", intent_status="entry_accepted")
    _cancel_setup(monkeypatch, db, {"futures": 130.0, "spot": 0.0})

    result = analyze.cancel_waiting_entries_hit_tp()
    assert len(result["cancelled"]) == 2

    queued = _queued("entry_cancelled")
    assert len(queued) == 2, "one cancel message per plan, never two"
    payloads = {json.loads(item["payload"])["symbol"]: json.loads(item["payload"])
                for item in queued}
    assert payloads["BTCUSDT"]["tp_hit"] == "TP2"
    assert payloads["BTCUSDT"]["close_reason"] == "TP2_BEFORE_ENTRY"
    assert payloads["ETHUSDT"]["tp_hit"] == "TP1"

    bot = _FakeBot()
    assert _drain(bot) == 2
    # The cancelled message is the neutral (🟡) style: no side token, so key by symbol.
    texts = {symbol: text for _, text in bot.messages
             for symbol in ("BTCUSDT", "ETHUSDT") if symbol in text.splitlines()[1]}
    assert texts["BTCUSDT"] == format_entry_cancelled_notification(payloads["BTCUSDT"])
    assert texts["BTCUSDT"].splitlines()[2] == (
        "❌ Hủy lệnh chờ — chạm TP khi entry chưa khớp")
    assert texts["ETHUSDT"].splitlines()[2] == (
        "❌ Hủy lệnh chờ — chạm TP khi entry chưa khớp")
    assert _queued() == []

    # Re-running the cancel job cannot resurrect the message: the rows are terminated and the
    # `(signal_id, kind)` key is unique even if the job reaches the UPDATE again.
    analyze.cancel_waiting_entries_hit_tp()
    assert _queued() == []
    assert _drain(bot) == 0
    assert len(bot.messages) == 2


# ─── (c) a failed send retries without blocking the next plan ───────────────────────────

def test_failed_send_stays_queued_and_does_not_block_another_plan(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    first = _insert_plan(db, plan_id="spot-7-1", chat_id=99)
    second = _insert_plan(db, plan_id="spot-7-2", chat_id=200, symbol="BTCUSDT",
                          direction="SELL")
    analyze.enqueue_plan_event_notification("entry_filled", signal_id=first)
    analyze.enqueue_plan_event_notification("entry_filled", signal_id=second)
    assert len(_queued()) == 2

    bot = _FakeBot(fail_chat_ids=(99,))
    assert _drain(bot) == 1, "the second plan must still be delivered"
    assert [chat for chat, _ in bot.messages] == [200]
    remaining = _queued()
    assert len(remaining) == 1 and remaining[0]["user_id"] == 7

    # Next tick: Telegram is back → the failed one is retried, and only once.
    healthy = _FakeBot()
    assert _drain(healthy) == 1
    assert [chat for chat, _ in healthy.messages] == [99]
    assert _queued() == []
    assert _drain(healthy) == 0
    assert len(healthy.messages) == 1


def test_drain_skips_while_already_running(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    assert analyze._PLAN_EVENT_DRAIN_LOCK.acquire(blocking=False)
    try:
        assert asyncio.run(
            analyze._send_pending_plan_event_notifications(_FakeBot())) == 0
    finally:
        analyze._PLAN_EVENT_DRAIN_LOCK.release()


def test_entry_notification_job_calls_the_drain(monkeypatch):
    called = []

    async def fake_drain(bot):
        called.append(bot)
        return 1

    monkeypatch.setattr(analyze, "_send_pending_plan_event_notifications", fake_drain)

    class Ctx:
        bot = object()

    asyncio.run(sc.job_plan_entry_notifications(Ctx()))
    assert len(called) == 1


# ─── (d) Spot vs Futures header ────────────────────────────────────────────────────────

def test_spot_header_omits_leverage_and_size_but_futures_shows_them(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    futures_id = _insert_plan(db, plan_id="futu-7-1", mode="futures", direction="LONG",
                              symbol="BTCUSDT", qty=2000.0, leverage=20)
    spot_id = _insert_plan(db, plan_id="spot-7-1", mode="spot", direction="BUY",
                           symbol="ETHUSDT", qty=2000.0, leverage=20,
                           chat_id=99)
    analyze.enqueue_plan_event_notification("entry_filled", signal_id=futures_id)
    analyze.enqueue_plan_event_notification("entry_filled", signal_id=spot_id)

    bot = _FakeBot()
    assert _drain(bot) == 2
    by_symbol = {text.splitlines()[1].split()[2]: text for _, text in bot.messages}

    # Style B never repeats leverage on the "entry filled" line …
    assert by_symbol["BTCUSDT"].splitlines()[1] == "🟢 LONG BTCUSDT · ToTo"
    assert "x20" not in by_symbol["BTCUSDT"]
    # … and the Spot header has no leverage segment at all, even though the ledger row of a
    # Spot plan can still carry the agent's leverage setting.
    assert by_symbol["ETHUSDT"].splitlines()[1] == "🟢 LONG ETHUSDT · ToTo"
    assert "x20" not in by_symbol["ETHUSDT"]

    # The same payloads prove the shared rule: the plan-created header (with_leverage=True)
    # renders `x{lev} · {USDT} USDT` for Futures and drops ONLY the leverage × for Spot.
    futures_payload = json.loads(_payload_of(futures_id, "entry_filled"))
    spot_payload = json.loads(_payload_of(spot_id, "entry_filled"))
    assert format_plan_notification(futures_payload).splitlines()[1] == (
        "🟢 LONG BTCUSDT · ToTo · x20 · 2,000.00 USDT")
    assert format_plan_notification(spot_payload).splitlines()[1] == (
        "🟢 LONG ETHUSDT · ToTo · 2,000.00 USDT")
    assert "x20" not in format_plan_notification(spot_payload)


def _payload_of(signal_id, kind):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        row = conn.execute(
            "SELECT payload FROM plan_event_notifications "
            "WHERE event_key=? LIMIT 1", (f"{signal_id}:{kind}",)).fetchone()
    assert row is not None, f"no queued {kind} for signal {signal_id}"
    return row[0]


# ─── (e) no chat id ⇒ nothing sent, logged once ────────────────────────────────────────

def test_missing_chat_id_queues_nothing_and_logs_once(monkeypatch, tmp_path, capsys):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db, plan_id="spot-7-nochat", chat_id=None, user_id=8)

    analyze.enqueue_plan_event_notification("entry_filled", signal_id=signal_id)
    analyze.enqueue_plan_event_notification("entry_filled", signal_id=signal_id)

    assert analyze.pending_plan_event_notifications() == [], "no chat ⇒ nothing queued"
    bot = _FakeBot()
    assert _drain(bot) == 0
    assert bot.messages == []
    out = capsys.readouterr().out
    assert out.count("[PLAN_EVENT_NOTIFICATION_SKIPPED]") == 1, "the reason is logged once"
    assert "reason=no chat id" in out


def test_missing_chat_id_on_a_queued_row_is_dropped_with_one_log(monkeypatch, tmp_path,
                                                                capsys):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db, plan_id="spot-7-1")
    analyze.enqueue_plan_event_notification("entry_filled", signal_id=signal_id)
    # Someone (or a legacy row) left the destination empty after the row was queued.
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE plan_event_notifications SET chat_id=NULL")
        conn.commit()

    bot = _FakeBot()
    assert _drain(bot) == 0
    assert bot.messages == []
    assert _drain(bot) == 0
    out = capsys.readouterr().out
    assert out.count("[PLAN_EVENT_NOTIFICATION_SKIPPED]") == 1
    assert analyze.pending_plan_event_notifications() == []


def test_disabled_notifications_queue_nothing(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, False)
    signal_id = _insert_plan(db, plan_id="spot-7-1")
    analyze.enqueue_plan_event_notification("entry_filled", signal_id=signal_id)
    assert analyze.pending_plan_event_notifications() == []
    assert _drain(_FakeBot()) == 0
