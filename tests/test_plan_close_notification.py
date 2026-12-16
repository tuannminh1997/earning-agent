import asyncio
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from core import analyze
from credentials import auth
import pytest
from scheduler.miniapp_telegram import format_plan_close_notification


def _fresh(monkeypatch, tmp_path):
    db = os.path.join(tmp_path, "close_notifications.db")
    monkeypatch.setattr(analyze, "DB_PATH", db)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(
        analyze, "refresh_auto_scan_futures_pnl",
        lambda *args, **kwargs: {"updated": 0})
    analyze.init_auto_scan_db()
    return db


def _set_notifications(monkeypatch, enabled: bool):
    monkeypatch.setattr(
        auth, "get_plan_notifications_enabled", lambda user_id: enabled)


def _insert_plan(db, *, filled=True, realized=6.0, entry_commission=0.94):
    with sqlite3.connect(db) as conn:
        conn.execute(
            """
            INSERT INTO auto_scan_signals
                (user_id, chat_id, symbol, mode, direction, plan_id, agent,
                 sent_at, order_status, intent_status, entry_filled, executed_qty,
                 realized_pnl, entry_commission, entry_price, sl, tp1, tp2)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (7, 99, "BTCUSDT", "futures", "SHORT", "futu-7-1", "ToTo",
             "2026-11-06T13:00:00+00:00",
             "placed", "placed", 1 if filled else 0, 0.01 if filled else 0.0,
             realized, entry_commission, 75975.0, 77928.0, 75446.0, 75158.0),
        )
        conn.commit()
        return conn.execute("SELECT id FROM auto_scan_signals").fetchone()[0]


def test_mark_closed_enqueues_pnl_result(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    pending = analyze.pending_plan_close_notifications(7)
    assert len(pending) == 1
    payload = json.loads(pending[0]["payload"])
    assert payload["pnl"] == pytest.approx(5.06)
    assert payload["direction"] == "SHORT"
    assert payload["symbol"] == "BTCUSDT"
    assert payload["agent"] == "ToTo"
    assert payload["mode"] == "futures"
    assert payload["entry"] == pytest.approx(75975.0)
    assert payload["sl"] == pytest.approx(77928.0)
    assert payload["tp1"] == pytest.approx(75446.0)
    assert payload["tp2"] == pytest.approx(75158.0)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    assert len(analyze.pending_plan_close_notifications(7)) == 1


def test_unfilled_plan_does_not_enqueue(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db, filled=False, realized=0.0, entry_commission=0.0)
    analyze._mark_signal_closed(signal_id, "UNKNOWN")
    assert analyze.pending_plan_close_notifications(7) == []


def test_disabled_notifications_skip_close_result(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, False)
    signal_id = _insert_plan(db)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    assert analyze.pending_plan_close_notifications(7) == []
    sent = asyncio.run(analyze._send_pending_plan_close_notifications(_FakeBot()))
    assert sent == 0


def test_format_close_notification_matches_requested_layout():
    """Style B — case 4: plan closed, realized PnL signed and measured on the position."""
    text = format_plan_close_notification({
        "closed_at": "2026-11-06T13:25:00+00:00",
        "pnl": 5.06,
        "direction": "SHORT",
        "symbol": "BTCUSDT",
        "agent": "ToTo",
        "mode": "futures",
        "entry": 75975,
        "exit": 75158,
        "close_reason": "TP2",
        "usdt": 50,
        "sl": 77928,
        "tp1": 75446,
        "tp2": 75158,
        "tp1_share": 0.8,
    })
    assert text == (
        "2026-11-06 20:25\n"
        "🔴 SHORT BTCUSDT · ToTo\n"
        "✅ Đóng plan — TP khớp\n"
        "Entry: 75,975.00\n"
        "Exit: 75,158.00\n"
        "📈 PnL: +5.06 USDT"
    )
    negative = format_plan_close_notification({
        "closed_at": "2026-11-06T13:25:00+00:00",
        "pnl": -2.5,
        "direction": "BUY",
        "symbol": "ETHUSDT",
        "agent": "FiFi",
        "entry": 200,
        "exit": 190,
        "close_reason": "SL",
        "usdt": 100,
        "sl": 180,
        "tp1": 220,
        "tp2": None,
        "tp1_share": 0.8,
    })
    assert negative.splitlines() == [
        "2026-11-06 20:25",
        "🟢 LONG ETHUSDT · FiFi",
        "✅ Đóng plan — SL khớp",
        "Entry: 200.00",
        "Exit: 190.00",
        "📉 PnL: -2.50 USDT",
    ]
    flat = format_plan_close_notification({"pnl": 0, "direction": "SHORT"})
    assert flat.splitlines()[-1] == "PnL: 0.00 USDT"


class _FakeBot:
    def __init__(self, fail=False):
        self.fail = fail
        self.messages = []

    async def send_message(self, chat_id, text, reply_markup=None):
        if self.fail:
            raise RuntimeError("telegram down")
        self.messages.append((chat_id, text))


def _drain(bot):
    return asyncio.run(analyze._send_pending_plan_close_notifications(bot))


def test_pending_close_notifications_are_sent_once(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    bot = _FakeBot()
    assert _drain(bot) == 0, "vòng đầu chỉ quan sát PNL, chưa gửi"
    assert bot.messages == []
    assert len(analyze.pending_plan_close_notifications(7)) == 1
    sent = _drain(bot)
    assert sent == 1
    assert len(bot.messages) == 1
    assert bot.messages[0][0] == 99
    assert "SHORT BTCUSDT · ToTo" in bot.messages[0][1]
    assert "PnL: +5.06 USDT" in bot.messages[0][1]
    # The exit price is read back from the ledger (close_price), not lost on refresh.
    assert "Exit: 75,158.00" in bot.messages[0][1]
    assert analyze.pending_plan_close_notifications(7) == []


def test_uses_latest_pnl_when_exit_fills_arrive_late(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db, realized=2.539199, entry_commission=0.395278)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    bot = _FakeBot()
    assert _drain(bot) == 0
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET realized_pnl=4.63551545 WHERE id=?",
            (signal_id,))
        conn.commit()
    assert _drain(bot) == 0, "PNL vừa đổi → phải quan sát lại, chưa gửi"
    assert bot.messages == []
    assert _drain(bot) == 0
    assert _drain(bot) == 1
    assert "PnL: +4.24 USDT" in bot.messages[0][1]


def test_user_controlled_plan_gets_no_close_result(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET intent_status='user_controlled', "
            "order_status='user_controlled' WHERE id=?", (signal_id,))
        conn.commit()
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    assert analyze.pending_plan_close_notifications(7) == []
    assert _drain(_FakeBot()) == 0


def test_pending_result_dropped_if_plan_becomes_user_controlled(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    assert len(analyze.pending_plan_close_notifications(7)) == 1
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET intent_status='user_controlled' "
            "WHERE id=?", (signal_id,))
        conn.commit()
    bot = _FakeBot()
    assert _drain(bot) == 0
    assert bot.messages == []
    assert analyze.pending_plan_close_notifications(7) == []


def test_pending_close_result_dropped_when_toggle_turned_off(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    assert len(analyze.pending_plan_close_notifications(7)) == 1
    _set_notifications(monkeypatch, False)
    bot = _FakeBot()
    sent = _drain(bot)
    assert sent == 0
    assert bot.messages == []
    assert analyze.pending_plan_close_notifications(7) == []


def test_failed_close_notification_stays_pending(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    bot = _FakeBot(fail=True)
    assert _drain(bot) == 0
    assert _drain(bot) == 0
    assert bot.messages == []
    assert len(analyze.pending_plan_close_notifications(7)) == 1


def test_drain_skips_when_already_running(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    assert analyze._PLAN_CLOSE_DRAIN_LOCK.acquire(blocking=False)
    try:
        assert asyncio.run(
            analyze._send_pending_plan_close_notifications(_FakeBot())) == 0
    finally:
        analyze._PLAN_CLOSE_DRAIN_LOCK.release()


def test_close_notification_job_calls_drain(monkeypatch):
    from scheduler import symbol_control as sc

    called = []

    async def fake_drain(bot):
        called.append(bot)
        return 1

    monkeypatch.setattr(analyze, "_send_pending_plan_close_notifications", fake_drain)

    class Ctx:
        bot = object()

    asyncio.run(sc.job_plan_close_notifications(Ctx()))
    assert len(called) == 1


def _backdate_pending(db, seconds=200):
    old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT id, payload FROM plan_close_notifications LIMIT 1").fetchone()
        payload = json.loads(row[1])
        payload["closed_at"] = old
        conn.execute(
            "UPDATE plan_close_notifications SET payload=?, created_at=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False), old, row[0]))
        conn.commit()


def test_deadline_sends_total_pnl_without_waiting_for_observation(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    signal_id = _insert_plan(db, realized=2.539199, entry_commission=0.395278)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET realized_pnl=4.63551545 WHERE id=?",
            (signal_id,))
        conn.commit()
    _backdate_pending(db, seconds=400)
    bot = _FakeBot()
    assert _drain(bot) == 1, "vượt deadline phải gửi ngay vòng đầu tiên"
    assert "PnL: +4.24 USDT" in bot.messages[0][1]
    assert analyze.pending_plan_close_notifications(7) == []


def test_drain_refreshes_futures_pnl_before_reading(monkeypatch, tmp_path):
    db = _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, True)
    calls = []
    monkeypatch.setattr(
        analyze, "refresh_auto_scan_futures_pnl",
        lambda uid=None: (calls.append(uid), {"updated": 0})[1])
    signal_id = _insert_plan(db)
    analyze._mark_signal_closed(signal_id, "TP2", 75158.0)
    assert _drain(_FakeBot()) == 0
    assert calls == [7], "phải đọc lại tổng PNL từ sàn trước khi chốt tin"


def test_scan_cycle_sends_nothing_while_notifications_off(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    _set_notifications(monkeypatch, False)
    monkeypatch.setattr(analyze, "maintain_auto_scan_daily_window", lambda *a, **k: {})
    monkeypatch.setattr(analyze, "_normalize_auto_scan_modes", lambda: ["futures"])
    monkeypatch.setattr(
        analyze, "should_run_auto_scan_now",
        lambda market="futures": (True, {
            "slot": "2026-11-07T00:00:00+00:00",
            "next_slot": "2026-11-07T01:00:00+00:00",
        }),
    )
    monkeypatch.setattr(analyze, "claim_auto_scan_slot", lambda slot, market: True)
    monkeypatch.setattr(analyze, "get_auto_scan_enabled_users", lambda: [
        {"user_id": 7, "chat_id": 99, "symbols": "BTCUSDT", "market": "futures"},
    ])
    monkeypatch.setattr(auth, "is_admin", lambda uid: True)
    monkeypatch.setattr(auth, "is_user_whitelisted", lambda uid: True)

    async def fake_scan(*args, **kwargs):
        return {"plan_notification": {
            "created_at": "2026-11-07T10:00:00+00:00",
            "direction": "SHORT", "entry": 1, "sl": 2, "tp1": 3, "tp2": 4,
        }}

    monkeypatch.setattr(analyze, "auto_scan_symbol_for_user", fake_scan)
    bot_off = _FakeBot()
    payload_off = asyncio.run(analyze._run_auto_scan_cycle(bot=bot_off, force=True))
    assert bot_off.messages == []
    assert payload_off["sent"] == 0

    _set_notifications(monkeypatch, True)
    bot_on = _FakeBot()
    payload_on = asyncio.run(analyze._run_auto_scan_cycle(bot=bot_on, force=True))
    assert len(bot_on.messages) == 1
    assert payload_on["sent"] == 1
