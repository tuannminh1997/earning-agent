"""Style B — case 1: the "plan created, entry still waiting" Telegram message.

Format (owner-approved, one price per line):

    2026-11-09 06:40
    🔴 SHORT BTCUSDT · ToTo · x10 · 100.00 USDT
    Entry: 75,470.00
    TP1: 74,440.00
    TP2: 73,400.00
    SL: 76,810.50
    Đang chờ khớp entry

Spot drops ` · x{LEV}` (no leverage exists there); TP1/TP2 carry the existing
"Không áp dụng" rule (`core/tp_labels.py`) — the ratio is never re-derived here.
"""

import ast
import pathlib

from core import analyze
from scheduler.miniapp_telegram import format_plan_notification

FUTURES_PLAN = {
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


def test_format_plan_notification_is_style_b():
    text = format_plan_notification(FUTURES_PLAN)
    # (a) line order + labels exactly as approved, (b) 🔴 for SHORT, (c) ONE TP (100% at a level)
    assert text == (
        "2026-11-09 06:40\n"
        "🔴 SHORT BTCUSDT · ToTo · x10 · 100.00 USDT\n"
        "Entry: 75,470.00\n"
        "TP: 74,440.00\n"
        "SL: 76,810.50\n"
        "Đang chờ khớp entry"
    )


def test_long_plan_uses_the_green_dot():
    text = format_plan_notification({**FUTURES_PLAN, "direction": "BUY"})
    # BUY is the exchange's word for a long side → 🟢 LONG
    assert text.splitlines()[1] == "🟢 LONG BTCUSDT · ToTo · x10 · 100.00 USDT"


def test_spot_plan_drops_the_leverage_segment():
    text = format_plan_notification({
        "created_at": "2026-11-08T10:00:00+00:00",
        "direction": "BUY",
        "symbol": "ETHUSDT",
        "agent": "FiFi",
        "mode": "spot",
        "entry": 1, "sl": 2, "tp1": 3, "tp2": 4,
        "leverage": 20,          # ignored: Spot has no leverage
        "usdt": 270,
        "tp1_share": 1,          # everything closes at TP1 → TP2 receives nothing
    })
    assert text == (
        "2026-11-08 17:00\n"
        "🟢 LONG ETHUSDT · FiFi · 270.00 USDT\n"
        "Entry: 1.0000\n"
        "TP: 3.0000\n"
        "SL: 2.0000\n"
        "Đang chờ khớp entry"
    )
    assert "x20" not in text and "x1" not in text


def test_ratio_zero_exits_at_tp2_single_line():
    text = format_plan_notification({**FUTURES_PLAN, "tp1_share": 0})
    assert text.splitlines()[3] == "TP: 73,400.00"
    assert "Không áp dụng" not in text


def test_plan_without_tp2_still_shows_one_tp():
    text = format_plan_notification({**FUTURES_PLAN, "tp2": None})
    assert "TP: 74,440.00" in text.splitlines()
    assert "N/A" not in text and "Không áp dụng" not in text


def test_both_plan_notification_payloads_include_required_fields():
    source = pathlib.Path(analyze.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    payloads = [
        value for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values)
        if isinstance(key, ast.Constant) and key.value == "plan_notification"
        and isinstance(value, ast.Dict)
    ]
    assert len(payloads) == 2, "cả spot lẫn futures đều phải build plan_notification"
    for payload in payloads:
        keys = {key.value for key in payload.keys if isinstance(key, ast.Constant)}
        # leverage/usdt fill the style-B header, tp1_share drives "Không áp dụng".
        for required in ("direction", "symbol", "agent", "mode",
                         "leverage", "usdt", "tp1_share"):
            assert required in keys, f"thiếu {required} trong {sorted(keys)}"
