"""Emoji icons on the user-facing Telegram messages — one test per template.

The agreed table (one icon at the START of a labelled line, identical in every builder):

    LONG 🟢 / SHORT 🔴 / no side ➖ · entry ➡️ · TP1 🎯 · TP2 🏁 · SL 🛑
    quantity/capital 📦 · leverage ⚡ · coin 🪙
    realized PnL: profit 📈 / loss 📉 / zero ➖
    pending ⏳ · filled ✅ · cancelled ❌ · warning ⚠️ · unknown 🚨

Each template test asserts the four things the change had to guarantee:

(a) the icon set is EXACTLY the agreed one (no stray glyph, none missing),
(b) the Vietnamese wording/spacing/line order is unchanged (`_labels()` == the pre-icon text),
(c) the realized-PnL line picks 📈 / 📉 by sign (and ➖ at exactly zero),
(d) no icon can sit inside a ``<code>``/``<pre>`` segment — every icon is the first token of
    its line, so it can never land inside a value or a formatted segment.
"""

import asyncio
import os
import re

import pytest

from api import server as api_server
from core import analyze
from core import analyze_scan
from core import telegram_icons as icons
from core.analyze_prompts import render_plan_text
from credentials import key_store
from scheduler.miniapp_telegram import (
    format_plan_close_notification,
    format_plan_notification,
)

#: The agreed table: meaning → glyph.
ICON_TABLE = {
    "direction LONG": "🟢",
    "direction SHORT": "🔴",
    "no side": "➖",
    "neutral — cancelled / pending": "🟡",
    "entry price": "➡️",
    "TP1": "🎯",
    "TP2": "🏁",
    "SL": "🛑",
    "quantity / capital": "📦",
    "leverage": "⚡",
    "coin / market": "🪙",
    "realized PnL — profit": "📈",
    "realized PnL — loss": "📉",
    "realized PnL — zero": "➖",
    "pending / queued": "⏳",
    "filled / placed": "✅",
    "cancelled / expired": "❌",
    "warning": "⚠️",
    "unknown / needs check": "🚨",
}
ALL_ICONS = tuple(ICON_TABLE.values())
_ALTERNATION = "|".join(
    re.escape(icon) for icon in sorted(set(ALL_ICONS), key=len, reverse=True))


def _labels(text: str) -> str:
    """The message with every leading icon removed — the pre-icon wording must be exactly this."""
    return re.sub(rf"^(?:{_ALTERNATION}) ", "", text, flags=re.MULTILINE)


def _leading_icons(text: str) -> list[str]:
    """The icons actually used, in line order (a line counts only when the icon leads it)."""
    found = []
    for line in text.splitlines():
        token = line.split(" ", 1)[0]
        if token in ALL_ICONS:
            found.append(token)
    return found


