# AD — `scheduler/miniapp_telegram.py`

## Purpose
Shared Telegram helpers: the Mini App launch button and the four **style B** plan messages
(owner-approved layout, one price per line).

## Public API / entry points
| Symbol | Role |
|---|---|
| `miniapp_launch_markup()` | `InlineKeyboardMarkup` with a `WebAppInfo` button, or `None` when `MINI_APP_URL` is unset |
| `format_plan_notification(plan)` | **case 1** — plan created, entry resting (`"Đang chờ khớp entry"`) |
| `format_entry_filled_notification(fill)` | **case 2** — entry filled, TP/SL attached, optional margin top-up reported |
| `format_entry_cancelled_notification(cancel)` | **case 3** — chosen TP reached before entry filled → resting entry cancelled |
| `format_plan_close_notification(close)` | **case 4** — plan closed, with signed realized PnL in USDT |
| `_header`, `_dot`, `_price`, `_usdt`, `_tp_lines`, `_pnl_line`, `_CLOSE_REASON_LABELS` | internal layout and label helpers |

## The layout (style B)
```
{YYYY-MM-DD HH:MM}                              ← VN time (UTC+7)
{DOT} {SIDE} {SYMBOL} · {AGENT} · x{LEV} · {USDT} USDT     ← case 1 (Spot omits ` · x{LEV}`)
Entry: {entry}
TP: {chosen_tp}                                 ← ONE take-profit (100 % exit level)
SL: {sl}
Đang chờ khớp entry
```
* **case 2** adds `✅ Entry khớp {entry} · {qty} {BASE}` and ends with
  `Đã gắn TP/SL[ · đã bơm {topup} USDT]`.
* **case 3** uses neutral dot `🟡 {SYMBOL} · {AGENT}` and
  `❌ Hủy lệnh chờ — chạm TP khi entry chưa khớp`.
* **case 4** prints `✅ Đóng plan — {lý do}` (`_CLOSE_REASON_LABELS`), `Entry:`, `Exit:` and
  `📈 PnL: +5.06 USDT` / `📉 …` / plain `PnL: 0.00 USDT` at zero (no `%`).

## Silent skips (D1)
Only plans that pass every gate and place an order reach case 1. Gate skips, Reviewer
`REJECT`/`ERROR`, `B3` wallet shortfalls, `NO_TRADE`, validator rejections and `_auto_execute_plan`
aborts send **no** Telegram message and record their reason in `auto_scan_logs` (plus
`reviewer_verdict` / `reviewer_reason` on placed rows).

## Dependencies
* **Depends on**: `telegram`, `core.telegram_icons`, `core.tp_labels` (`chosen_tp_price`),
  `core.analyze_utils` (`fmt`).
* **Depended on by**: `bot.py`, `core/analyze.py`, `core/analyze_protection.py`
  (`_drain_plan_close_notifications`, `_drain_plan_event_notifications`).

## Failure modes
* `MINI_APP_URL` blank → `miniapp_launch_markup()` returns `None`.
* Missing/unreadable prices render `N/A`; missing optional segments are omitted cleanly; naive
  timestamps are treated as UTC before converting to Vietnam time.
