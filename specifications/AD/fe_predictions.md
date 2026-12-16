# AD — `PredictionsPage.tsx` (`miniapp/src/components/futures/PredictionsPage.tsx`)

## Purpose
The Predictions tab («Dự đoán»): chat-style Spot analysis screen where the user enters a coin,
picks «Ngắn hạn» (`short`) or «Dài hạn» (`long`), and receives the LLM's Spot plan (validated for
SL/Entry/TP geometry, with no Reviewer or SL-buffer mutation).

## Public API / entry points
* `PredictionsPage()` and `resetPredictionsChatCache()` —
  `miniapp/src/components/futures/PredictionsPage.tsx`.
* Endpoints consumed:
  * `POST /api/predict/coin` — validates the Spot USDT pair (`thinking = true` while in flight).
  * `POST /api/predict/start` — starts the background analysis job (`jobRunning = true`).
  * `GET /api/predict/status` — polled every **1 500 ms** until `state` reaches `idle` / `done` /
    `error`.
* Horizon helpers: `PREDICT_HORIZON_LABEL` / `predictHorizonFromText` (`lib/futures.ts`).

## Behaviour
* **Session cache**: `messages`, `pendingCoin` and `jobRunning` persist in module-level `chatCache`
  across tab switches during the Mini App session.
* **Typing indicator & input gating**: `<TypingIndicator />` (`.typing-dot` ×3) renders whenever
  `thinking || jobRunning` is true. While `jobRunning` is true, `submitText` and the Send button are
  disabled until the poll settles (`idle` / `done` / `error`).
* **Typewriter & horizon gating**: bot replies type out at 25 ms/char (`useTypewriter`); the
  «Ngắn hạn» / «Dài hạn» buttons appear only after the coin-confirmation bubble finishes typing
  (`horizonsReady`).
* **Mobile viewport & scroll pinning**: pins to the bottom sentinel on message/typewriter updates
  and composer focus/tap, shrinking the shell on `visualViewport.resize` (never `scroll`) while the
  on-screen keyboard is open.
* **Composer**: single-line `<input type="text" maxLength={40} />`; typing `"xoa"` / `"xoá"` resets
  the chat to the greeting.

## Dependencies
* **Depends on**: `lib/api` (`initDataHeader`, `isJsonResponse`), `lib/futures`, `AppShell`,
  `TabHeader`, `styles.css` (`.typing-dot`), UI `Button`.
* **Depended on by**: `miniapp/src/routes/du-doan.tsx`.

## Tests
`miniapp/src/test/predictions.test.tsx`, `miniapp/src/test/predictions-scroll.test.ts`,
`miniapp/src/test/futures.test.ts`.
