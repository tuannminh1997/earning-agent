# AD — `core/analyze_config.py`

## Purpose
Central import-time configuration surface: loads `.env`, defines exchange hosts, timeframe maps,
display widths, Auto Scan / LLM / reviewer settings, and normalises user-entered symbols.

## Public API / entry points
* Environment readers: `_safe_log`, `_env_int`, `_env_float`, `_market_env`, `_market_int`,
  `_market_bool`, `_per_market` (builds `{"futures": ..., "spot": ...}` dicts).
* Symbol helpers: `_parse_auto_scan_symbols_text` (parses comma/space-separated text up to
  `AUTOSCAN_MAX_SYMBOLS_PER_SESSION = 5`), `normalize_auto_scan_symbol(symbol, market)` (delegates
  to `trading.market_data.resolve_binance_symbol`: appends `USDT` when missing and maps Futures
  1000-prefix aliases such as `SHIB` ↔ `1000SHIBUSDT`), `_parse_futures_display`,
  `_parse_spot_display`.
* Key constants: `BINANCE_FUTURES_API_BASE`, `BINANCE_SPOT_API_BASE`,
  `BINANCE_FUTURES_SYMBOL_ALIASES`, `FUTURES_TIMEFRAMES`, `SPOT_TIMEFRAMES`,
  `PREDICT_LONG_TIMEFRAMES`, `SPOT_LONG_ROLES`, `SPOT_SL_BUFFER_CEILING_PCT = 0.20` (legacy alias
  `SPOT_SL_BUFFER_PCT`), `ORDERBOOK_*`, `CHECK_INTERVAL_HOURS`, `RESULT_CHECK_INTERVAL`, `VN_TZ`,
  `MINIAPP_AGENT_COUNT_MAX = 5`, `AUTOSCAN_MAX_SYMBOLS_PER_SESSION = 5`,
  `AUTOSCAN_SCHEDULER_TICK_SECONDS`, `FUTURES_PROTECTION_POLL_SECONDS`, `AGENT_GUARD_ENABLED`,
  `AGENT_GUARD_INTERVAL_SECONDS`, `AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY`,
  `AUTOSCAN_AGENT_QUOTA_PER_DAY`, `OPENROUTER_API_KEY`, `PLANNER_MODEL`, `PLANNER_TEMPERATURE`
  (default `0.2`), `PLANNER_MAX_OUTPUT_TOKENS`, `PLANNER_OUTPUT_TOKEN_CAP`,
  `PLANNER_MAX_CONTINUATIONS`, `PLAN_REVIEWER_*`, `DB_PATH`.
* Reviewer prompts/scoring:
  * `_REVIEW_SCORE_CRITERIA` — 1–10 rubric (`total/50` over 5 questions).
  * `_PLAN_REVIEW_QUESTIONS` — 5 reviewer questions with dynamic `{context}/{structure}/{trigger}`
    placeholders rendered from the run's `roles`.

## Inputs / outputs
Inputs are `.env` / process environment variables. Numeric settings pass through `_env_int` /
`_env_float`: invalid or out-of-range values log a `[CONFIG]` warning via `_safe_log` and fall back
to defaults/bounds rather than crashing import.

## Data / state it owns
Module-level constants plus `_ENABLE_CHECKS` (test switch used by `conftest.py` to stub live API
permission/margin checks in unit tests).

## Dependencies
* **Depends on**: `os`, `datetime`, `dotenv` (`load_dotenv`), and lazily
  `trading.market_data.resolve_binance_symbol` inside `normalize_auto_scan_symbol`.
* **Depended on by**: every `core.analyze_*` module, `core.agent_mode`, `execution/executor.py`,
  `trading/*`, `scheduler/*`, `storage/*`.

## Failure modes
* Every integer and float env var uses `_env_int` / `_env_float`, so malformed `.env` values never
  raise `ValueError` at startup.
* `_safe_log` falls back to ASCII replacement if the Windows console encoding rejects Vietnamese
  characters.
* Symbol normalization appends `USDT` and resolves market-specific `1000*` aliases (`1000SHIBUSDT`
  on Futures vs `SHIBUSDT` on Spot), dropping empty tokens.
