# AD — `core/telegram_icons.py`

## Purpose
Single source of truth for the semantic emoji icons used in user-facing **Telegram** messages, so
every Telegram message builder uses the same glyph for the same meaning.

## Public API / entry points
| Symbol | Role |
|---|---|
| `LONG` / `SHORT` / `NO_SIDE` | 🟢 / 🔴 / ➖ — direction of a plan (`➖` = `NO_TRADE` / unknown side) |
| `NEUTRAL` | 🟡 — cancelled/pending entry dot used by `scheduler/miniapp_telegram.py` |
| `ENTRY` / `TP1` / `TP2` / `SL` | ➡️ / 🎯 / 🏁 / 🛑 — price levels |
| `CAPITAL` / `LEVERAGE` / `COIN` | 📦 / ⚡ / 🪙 — size, leverage, coin/market |
| `PROFIT` / `LOSS` | 📈 / 📉 — realized PnL sign (`0` uses `NO_SIDE` ➖) |
| `PENDING` / `FILLED` / `CANCELLED` / `WARNING` / `UNKNOWN` | ⏳ / ✅ / ❌ / ⚠️ / 🚨 |
| `ALL_ICONS` | tuple of every glyph above (pinned by `tests/test_telegram_icons.py`) |
| `direction_icon(direction)` | `🟢` for `LONG`/`BUY`/`MUA`, `🔴` for `SHORT`/`SELL`/`BÁN`/`BAN`, `➖` otherwise |
| `pnl_icon(pnl)` | `📈` > 0, `📉` < 0, `➖` == 0 (non-numeric counts as 0) |

The four **style B** plan messages (`scheduler/miniapp_telegram.py`) use a narrower subset:
🟢/🔴 for live sides, 🟡 for cancelled entries, ✅/❌ for outcomes, and 📈/📉 on non-zero PnL lines
(exact zero prints plain text without an icon).

## Rules the builders follow
* **One icon at the START of a labelled line**, followed by one space — never inside a value and
  never mid-line. No Telegram sender sets `parse_mode` (plain text only).
* **Log lines (`print(...)`) and JSON API fields never carry emoji icons.** Note: the Predictions
  chat-bubble formatter (`render_chat_plan_text` in `core/analyze_prompts.py`) uses its own dedicated
  chat-card section emojis rather than importing `telegram_icons` constants.

## Dependencies
* **Depends on**: nothing (leaf module).
* **Depended on by**: `scheduler/miniapp_telegram.py`, `core/analyze_prompts.py`
  (`render_plan_text`), `core/analyze_scan.py`, `core/analyze_analysis.py`, `core/analyze.py`,
  `trading/autoscan.py`, `api/server.py` (`build_predict_telegram_text`).

## Failure modes
None — pure constants and two total functions.
