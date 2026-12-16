"""Semantic emoji icons for the user-facing Telegram messages.

Single source of truth so every message builder uses the same glyph for the same meaning:

| meaning                       | icon |
|-------------------------------|------|
| direction LONG                | 🟢   |
| direction SHORT               | 🔴   |
| no side (NO_TRADE / unknown)  | ➖   |
| neutral — cancelled / pending | 🟡   |
| entry price                   | ➡️   |
| TP1                           | 🎯   |
| TP2                           | 🏁   |
| SL                            | 🛑   |
| quantity / capital            | 📦   |
| leverage                      | ⚡   |
| coin / market                 | 🪙   |
| realized PnL — profit         | 📈   |
| realized PnL — loss           | 📉   |
| realized PnL — zero           | ➖   |
| pending / queued              | ⏳   |
| filled / placed               | ✅   |
| cancelled / expired           | ❌   |
| warning                       | ⚠️   |
| unknown / needs check         | 🚨   |

Rules every builder follows:

* ONE icon, at the START of a labelled line, followed by exactly one space — never inside a
  value, and never in the middle of a line (so it can never land inside a ``<code>``/``<pre>``
  segment; no formatter emits HTML at all, messages are plain text).
* The Vietnamese wording, spacing and line order stay exactly as they were — only the leading
  icon is added, so the message is still readable if a client drops emoji.
* Log lines (``print(...)``) and non-Telegram output never get icons.

This module is a leaf (imports nothing) so both ``core`` and ``scheduler`` can use it without
an import cycle.
"""

LONG = "🟢"
SHORT = "🔴"
NO_SIDE = "➖"
#: The third state of the owner's three-state dot: a plan that neither longs nor shorts
#: right now (a cancelled/pending entry). The plan messages use ONLY 🟢/🔴/🟡.
NEUTRAL = "🟡"

ENTRY = "➡️"
TP1 = "🎯"
TP2 = "🏁"
SL = "🛑"

CAPITAL = "📦"
LEVERAGE = "⚡"
COIN = "🪙"

PROFIT = "📈"
LOSS = "📉"

PENDING = "⏳"
FILLED = "✅"
CANCELLED = "❌"
WARNING = "⚠️"
UNKNOWN = "🚨"

#: Every glyph above, for tests/inspection that must know the exact agreed set.
ALL_ICONS: tuple[str, ...] = (
    LONG, SHORT, NO_SIDE, NEUTRAL, ENTRY, TP1, TP2, SL,
    CAPITAL, LEVERAGE, COIN, PROFIT, LOSS,
    PENDING, FILLED, CANCELLED, WARNING, UNKNOWN,
)

_LONG_WORDS = {"LONG", "BUY", "MUA"}
_SHORT_WORDS = {"SHORT", "SELL", "BÁN", "BAN"}


def direction_icon(direction: object) -> str:
    """🟢 for a long side, 🔴 for a short side, ➖ when there is no side (NO_TRADE/unknown)."""
    value = str(direction or "").strip().upper()
    if value in _LONG_WORDS:
        return LONG
    if value in _SHORT_WORDS:
        return SHORT
    return NO_SIDE


def pnl_icon(pnl: object) -> str:
    """📈 profit, 📉 loss, ➖ exactly zero (an unknown PnL is treated as zero by the callers)."""
    try:
        value = float(pnl or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value > 0:
        return PROFIT
    if value < 0:
        return LOSS
    return NO_SIDE
