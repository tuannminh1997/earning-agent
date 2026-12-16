"""Style B — the four plan messages, one test per case.

The owner-approved layout, shared by every builder:

    {time %Y-%m-%d %H:%M}
    {DOT} {SIDE} {SYMBOL} · {AGENT} [· x{LEV} · {USDT} USDT]
    … one price per line …

Asserted per case: (a) the line order/labels, (b) 🟢 LONG / 🔴 SHORT, (c) the existing
"Không áp dụng" TP rule (ratio 0 / ratio 1 / no TP2), (d) the PnL marker by sign, and
(e) Spot drops ` · x{LEV}`. 🟡 belongs to the cancel message only.
"""

import re

from core.tp_labels import NA_LABEL
from scheduler.miniapp_telegram import (
    format_entry_cancelled_notification,
    format_entry_filled_notification,
    format_plan_close_notification,
    format_plan_notification,
)

#: The only markers style B allows, and only at the start of a line.
ALLOWED_MARKERS = ("🟢", "🔴", "🟡", "✅", "❌", "📈", "📉")


def _markers(text: str) -> list[str]:
    return [line.split(" ", 1)[0] for line in text.splitlines()
            if line.split(" ", 1)[0] in ALLOWED_MARKERS]


def _assert_clean(text: str) -> None:
    """No marker inside a line, no ``<code>``/``<pre>`` segment holding one."""
    assert "<code>" not in text and "<pre>" not in text
    for line in text.splitlines():
        for marker in ALLOWED_MARKERS:
            if marker in line:
                assert line.startswith(f"{marker} "), f"{marker} không ở đầu dòng: {line!r}"
    # No other emoji at all: every non-ASCII marker-looking glyph must be allowed.
    for glyph in re.findall(r"[\U0001F000-\U0001FAFF\u2600-\u27BF]", text):
        assert glyph in ALLOWED_MARKERS, f"icon lạ: {glyph!r}"


PLAN = {
    "created_at": "2026-11-08T23:40:12+00:00",       # → VN 2026-11-09 06:40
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
}


# ─── case 1: plan created ────────────────────────────────────────────────────────────────

def test_case1_plan_created():
    text = format_plan_notification(PLAN)
    assert text.splitlines() == [
        "2026-11-09 06:40",
        "🔴 SHORT BTCUSDT · ToTo · x10 · 100.00 USDT",
        "Entry: 75,470.00",
        "TP: 74,440.00",
        "SL: 76,810.50",
        "Đang chờ khớp entry",
    ]
    _assert_clean(text)

    # (b) a long plan is 🟢
    assert format_plan_notification({**PLAN, "direction": "BUY"}).splitlines()[1] == (
        "🟢 LONG BTCUSDT · ToTo · x10 · 100.00 USDT")

    # (c) ONE TP: the level the whole position exits at
    zero = format_plan_notification({**PLAN, "tp1_share": 0}).splitlines()
    assert zero[3] == "TP: 73,400.00"
    # …ratio 1 → everything exits at TP1; an unknown ratio defaults to TP1
    assert format_plan_notification({**PLAN, "tp1_share": 1}).splitlines()[3] == "TP: 74,440.00"
    assert NA_LABEL not in format_plan_notification({**PLAN, "tp1_share": None})

    # (e) Spot has no leverage → the ` · x{LEV}` segment disappears
    spot = format_plan_notification({**PLAN, "mode": "spot", "leverage": 20})
    assert spot.splitlines()[1] == "🔴 SHORT BTCUSDT · ToTo · 100.00 USDT"
    assert "x20" not in spot


# ─── case 2: entry filled ────────────────────────────────────────────────────────────────

def test_case2_entry_filled():
    text = format_entry_filled_notification({
        "filled_at": "2026-11-08T10:05:00+00:00",     # → VN 2026-11-08 17:05
        "direction": "LONG",
        "symbol": "ETHUSDT",
        "agent": "ToTo",
        "mode": "futures",
        "entry": 2710,
        "qty": 1.5,
        "sl": 2600,
        "tp1": 2750,
        "tp2": 2800,
        "tp1_share": 0.8,
        "topup": 40,
    })
    assert text.splitlines() == [
        "2026-11-08 17:05",
        "🟢 LONG ETHUSDT · ToTo",
        "✅ Entry khớp 2,710.00 · 1.5000 ETH",
        "TP: 2,750.00",
        "SL: 2,600.00",
        "Đã gắn TP/SL · đã bơm 40.00 USDT",
    ]
    _assert_clean(text)

    # (b) a short plan is 🔴
    short = format_entry_filled_notification({
        "direction": "SHORT", "symbol": "BTCUSDT", "agent": "ToTo",
        "entry": 75470, "qty": 1, "sl": 76810.5, "tp1": 74440, "tp2": None,
        "tp1_share": 0.8,
    })
    assert short.splitlines()[1] == "🔴 SHORT BTCUSDT · ToTo"

    # the top-up clause is omitted when nothing was pumped
    assert short.splitlines()[-1] == "Đã gắn TP/SL"

    # (c) ratio 0 → the whole position exits at TP2
    zero = format_entry_filled_notification({
        "direction": "LONG", "symbol": "ETHUSDT", "agent": "ToTo",
        "entry": 2710, "qty": 1.5, "sl": 2600, "tp1": 2750, "tp2": 2800,
        "tp1_share": 0,
    })
    assert "TP: 2,800.00" in zero.splitlines()


