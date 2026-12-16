# UD — Predictions chat job

**AD refs**: [api_server](../AD/api_server.md), [analyze_analysis](../AD/analyze_analysis.md),
[fe_predictions](../AD/fe_predictions.md), [scheduler_miniapp_telegram](../AD/scheduler_miniapp_telegram.md)

## Endpoints and shape
| Endpoint | Body | Response |
|---|---|---|
| `POST /api/predict/coin` | `{coin}` | `{valid, symbol, message}` (`predict_chat_coin`, `core/analyze_analysis.py`) |
| `POST /api/predict/start` | `{coin, horizon}` | `{state: "running", symbol, horizon}` or `400 {message}` (`api/server.py`) |
| `GET /api/predict/status` | — | `_PREDICT_JOBS[user_id]` = `{state: idle|running|done|error, text?, error?}` |
| Telegram copy | — | `send_predict_telegram` → `build_predict_telegram_text` |

`horizon` is the canonical Spot mode value, exactly the one the Spot agent's "Chế độ" selector
stores: `short` = "Ngắn hạn" (Futures frame set 4H/1H/15m), `long` = "Dài hạn" (1D/1W/1M). The UI
sends that value; `parse_predict_horizon` (`trading/engine_plan.py`) also still accepts the
typed Vietnamese answers ("ngắn", "ngan han", "dài hạn", …) and anything else is a `400`.

## Job lifecycle
```
POST /api/predict/start:
  horizon = parse_predict_horizon(body["horizon"])      # None -> 400
  ok, symbol, message = predict_chat_coin(body["coin"]) # invalid -> 400 with message
  _PREDICT_JOBS[user_id] = {"state": "running"}
  spawn background task -> predict_chat_analysis(symbol, horizon)
        success -> {"state": "done", "text": <analysis>}
        failure -> {"state": "error", "error": <message>}
        finally -> also attempt the Telegram copy (only if enabled)
```
One job per `user_id` under `_PREDICT_JOBS_LOCK`; a second `start` while `running` returns `409`
unless the existing `running` job is older than **15 minutes** (stale-worker expiry replaces a hung
job instead of locking the user out forever).

## Text formatting
`build_predict_telegram_text` always emits:
```
Ngày D/M/YYYY - HH:MM        (Vietnam time, zoneinfo)
Chế độ: Phân tích Spot
🪙 Mã: BTCUSDT               (only when the body does not already contain the symbol)
<analysis text exactly as shown in the chat bubble>
```

## Pre/postconditions
* Pre: valid `initData` (the shared auth gate) and a whitelisted user.
* Post: the status object always has a `state` key (`idle` when no job exists).
* Telegram delivery requires `plan_notifications_enabled` (`get_plan_notifications_enabled`) and a
  non-empty `BOT_TOKEN`; otherwise the copy is silently skipped (`return False`).

## Invariants
* The chat text and the Telegram text are generated from the same analysis string — no second
  formatting pass that could drop levels.
* A failed job never leaves `state: running`: the `finally` block sets `error`.
* Chat ids resolve from `auto_scan_market_settings` → `auto_scan_settings` → `user_id`
  (`_predict_chat_id`), so the message reaches the right chat even if the user id differs.

## Error behaviour
* Invalid coin → `{valid: false, message}` (or `400 {"message": …}` on `/api/predict/start`) with no job started.
* Invalid horizon → `400 {"message": …}`.
* Planner failure → `{state: "error", error}`; the UI shows it as a bot message.
* Telegram send failure is logged `[PREDICT][TG] user=…` and never fails the HTTP response.

## Frontend contract notes
* The chat is cached per Mini App session (`chatCache` in `PredictionsPage.tsx`) so switching
  tabs keeps the messages; closing the Mini App clears it.
* Bot bubbles type out at 25 ms/char; the "Ngắn hạn"/"Dài hạn" buttons render only after the
  coin-confirmation bubble finishes (or is settled by a new message), so the user cannot tap a
  horizon while the old bubble is still typing. A newer message settles older typing bubbles
  first (one animation at a time).
* Tapping/focusing the composer pins the chat to the newest message (sentinel
  `scrollIntoView({block:"end"})` + repeated re-pins while the mobile keyboard animates;
  `visualViewport.resize` shrinks the shell and re-pins, `scroll` is ignored).

## Tests
`tests/test_chat_silence.py`, `tests/test_start_command.py`,
`miniapp/src/test/predictions.test.tsx`, `miniapp/src/test/predictions-scroll.test.ts`.