def _assert_icons_only_lead_lines(text: str) -> None:
    """(d) — an icon is never inside a value, so it can never be inside a <code>/<pre> block."""
    for tag, inner in re.findall(r"<(code|pre)>(.*?)</\1>", text, flags=re.DOTALL):
        for icon in ALL_ICONS:
            assert icon not in inner, f"{icon} nằm trong <{tag}>"
    for line in text.splitlines():
        for icon in ALL_ICONS:
            if icon in line:
                assert line.startswith(icon + " "), f"{icon} không ở đầu dòng: {line!r}"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A throwaway SQLite file — the auto-scan/manual paths save predictions and signal rows."""
    path = os.path.join(tmp_path, "telegram_icons.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(key_store, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    analyze.init_auto_scan_db()
    analyze.init_prediction_db()
    return path


# ─── 1. The table itself ─────────────────────────────────────────────────────────────────

def test_icon_table_is_the_single_source_of_truth():
    assert set(ICON_TABLE.values()) == set(icons.ALL_ICONS)
    assert len(icons.ALL_ICONS) == len(set(icons.ALL_ICONS)), "một glyph không được mang 2 nghĩa"
    assert icons.LONG == "🟢" and icons.SHORT == "🔴" and icons.NO_SIDE == "➖"
    assert icons.NEUTRAL == "🟡", "trạng thái thứ ba của bộ chấm ba màu"
    assert icons.ENTRY == "➡️" and icons.TP1 == "🎯" and icons.TP2 == "🏁" and icons.SL == "🛑"
    assert icons.CAPITAL == "📦" and icons.LEVERAGE == "⚡" and icons.COIN == "🪙"
    assert icons.PROFIT == "📈" and icons.LOSS == "📉"
    assert icons.PENDING == "⏳" and icons.FILLED == "✅" and icons.CANCELLED == "❌"
    assert icons.WARNING == "⚠️" and icons.UNKNOWN == "🚨"


def test_direction_icon_and_pnl_icon_helpers():
    assert icons.direction_icon("LONG") == "🟢"
    assert icons.direction_icon("BUY") == "🟢"
    assert icons.direction_icon("SHORT") == "🔴"
    assert icons.direction_icon("SELL") == "🔴"
    assert icons.direction_icon("NO_TRADE") == "➖"
    assert icons.direction_icon(None) == "➖"
    assert icons.pnl_icon(5.06) == "📈"
    assert icons.pnl_icon(-2.5) == "📉"
    assert icons.pnl_icon(0) == "➖"
    assert icons.pnl_icon("không phải số") == "➖"


# ─── 2. Plan opened (scheduler.miniapp_telegram.format_plan_notification) ────────────────

def test_plan_opened_telegram_template():
    """Style B: ONE dot per message (🟢/🔴/🟡 set), then one price per line."""
    text = format_plan_notification({
        "created_at": "2026-11-08T23:40:12+00:00",
        "direction": "SHORT",
        "symbol": "BTCUSDT",
        "agent": "ToTo",
        "mode": "futures",
        "entry": 75470,
        "sl": 76810.5,
        "tp1": 74440,
        "tp2": 73400,
        "leverage": 10,
        "usdt": 100,
        "tp1_share": 0.8,
    })
    # (a) exactly one marker — the direction dot, on the header line
    assert _leading_icons(text) == ["🔴"]
    # (b) wording / line order exactly as approved
    assert _labels(text) == (
        "2026-11-09 06:40\n"
        "SHORT BTCUSDT · ToTo · x10 · 100.00 USDT\n"
        "Entry: 75,470.00\n"
        "TP: 74,440.00\n"
        "SL: 76,810.50\n"
        "Đang chờ khớp entry"
    )
    # (d)
    _assert_icons_only_lead_lines(text)

    long_side = format_plan_notification({
        "created_at": "2026-11-08T10:00:00+00:00",
        "direction": "BUY", "symbol": "ETHUSDT", "agent": "FiFi", "mode": "spot",
        "entry": 1, "sl": 2, "tp1": 3, "tp2": 4, "usdt": 270, "tp1_share": 0.8,
    })
    assert _leading_icons(long_side) == ["🟢"]
    _assert_icons_only_lead_lines(long_side)


# ─── 3. Plan closed with realized PnL ────────────────────────────────────────────────────

def test_plan_closed_telegram_template_pnl_follows_sign():
    payload = {
        "closed_at": "2026-11-06T13:25:00+00:00",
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
    }

    profit = format_plan_close_notification({**payload, "pnl": 5.06})
    # (a) + (c) realized profit → 📈 (and the 🔴 of the short side)
    assert _leading_icons(profit) == ["🔴", "✅", "📈"]
    # (b) wording / line order exactly as approved
    assert _labels(profit) == (
        "2026-11-06 20:25\n"
        "SHORT BTCUSDT · ToTo\n"
        "Đóng plan — TP khớp\n"
        "Entry: 75,975.00\n"
        "Exit: 75,158.00\n"
        "PnL: +5.06 USDT"
    )
    _assert_icons_only_lead_lines(profit)

    loss = format_plan_close_notification({**payload, "direction": "BUY", "pnl": -2.5})
    assert _leading_icons(loss) == ["🟢", "✅", "📉"]
    assert _labels(loss).splitlines()[-1] == "PnL: -2.50 USDT"
    _assert_icons_only_lead_lines(loss)

    flat = format_plan_close_notification({**payload, "pnl": 0})
    # (c) exactly zero → plain text, no marker at all on the PnL line
    assert _leading_icons(flat) == ["🔴", "✅"]
    assert _labels(flat).splitlines()[-1] == "PnL: 0.00 USDT"
    _assert_icons_only_lead_lines(flat)


# ─── 4. Plan / analysis message body ─────────────────────────────────────────────────────

def test_plan_analysis_telegram_template():
    plan = {
        "quyet_dinh": "LONG",
        "entry_thap": 59900.0, "entry_cao": 60100.0,
        "sl": 59400.0, "tp1": 61200.0, "tp2": 61800.0,
        "kich_hoat": "giá đóng nến vượt vùng",
        "bang_chung": {"entry": "ema20_1h", "sl": "đáy nến", "tp1": "đỉnh"},
        "rui_ro": ["nhiễu 15m"],
    }
    text = render_plan_text(plan, "BTCUSDT", "FUTURES", 60000.0)
    assert _leading_icons(text) == ["🪙", "🟢", "➡️", "🛑", "🎯", "⚠️"]
    assert _labels(text) == (
        "BTCUSDT — FUTURES\n"
        "QUYẾT ĐỊNH: LONG\n"
        "Giá hiện tại: 60,000.00 USDT\n"
        "Entry: 59,900.00–60,100.00\n"
        "SL: 59,400.00\n"
        "TP: 61,200.00\n"
        "Kích hoạt: giá đóng nến vượt vùng\n"
        "Bằng chứng Entry: ema20_1h\n"
        "Bằng chứng SL: đáy nến\n"
        "Bằng chứng TP: đỉnh\n"
        "Rủi ro:\n"
        "- nhiễu 15m"
    )
    _assert_icons_only_lead_lines(text)

    # The direction icon mirrors the decision: a short plan gets 🔴, NO TRADE gets ➖.
    short = render_plan_text({**plan, "quyet_dinh": "SHORT"}, "BTCUSDT", "FUTURES", 60000.0)
    assert _leading_icons(short)[1] == "🔴"
    no_trade = render_plan_text(
        {"quyet_dinh": "NO_TRADE", "ly_do": "trend chưa rõ"}, "BTCUSDT", "FUTURES", 60000.0)
    assert _leading_icons(no_trade) == ["🪙", "➖"]
    assert _labels(no_trade) == (
        "BTCUSDT — FUTURES\nQUYẾT ĐỊNH: NO TRADE\nGiá hiện tại: 60,000.00 USDT\nLý do: trend chưa rõ"
    )
    _assert_icons_only_lead_lines(no_trade)


# ─── 5. Entry filled / protection placed / pending status (order block) ──────────────────

def _stub_order_env(monkeypatch, *, real_px=2700.0, place=None):
    """Every external dependency of `_auto_execute_plan` except the message itself."""
    from execution import executor as binance_executor
    import streams.futures_user_stream as futures_stream

    monkeypatch.setattr(analyze, "_auto_scan_order_cfg",
                        lambda uid, market, symbol: {
                            "agent": "ToTo", "qty": "100", "leverage": 10, "tp1_share": 0.8,
                        })
    monkeypatch.setattr(analyze, "_auto_scan_agent_has_active_plan", lambda *a, **k: False)
    monkeypatch.setattr(analyze, "get_agent_selection_state",
                        lambda uid, m: {"user_enabled": True, "symbol": "ETHUSDT",
                                        "selection_epoch": 0, "enabled": True,
                                        "night_resume": False})
    monkeypatch.setattr(key_store, "get_api_keys", lambda uid: ("k", "s"))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: real_px)
    monkeypatch.setattr(analyze_scan, "get_current_price_raw", lambda sym, mkt: real_px)
    monkeypatch.setattr(analyze_scan, "_upsert_intent", lambda **kwargs: None)
    monkeypatch.setattr(binance_executor, "FUTURES_API_BASE", analyze.BINANCE_FUTURES_API_BASE)
    monkeypatch.setattr(binance_executor, "min_order_usdt", lambda *a, **k: {"usdt_min": 0.0001})
    monkeypatch.setattr(futures_stream, "ensure_futures_user_stream", lambda *a, **k: None)
    if place is not None:
        monkeypatch.setattr(binance_executor, "place_plan", place)


def _placed_order(**overrides):
    order = {"plan_id": "futu-eth-icon-1", "entry_order_id": 1, "tp_algo_id": 2,
             "sl_algo_id": 3, "tp2_algo_id": 4, "qty": 0.369, "entry_price": 2710.0,
             "notional_usdt": 1000.0, "qty_tp1": 0.2583, "qty_tp2": 0.1107,
             "sl1_qty": 0.2583, "sl2_qty": 0.1107, "protection_pending": True,
             "entry_status": "NEW"}
    order.update(overrides)
    return order


def test_order_placed_block_shows_entry_and_protection_state(monkeypatch):
    def place(*args, **kwargs):
        return _placed_order()

    _stub_order_env(monkeypatch, place=place)
    plan = {"entry_thap": 2690.0, "entry_cao": 2710.0, "sl": 2600.0, "tp1": 2750.0,
            "tp2": 2800.0}
    block, info = _run(analyze._auto_execute_plan(
        user_id=1, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=plan, plan_id="futu-eth-icon-1", current_price=2700.0))

    assert info["status"] == "placed", block
    # (a) placed ✅ → size/capital 📦 → TP split 🎯 → entry still pending ⏳
    assert _leading_icons(block) == ["✅", "📦", "🎯", "⏳"]
    # (b) the label wording/order is untouched
    labels = _labels(block)
    assert re.search(r"^ĐÃ ĐẶT LỆNH TỰ ĐỘNG:$", labels, flags=re.MULTILINE)
    assert re.search(
        r"^Plan: futu-eth-icon-1 \| [\d.,]+ USDT \| đòn bẩy x10 → [\d.]+ ETHUSDT$",
        labels, flags=re.MULTILINE)
    assert re.search(
        r"^Chốt lời: [\d.]+ @ TP1 2,750\.00 \+ [\d.]+ @ TP2 2,800\.00 \| "
        r"SL1 2,600\.00 cho [\d.]+ \+ SL2 2,600\.00 cho [\d.]+$",
        labels, flags=re.MULTILINE)
    assert re.search(
        r"^Entry Futures NEW — TP/SL CHƯA đặt khi entry chưa khớp; bot đang theo dõi liên tục "
        r"và sẽ gắn ngay sau khi Binance xác nhận khớp\.$",
        labels, flags=re.MULTILINE)
    _assert_icons_only_lead_lines(block)


def test_order_block_marks_unknown_entry_state_as_needs_check(monkeypatch):
    def place(*args, **kwargs):
        return _placed_order(entry_unknown=True, protection_pending=False,
                             tp_algo_id=None, tp2_algo_id=None, sl_algo_id=None)

    _stub_order_env(monkeypatch, place=place)
    plan = {"entry_thap": 2690.0, "entry_cao": 2710.0, "sl": 2600.0, "tp1": 2750.0,
            "tp2": 2800.0}
    block, info = _run(analyze._auto_execute_plan(
        user_id=1, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=plan, plan_id="futu-eth-icon-1", current_price=2700.0))

    assert info["status"] == "placed", block
    assert _leading_icons(block) == ["✅", "📦", "🎯", "🚨"]
    assert "CHƯA XÁC ĐỊNH được trạng thái entry Futures trên sàn (đọc lệnh lỗi) — " in _labels(block)
    _assert_icons_only_lead_lines(block)


# ─── 6. Cancelled plan / placement error ────────────────────────────────────────────────

def test_cancelled_plan_notice_is_marked_cancelled(monkeypatch):
    _stub_order_env(monkeypatch, real_px=2725.0)  # price already past the SL → plan void
    plan = {"entry_thap": 2695.0, "entry_cao": 2705.0, "sl": 2720.0, "tp1": 2690.0}
    block, info = _run(analyze._auto_execute_plan(
        user_id=1, mode="futures", symbol="ETHUSDT", direction="SHORT",
        plan=plan, plan_id="futu-eth-icon-2", current_price=2700.0))

    assert info["status"] == "aborted"
    assert _leading_icons(block) == ["❌"]
    assert _labels(block).splitlines()[0] == (
        "Kế hoạch bị hủy — không đặt được combo lệnh: "
        "giá thật đã chạy ra ngoài SL/TP1 của plan (hết hiệu lực).")
    assert "Không có lệnh nào trên sàn; kế hoạch KHÔNG được lưu và KHÔNG được gửi." in _labels(block)
    _assert_icons_only_lead_lines(block)


def test_cancelled_plan_with_unreadable_exchange_state_is_needs_check(monkeypatch):
    from execution import executor as binance_executor

    def boom(*args, **kwargs):
        raise binance_executor.ExecutorError(-1000, "timeout")

    _stub_order_env(monkeypatch, place=boom)
    plan = {"entry_thap": 2690.0, "entry_cao": 2710.0, "sl": 2600.0, "tp1": 2750.0}
    block, info = _run(analyze._auto_execute_plan(
        user_id=1, mode="futures", symbol="ETHUSDT", direction="LONG",
        plan=plan, plan_id="futu-eth-icon-3", current_price=2700.0))

    assert info["status"] == "aborted"
    assert _leading_icons(block) == ["❌", "🚨"]
    labels = _labels(block)
    assert "Kế hoạch bị hủy — lỗi đặt lệnh: mã -1000: timeout." in labels
    assert "Trạng thái lệnh TRÊN SÀN KHÔNG XÁC ĐỊNH (lỗi mạng)" in labels
    _assert_icons_only_lead_lines(block)


# ─── 7. Auto Scan header + execution note (full signal message) ─────────────────────────

def _seed_agent(user_id, market, symbol, qty="100", leverage=10, share=0.8):
    key_store.save_api_keys(user_id, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    analyze.set_miniapp_agent_settings(user_id, market, "ToTo", symbol, qty, leverage, share)


def test_auto_scan_message_header_and_execution_note(db, monkeypatch):
    from execution import executor as binance_executor
    import streams.futures_user_stream as futures_stream

    _seed_agent(990101, "futures", "BTCUSDT")
    monkeypatch.setattr(analyze, "prepare_analysis_context",
                        lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis",
                        lambda s, u: _json(_valid_plan()))
    monkeypatch.setattr(analyze, "get_current_price_raw", lambda sym, mkt: 60000.0)
    monkeypatch.setattr(analyze_scan, "get_current_price_raw", lambda sym, mkt: 60000.0)
    # E1 re-reads the live tick before placing; this canned plan is valid at 60,000.
    monkeypatch.setattr(analyze, "_live_price_at_placement", lambda *a, **k: _async(60000.0))
    monkeypatch.setattr(analyze, "get_agent_selection_state",
                        lambda uid, m: {"user_enabled": True, "symbol": "BTCUSDT",
                                        "selection_epoch": 0, "enabled": True,
                                        "night_resume": False})
    monkeypatch.setattr(binance_executor, "FUTURES_API_BASE", analyze.BINANCE_FUTURES_API_BASE)
    monkeypatch.setattr(binance_executor, "min_order_usdt", lambda *a, **k: {"usdt_min": 0.0001})
    monkeypatch.setattr(binance_executor, "place_plan",
                        lambda *a, **k: _placed_order(plan_id="futu-btc-990101-1"))
    monkeypatch.setattr(futures_stream, "ensure_futures_user_stream", lambda *a, **k: None)

    class FakeLog:
        entries: list

        def __init__(self):
            self.entries = []

        async def __call__(self, stage, status, reason, **kw):
            self.entries.append((stage, status, reason))
            return {"send": False, "reason": reason, "stage": stage, "status": status, **kw}

    result = _run(analyze._auto_scan_futures(
        symbol="BTCUSDT", mode="futures", user_id=990101, chat_id=1, scan_slot="s",
        ctx=_canned_ctx(), timeframe_data={}, system_prompt="SP", current_price=60000.0,
        market_snapshot="MS", feature_snapshot="FS", facts=dict(_facts()),
        log_and_return=FakeLog(),
    ))
    text = result["text"]
    assert result["send"] is True
    # (a) coin header 🪙 → plan body (🪙/🟢/➡️/🛑/🎯/🏁/⚠️) → filled ✅ → order block
    leading = _leading_icons(text)
    assert leading[0] == "🪙" and "✅" in leading
    assert "🟢" in leading and "➡️" in leading and "🛑" in leading
    # (b) the header line and the execution note keep their wording
    labels = _labels(text)
    assert labels.startswith("AUTO SCAN — BTCUSDT — FUTURES\n")
    assert "Có thể vào lệnh theo kế hoạch trong vùng Entry." in labels
    assert "Bot đã tự lưu tín hiệu Auto Scan này để theo dõi." in labels
    _assert_icons_only_lead_lines(text)


# ─── 8. Manual analysis notes (saved confirmation / usage warning) ─────────────────────

def test_manual_analysis_notes_are_marked(db, monkeypatch):
    monkeypatch.setattr(analyze, "prepare_analysis_context",
                        lambda *a, **k: _async(_canned_ctx()))
    monkeypatch.setattr(analyze, "request_json_analysis",
                        lambda s, u: _json(_valid_plan()))
    trade = _run(analyze.analyze_symbol("BTCUSDT", "futures", user_id=990102, chat_id=1))
    assert _leading_icons(trade["text"])[-1] == "✅"
    assert _labels(trade["text"]).endswith(
        "Bot đã tự lưu lệnh này để đánh giá. Gõ /history để xem danh sách lệnh đã lưu.\n"
        "_Dữ liệu chỉ dùng để hiển thị và cải thiện prompt, không truyền cho Planner._")
    _assert_icons_only_lead_lines(trade["text"])

    monkeypatch.setattr(analyze, "request_json_analysis",
                        lambda s, u: _json({"quyet_dinh": "NO_TRADE", "ly_do": "trend chưa rõ"}))
    no_trade = _run(analyze.analyze_symbol("BTCUSDT", "futures", user_id=990103, chat_id=1))
    assert _leading_icons(no_trade["text"])[-1] == "⚠️"
    assert _labels(no_trade["text"]).endswith("Lượt phân tích hôm nay vẫn bị tính.")
    _assert_icons_only_lead_lines(no_trade["text"])


# ─── 9. Insufficient-balance warning ────────────────────────────────────────────────────

def test_insufficient_balance_notice(monkeypatch):
    state = {}
    monkeypatch.setattr(analyze, "_auto_scan_state_get", lambda key: state.get(key))
    monkeypatch.setattr(analyze, "_auto_scan_state_set",
                        lambda key, value: state.__setitem__(key, value))
    reason = ("mã -2019: không đủ số dư khả dụng USDT: cần ít nhất 1.2, "
              "hiện có 0 cho lệnh FUTURES ETHUSDT.")
    notice = analyze._autoscan_balance_alert_once(77, "futures", "ETHUSDT", reason)

    assert _leading_icons(notice) == ["⚠️", "📦", "📦"]
    assert _labels(notice) == (
        "Auto Scan bỏ qua: số dư FUTURES khả dụng không đủ.\n"
        "Cần: 1.20 USDT\n"
        "Hiện có: 0.00 USDT"
    )
    _assert_icons_only_lead_lines(notice)


# ─── 10. Predictions tab Telegram copy ─────────────────────────────────────────────────

def test_predictions_telegram_copy_marks_the_coin():
    text = api_server.build_predict_telegram_text("BTCUSDT", "Giá hiện tại: 60,000 USDT")
    assert _leading_icons(text) == ["🪙"]
    lines = _labels(text).splitlines()
    assert re.match(r"^Ngày \d{1,2}/\d{1,2}/\d{4} - \d{2}:\d{2}$", lines[0])
    assert lines[1:] == [
        "Chế độ: Phân tích Spot",
        "Mã: BTCUSDT",
        "Giá hiện tại: 60,000 USDT",
    ]
    _assert_icons_only_lead_lines(text)


# ─── shared fixtures for the pipeline tests ────────────────────────────────────────────

def _async(value):
    async def _inner(*a, **k):
        return value
    return _inner()


def _json(payload):
    import json
    return json.dumps(payload, ensure_ascii=False)


def _facts():
    return {"price": 60000.0, "current_price": 60000.0, "atr14_1h": 500.0,
            "atr14_15m": 180.0, "ema20_1h": 59700.0, "ema20_15m": 59900.0,
            "h_15m_t-3": 60050.0}


def _canned_ctx():
    return {"timeframe_data": {}, "system_prompt": "SP", "current_price": 60000.0,
            "user_prompt": "UP", "feature_snapshot": "FS", "market_snapshot": "MS",
            "funding_context": None, "facts": dict(_facts())}


def _valid_plan():
    return {"quyet_dinh": "LONG", "entry_thap": 59900.0, "entry_cao": 60100.0,
            "sl": 59400.0, "tp1": 61200.0, "tp2": 61800.0,
            "kich_hoat": "giá đã đóng nến vượt vùng",
            "bang_chung": {"entry": "ema20_1h", "sl": "đáy nến", "tp1": "đỉnh"},
            "rui_ro": ["nhiễu 15m"], "do_tin_cay": 72}
