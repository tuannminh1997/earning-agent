"""Shared Telegram helpers for the Mini App launch button and the four plan messages.

The four plan messages follow the owner-approved **style B**: a VN timestamp
(``%Y-%m-%d %H:%M``), ONE header line, then one price per line.

    1. `format_plan_notification`         — a plan was created, the entry is still waiting
    2. `format_entry_filled_notification` — the entry filled and TP/SL is attached
    3. `format_entry_cancelled_notification` — TP1/TP2 hit before the entry filled
    4. `format_plan_close_notification`   — the plan closed, with the realized PnL

Allowed markers — and nothing else, always as the FIRST token of a line:

    🟢 LONG/BUY · 🔴 SHORT · 🟡 neutral (only on a cancelled/pending entry)
    ✅ an outcome that happened · ❌ an outcome that did not happen
    📈 profit · 📉 loss (a PnL of exactly 0 is printed plain, with no marker)

Every message is plain text (no parse mode), so no marker can ever land inside a
``<code>``/``<pre>`` segment; the tests assert that a marker only ever leads a line.

The TP legs reuse the existing "Không áp dụng" rule from ``core/tp_labels.py`` — the same
rule the API payloads use — so a message never re-derives the TP1 ratio. Prices keep the
shared ``fmt`` (thousands separators, the same decimals) from ``core.analyze_utils``.
"""

import math
import os
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from core.analyze_utils import fmt
from core.telegram_icons import (
    CANCELLED,
    FILLED,
    LONG,
    LOSS,
    NEUTRAL,
    PROFIT,
    SHORT,
    direction_icon,
)
from core.tp_labels import chosen_tp_price

#: Raw planner wording → the side the user reads (BUY/SELL is the exchange's language).
_SIDE_LABELS = {"BUY": "LONG", "SELL": "SHORT"}

#: Close reason stored on the ledger → the wording after "Đóng plan —".
_CLOSE_REASON_LABELS = {
    "TP1": "TP khớp",
    "TP2": "TP khớp",
    "SL": "SL khớp",
    "MANUAL": "đóng tay trên sàn",
    "MANUAL_CLOSE": "đóng tay trên sàn",
    "USER": "đóng tay trên sàn",
    "USER_CONTROLLED": "đóng tay trên sàn",
    "ORPHAN_TP": "TP của lệnh cũ khớp",
    "ORPHAN_SL": "SL của lệnh cũ khớp",
    "RECOVERY_POSITION_FLAT": "vị thế đã đóng (không xác định được lệnh đóng)",
    "PROTECTION_FAILED_EMERGENCY_CLOSED": "lỗi bảo vệ — đã đóng khẩn cấp",
    "PROTECTION_CLEANUP": "dọn bảo vệ xong",
    "EMERGENCY_CLOSE_PENDING": "đang đóng khẩn cấp",
    "LIQUIDATED": "bị thanh lý",
    "UNKNOWN": "không rõ lý do",
}


def miniapp_launch_markup() -> InlineKeyboardMarkup | None:
    url = os.getenv("MINI_APP_URL", "").strip()
    if not url:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Mở Teopard Agent", web_app=WebAppInfo(url=url))]]
    )


# ─── small shared helpers ────────────────────────────────────────────────────────────────

def _local_time(raw_time: object) -> datetime:
    """VN time (UTC+7); an unparsable/missing timestamp falls back to "now"."""
    try:
        moment = datetime.fromisoformat(str(raw_time or "").replace("Z", "+00:00"))
    except ValueError:
        moment = datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone(timedelta(hours=7)))


def _stamp(payload: dict, key: str) -> str:
    """`{YYYY-MM-DD HH:MM}` in VN time — the first line of every message."""
    raw = payload.get(key)
    if raw is None:
        raw = payload.get("created_at")
    return _local_time(raw).strftime("%Y-%m-%d %H:%M")


def _number(value: object) -> float | None:
    """A finite float, or None — a missing/garbled number is never rendered as 0."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _price(value: object) -> str:
    """One price with the bot's usual `fmt` (thousands separators, same decimals)."""
    number = _number(value)
    return "N/A" if number is None else fmt(number)


def _side(value: object) -> str:
    raw = str(value or "").strip().upper()
    return _SIDE_LABELS.get(raw, raw)


def _dot(direction: object) -> str:
    """🟢 for LONG/BUY, 🔴 for SHORT — the only two states a live plan can hold.

    An unknown/absent side contributes NO dot at all: 🟡 is reserved for the
    cancelled-entry message, so it can never leak onto another template.
    """
    icon = direction_icon(direction)
    return icon if icon in (LONG, SHORT) else ""


def _usdt(value: object) -> str:
    """A money amount: always 2 decimals with thousands separators (never `fmt`'s
    adaptive price precision — that is for prices, not for USDT)."""
    number = _number(value)
    return "N/A" if number is None else f"{number:,.2f}"


def _base_asset(symbol: object) -> str:
    coin = str(symbol or "").strip().upper()
    return coin[:-4] if coin.endswith("USDT") else coin


def _size_usdt(payload: dict) -> str:
    """`{USDT} USDT` (the position value the agent was configured with), or ""."""
    number = _number(payload.get("usdt") if payload.get("usdt") is not None
                     else payload.get("notional_usdt"))
    return "" if number is None else f"{_usdt(number)} USDT"