# ─── case 3: cancelled because a TP was hit before the entry filled ─────────────────────

def test_case3_entry_cancelled_triggers_yellow_dot():
    text = format_entry_cancelled_notification({
        "cancelled_at": "2026-11-08T04:20:00+00:00",  # → VN 2026-11-08 11:20
        "direction": "SHORT",
        "symbol": "BTCUSDT",
        "agent": "ToTo",
        "entry": 75470,
        "sl": 76810.5,
        "tp1": 74440,
        "tp2": 73400,
        "tp1_share": 0.8,
        "tp_hit": "TP1",
    })
    assert text.splitlines() == [
        "2026-11-08 11:20",
        "🟡 BTCUSDT · ToTo",
        "❌ Hủy lệnh chờ — chạm TP khi entry chưa khớp",
        "Entry: 75,470.00",
        "TP: 74,440.00",
        "SL: 76,810.50",
    ]
    _assert_clean(text)

    # the level that was hit comes from the plan, TP2 included
    tp2 = format_entry_cancelled_notification({
        "symbol": "BTCUSDT", "agent": "ToTo", "entry": 75470, "tp_hit": "TP2",
    })
    assert tp2.splitlines()[2] == "❌ Hủy lệnh chờ — chạm TP khi entry chưa khớp"

    # (c) ratio 0 → the single TP is the TP2 level
    zero = format_entry_cancelled_notification({
        "symbol": "BTCUSDT", "agent": "ToTo", "entry": 75470,
        "tp1": 74440, "tp2": 73400, "tp1_share": 0,
    })
    assert zero.splitlines()[4] == "TP: 73,400.00"

    # 🟡 belongs to THIS message only
    assert "🟡" not in format_plan_notification(PLAN)
    assert "🟡" not in format_plan_close_notification({"pnl": 1.0})


# ─── case 4: plan closed ────────────────────────────────────────────────────────────────

def test_case4_plan_closed_pnl_sign():
    close = {
        "closed_at": "2026-11-06T13:25:00+00:00",     # → VN 2026-11-06 20:25
        "direction": "SHORT",
        "symbol": "BTCUSDT",
        "agent": "ToTo",
        "entry": 75975,
        "exit": 75158,
        "close_reason": "TP2",
        "usdt": 50,
        "pnl": 5.06,
    }
    profit = format_plan_close_notification(close)
    assert profit.splitlines() == [
        "2026-11-06 20:25",
        "🔴 SHORT BTCUSDT · ToTo",
        "✅ Đóng plan — TP khớp",
        "Entry: 75,975.00",
        "Exit: 75,158.00",
        "📈 PnL: +5.06 USDT",
    ]
    _assert_clean(profit)

    # (d) loss → 📉, exactly zero → a plain line with no marker at all
    loss = format_plan_close_notification({**close, "pnl": -2.5})
    assert loss.splitlines()[-1] == "📉 PnL: -2.50 USDT"
    flat = format_plan_close_notification({**close, "pnl": 0})
    assert flat.splitlines()[-1] == "PnL: 0.00 USDT"
    assert _markers(flat) == ["🔴", "✅"]
    _assert_clean(flat)

    # (b) a long plan is 🟢, and the close reason is the Vietnamese wording
    long_side = format_plan_close_notification({
        **close, "direction": "BUY", "close_reason": "SL", "pnl": -1, "usdt": None})
    assert long_side.splitlines()[1] == "🟢 LONG BTCUSDT · ToTo"
    assert long_side.splitlines()[2] == "✅ Đóng plan — SL khớp"
    # no position value at all → no % clause invented
    assert long_side.splitlines()[-1] == "📉 PnL: -1.00 USDT"
