# Testing — Predictions chat (frontend)

**Validates**: [AD fe_predictions](../AD/fe_predictions.md), [UD predictions_chat](../UD/predictions_chat.md),
[UD typing_indicator](../UD/typing_indicator.md)

## Covered
The chat contract with the Predictions API: coin validation, horizon question, job start,
scroll-to-latest on composer focus/tap (including mobile viewport), horizon buttons gating on the
typewriter finishing, chat clearing and input hygiene.

## Test cases (`src/test/predictions.test.tsx`, `src/test/predictions-scroll.test.ts`, plus `src/test/futures.test.ts`)
| id | given → when → then |
|---|---|
| scroll-on-focus | new messages exist → focusing the composer (`focusIn` on "Nhắn tin cho bot") scrolls the container to the latest message (sentinel `scrollIntoView` + repeated re-pins) |
| scroll-mobile | source contract: `onFocus`/`onTouchStart` pin to latest, `bottomRef` sentinel exists, `visualViewport.resize` is listened to (NOT `scroll`), the shell shrinks to the visual viewport while the keyboard is open and resets inline height/transform when it closes |
| horizon-gating | after the coin is accepted the "Ngắn hạn"/"Dài hạn" buttons appear only once the coin-confirmation bubble has finished typing (tests wait past the typewriter); a newer message settles older typing bubbles |
| validate-coin | typing `btc` → `POST /api/predict/coin` → the bot answers with the Spot pair and asks for the horizon |
| reject-coin | a non-Spot-USDT coin → validation message, no job started |
| start-analysis | the horizon answer arrives → `POST /api/predict/start` fires and the typing state turns on |
| horizon-short | tapping "Ngắn hạn" → body `{coin, horizon: "short"}` (the Spot short frame set) and the chat echoes the "Ngắn hạn" label |
| horizon-long | tapping "Dài hạn" → body `{coin, horizon: "long"}` (the 1D/1W/1M set) and the chat echoes "Dài hạn" |
| horizon-typed | typing `dài hạn` instead of tapping → still `horizon: "long"` |
| horizon-invalid | an answer that is not a horizon → the bot re-asks, no job started, the coin is kept |
| horizon-map | `predictHorizonFromText` / `PREDICT_HORIZON_LABEL` cover both labels, the canonical values and every typed variant |
| clear-chat | typing `xoa` / `xoá` → the chat resets to the greeting |
| greeting-clock | the greeting is stamped with the real clock, not a fixed time |
| input-cap | typed/pasted input longer than 40 characters → truncated and only that value is sent |
| accents | Vietnamese accents survive the round trip unchanged |

## Command
```bash
cd miniapp && npx vitest run src/test/predictions.test.tsx
```

## Execution flow
1. jsdom + Testing Library render `PredictionsPage` inside the same providers as the app.
2. `fetch` is stubbed per endpoint (`/api/predict/coin`, `/api/predict/start`,
   `/api/predict/status`) to return scripted JSON.
3. The test types into the composer, submits, and asserts on rendered messages and on the
   `fetch` call bodies (coin/horizon must be exactly what the user typed).
4. `waitFor` / `findBy*` await the typewriter and 1 500 ms status poll transitions end to end.
