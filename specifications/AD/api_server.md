# AD — `api/server.py`

## Purpose
The Telegram Mini App HTTP API server running inside the `bot.py` process (`127.0.0.1:8787` by
default behind `nginx`, plus legacy static fallback handlers for standalone preview). Reads/writes
user-scoped data, validates request bodies strictly, and dispatches user actions.

## Public API / entry points
* Lifecycle: `start_miniapp_server()`, `stop_miniapp_server()` (called from `bot.py` before/after
  polling), `LimitedThreadingHTTPServer`, `Handler`.
* Auth & security guards: `_validate_init_data(raw)` (HMAC-SHA256 over `WebAppData`,
  `MAX_INIT_DATA_AGE_SECONDS` replay window, header `X-Telegram-Init-Data` only — never URL query
  params), `_origin_allowed(handler)`, `_rate_limit(key, limit, window_seconds)`,
  `_unknown_fields(body, allowed)`, `_non_scalar_fields(body, fields)`,
  `_valid_credential_text(value)`.
* Payload builders: `_safe_market_data(user_id, market)` (full 60 s snapshot),
  `_safe_market_portfolio(user_id, market)` (narrow 3 s `?light=1` wallet + today's PnL payload),
  `_safe_agent_status(user_id, market, focus="")` (3 s card status + focused live PnL/mark price),
  `_attach_agent_capital(agents, market, user_id)`, `_settings_payload(user_id)`,
  `_read_overall_status(user_id)`, `_read_agent_pnl(...)`.
* Mutations: `_update_market_agent_selection(user_id, market, selected)` /
  `_update_market_agent_selection_locked(...)` (plus `{dry_run: true}` validation on
  `POST /api/market-agents`; permission, config-completeness, margin-mode, and capital gates run
  **only** when at least one new agent is being turned ON (`set(selected) - current_enabled`), so
  turning agents OFF and handing open plans to `user_controlled` never fails due to wallet shortfall
  or revoked API permissions), `_save_agent_settings(user_id, body)`, `_save_api_key`,
  `_delete_api_key`, `_admin_add_user`, `_admin_delete_user`, `_reset_locked_agent_configs`,
  `_stop_user_streams`, `build_predict_telegram_text`, `send_predict_telegram`.
* Roster constants: `AGENT_DEFAULTS` (`ToTo/BoBo/NiNi/BeBe/ZoZo` futures,
  `MiMi/KiKi/LuLu/NaNa/CoCo` spot), `AGENT_STATES`, `AGENT_ORDER_TERMINAL_STATES`.

## Endpoints
* **GET**: `/healthz`, `/assets/*` (standalone fallback), `/api/symbols`, `/api/market` (supports
  `?light=1` for 3 s wallet/today-PnL polling), `/api/capital-preview`, `/api/agent-status`,
  `/api/agent-pnl`, `/api/price`, `/api/users` (admin), `/api/settings`, `/api/predict/status`.
* **POST**: `/api/market-agents` (supports `dry_run: true`), `/api/agent-settings`, `/api/key`,
  `/api/key/delete`, `/api/users` (admin), `/api/users/delete` (admin), `/api/agent-count` (admin),
  `/api/notification-settings`, `/api/predict/coin`, `/api/predict/start`.
  (`/api/sleep-settings` was retired with the rest-hours editor and returns `404`; pinned by
  `tests/test_admin_users.py`.)

### `GET /api/capital-preview` (A13/A17)
Runs `core.analyze.capital_save_plan` — the exact function `POST /api/agent-settings` uses — plus
a **live** `_read_balance` (never the 3 s cached card read) and `_capital_preview_verdict`
(duplicate coin → unscoreable candidate → unreadable wallet → `need > balance`).
* **1-second plan cache** (`CAPITAL_PREVIEW_CACHE_TTL = 1.0`, `_CAPITAL_PREVIEW_CACHE`, cleared by
  `_reset_capital_preview_cache()`): caches only the plan by `(user, market, symbol, qty, leverage,
  mode)` while re-reading the wallet on every request.
* **Rate limit**: `CAPITAL_PREVIEW_RATE_LIMIT = 10` req/s/user (`429` on overflow).

## Data / state it owns
`_PREDICT_JOBS` + `_PREDICT_JOBS_LOCK` (15-minute stale-job expiry), `_RATE_EVENTS` rate-limit
buckets, and `_CAPITAL_PREVIEW_CACHE`.

## Dependencies
* **Depends on**: `api.readers`, `credentials.auth`, `credentials.key_store`, `core.analyze*`,
  `core.agent_mode`, `core.telegram_icons`, `execution.executor`, `requests`.
* **Depended on by**: `bot.py`, `core/analyze_capital.py` (`AGENT_DEFAULTS`), `api/readers.py`.

## Failure modes
* Every `/api/*` GET and POST catches unexpected exceptions and returns JSON `500` rather than
  dropping the socket; `POST /api/key` logs only `type(exc).__name__` so key material can never leak
  into stdout logs.
* Unauthenticated / expired `initData` → `401`; unauthorized non-settings route → `401`; non-admin
  on admin routes → `403`.
* Unknown or non-scalar JSON fields on write endpoints (`AGENT_SETTINGS_BODY_FIELDS`,
  `MARKET_AGENTS_BODY_FIELDS`, `API_KEY_BODY_FIELDS`) are rejected with `400` before any DB or
  exchange call.
* `_save_agent_settings` fails **closed** whenever the balance check cannot run.
