# UD — Typing indicator

**AD refs**: [fe_predictions](../AD/fe_predictions.md), [predictions_chat](predictions_chat.md)

## Behaviour
In the Predictions tab («Dự đoán»), a bot-side typing bubble with three staggered bouncing dots
renders whenever `thinking || jobRunning` is true — both while `POST /api/predict/coin` validates
the typed symbol (`thinking = true`) and while the background analysis job runs after
`POST /api/predict/start` (`jobRunning = true`) until `GET /api/predict/status` settles.

## Implementation
* Markup: `<span className="typing-dot size-2 rounded-full bg-muted-foreground" />` ×3 inside
  `miniapp/src/components/futures/PredictionsPage.tsx`.
* Animation: `.typing-dot { animation: typing-bounce 1s ease-in-out infinite; }` with
  `@keyframes typing-bounce` in `miniapp/src/styles.css`.
* Lifecycle:
  * Coin check: `thinking` turns `true` before `POST /api/predict/coin` and clears in `finally`.
  * Analysis job: `jobRunning` turns `true` on `POST /api/predict/start` and clears when the
    1 500 ms status poll receives `idle` / `done` / `error` (or immediately if `start` fails).

## Polling & input-gating contract
```
tick every 1500 ms  (window.setInterval, cleared on unmount)
GET /api/predict/status
  {"state": "idle"}    -> setJobRunning(false)
  {"state": "running"} -> keep indicator visible
  {"state": "done"}    -> append bot message, setJobRunning(false)
  {"state": "error"}   -> append error message, setJobRunning(false)
```
* While `jobRunning` is `true`, `submitText` and the Send button are disabled so a second submission
  cannot race the active analysis job.
* Non-JSON responses (static preview) are ignored without crashing.

## Tests
`miniapp/src/test/predictions.test.tsx`, `tests/test_chat_silence.py`.