def _leverage_text(payload: dict) -> str:
    """`x{LEV}` for a Futures plan; Spot has no leverage, so the segment disappears."""
    if str(payload.get("mode") or "").strip().lower() != "futures":
        return ""
    leverage = _number(payload.get("leverage"))
    if leverage is None or leverage < 1:
        return ""
    return f"x{int(round(leverage))}"


def _header(direction: object, payload: dict, *, with_side: bool = True,
            with_leverage: bool = False) -> str:
    """`🟢 LONG BTCUSDT · ToTo · x10 · 100.00 USDT` — empty segments are dropped."""
    side = str(direction or "").strip() if with_side else ""
    head = " ".join(part for part in (
        _dot(direction) if with_side else NEUTRAL,
        side,
        str(payload.get("symbol") or "").strip().upper(),
    ) if part)
    segments = [
        head,
        str(payload.get("agent") or "").strip(),
        _leverage_text(payload) if with_leverage else "",
        _size_usdt(payload) if with_leverage else "",
    ]
    return " · ".join(segment for segment in segments if segment)


def _tp_lines(payload: dict) -> list[str]:
    """The ONE take-profit the position exits at (100% at a single level).

    The model still returns `tp1`/`tp2` and picks the exit leg with `muc_tieu_chot`, which the
    ledger stores as `tp1_share` (1 = all at TP1, 0 = all at TP2). The user only ever sees the
    level the position actually exits at, never a second "Không áp dụng" line.
    """
    price = chosen_tp_price(payload.get("tp1"), payload.get("tp2"), payload.get("tp1_share"))
    return [f"TP: {_price(price)}"]


def _first_number(*values: object) -> float | None:
    for value in values:
        number = _number(value)
        if number is not None:
            return number
    return None


# ─── 1. Plan created (the entry is resting, waiting to fill) ─────────────────────────────

def format_plan_notification(plan: dict) -> str:
    """`Đang chờ khớp entry` — the plan exists on the book but no position exists yet."""
    direction = _side(plan.get("direction") or plan.get("quyet_dinh"))
    lines = [
        _stamp(plan, "created_at"),
        _header(direction, plan, with_leverage=True),
        f"Entry: {_price(plan.get('entry'))}",
        *_tp_lines(plan),
        f"SL: {_price(plan.get('sl'))}",
        "Đang chờ khớp entry",
    ]
    return "\n".join(lines)


# ─── 2. Entry filled (TP/SL is attached, the margin may have been topped up) ─────────────

def format_entry_filled_notification(fill: dict) -> str:
    """`✅ Entry khớp …` — the position is real and protected from here on."""
    direction = _side(fill.get("direction"))
    quantity_text = f"{_price(fill.get('qty'))} {_base_asset(fill.get('symbol'))}"
    topup = _first_number(fill.get("topup"), fill.get("topup_usdt"))
    protected = "Đã gắn TP/SL"
    if topup is not None and topup > 0:
        protected += f" · đã bơm {_usdt(topup)} USDT"
    lines = [
        _stamp(fill, "filled_at"),
        _header(direction, fill, with_leverage=False),
        f"{FILLED} Entry khớp {_price(fill.get('entry'))} · {quantity_text}",
        *_tp_lines(fill),
        f"SL: {_price(fill.get('sl'))}",
        protected,
    ]
    return "\n".join(lines)


# ─── 3. Entry cancelled because a TP was hit before the entry filled ────────────────────

def format_entry_cancelled_notification(cancel: dict) -> str:
    """`❌ Hủy lệnh chờ` — 🟡 because the plan never became a position."""
    lines = [
        _stamp(cancel, "cancelled_at"),
        _header(None, cancel, with_side=False),
        f"{CANCELLED} Hủy lệnh chờ — chạm TP khi entry chưa khớp",
        f"Entry: {_price(cancel.get('entry'))}",
        *_tp_lines(cancel),
        f"SL: {_price(cancel.get('sl'))}",
    ]
    return "\n".join(lines)


# ─── 4. Plan closed (realized PnL, signed) ──────────────────────────────────────────────

def _close_reason_text(close: dict) -> str:
    code = str(close.get("close_reason") or close.get("reason") or "").strip().upper()
    if not code:
        return "không rõ lý do"
    return _CLOSE_REASON_LABELS.get(code, code.lower())


def _pnl_line(close: dict) -> str:
    """`📈 PnL: +5.06 USDT` · `📉 …` · plain `PnL: 0.00 USDT` at exactly 0.

    Only the USDT amount is shown — no percentage in parentheses.
    """
    pnl = _number(close.get("pnl")) or 0.0
    if pnl == 0:
        return "PnL: 0.00 USDT"
    icon = PROFIT if pnl > 0 else LOSS
    return f"{icon} PnL: {pnl:+.2f} USDT"


def format_plan_close_notification(close: dict) -> str:
    """`✅ Đóng plan — chạm TP2` — the result, with the price the plan left at."""
    direction = _side(close.get("direction"))
    exit_price = _first_number(close.get("exit"), close.get("close_price"))
    lines = [
        _stamp(close, "closed_at"),
        _header(direction, close, with_leverage=False),
        f"{FILLED} Đóng plan — {_close_reason_text(close)}",
        f"Entry: {_price(close.get('entry'))}",
        f"Exit: {_price(exit_price)}",
        _pnl_line(close),
    ]
    return "\n".join(lines)
