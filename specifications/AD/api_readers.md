# AD — `api/readers.py`

## Purpose
Read/query helpers for the Mini App API: key & permission state, balance, PnL (lifetime, series,
per-period detail), per-agent card rows, per-agent capital triples and the Telegram username
resolver. Resolves server-owned symbols lazily through `from api.server import ...` so test
monkeypatching on `api.server` keeps working.

## Public API / entry points
| Symbol | Role |
|---|---|
| `_is_authorized(user_id)` | whitelist or admin check |
| `_read_api_check(user_id)` / `_read_api_permissions(user_id)` | `{local, key_valid, permissions, errors}` and `{futures: bool, spot: bool}` |
| `_local_key_state(user_id)` / `_api_status_live(...)` | `none`/`ok`/`broken` and `missing`/`broken`/`invalid`/`ok` |
| `_read_balance_cached` / `_read_balance` | 3 s TTL cache (`_BALANCE_CACHE`), never raises |
| `_read_last_price` / `_remember_last_price` / `_last_known_price` | live public ticker for the focused card; last-known mark price cache (`_LAST_PRICE_CACHE`) for non-focused cards |
| `_read_futures_unrealized` | live uPnL on the focused Futures plan |
| `_read_pnl_detail` / `_read_lifetime_pnl` / `_read_pnl_series` | `today` / `7d` / `30d` / `all` aggregates (folding Futures `FUNDING_FEE` income across all periods) plus `avg_leverage`, `long_pct` / `short_pct`, `avg_rr` and `avg_volume` |
| `_read_agent_plans(user_id, market, cfg, ...)` | one row per agent: state, legs (`tp_legs_not_applicable`), plan, `tp1_share`, `mode`, PnL |
| `_apply_agent_balance_lock(agents, balance, market, user_id=...)` | downgrades unaffordable `"Đang quét"` cards to `"Tạm khóa"` |
| `_agent_session_need(...)` / `_agent_capital_map(user_id, market, symbols)` | 3 s TTL (`_AGENT_NEED_CACHE`) cross-agent `capital_needs` total and per-symbol `{required, reserved, need}` |
| `_required_order_usdt` / `_agent_required_usdt` | uses `_capital_parse_qty` + `required_balance_usdt` |
| `_resolve_username(user_id, current)` | lazy Telegram `getChat` lookup persisted back to `whitelist` |

## Mark price: focused vs. last known
The focused card (`focus`) pays one live ticker read per 3 s poll and stores it in
`_LAST_PRICE_CACHE`. Non-focused cards read `_last_known_price` without calling Binance (`None` only
for a coin that was never priced). Pinned by `tests/test_agent_mark_price_cache.py`.

## Card `tp1_share` (single-TP display)
`_read_agent_plans` reads `auto_scan_signals.tp1_share` for the newest live plan and prefers it over
the stored agent config when `has_plan` is true, so the card's `tpRatio` reflects `muc_tieu_chot`
(`1.0` → TP1, `0.0` → TP2).

## `pnl_detail` periods and the four performance metrics
`_read_pnl_detail(user_id, market, balance)` returns `{today, 7d, 30d, all}`, each carrying `pnl`
(realized trade net PnL + Futures `FUNDING_FEE` income for that window), `trades`, `win_rate`,
`drawdown_pct`, `return_pct`, `series`, `points`, plus:

| field | source | rule |
|---|---|---|
| `avg_leverage` | `auto_scan_signals.leverage` | mean leverage of closed trades with known positive leverage (`None` when none or when `market == "spot"`), rounded to 2 decimals |
| `long_pct` / `short_pct` | `auto_scan_signals.direction` | percentage split of `LONG` vs `SHORT` closed trades in the period (`None` on Spot or when the period has zero directional trades), rounded to 2 decimals |
| `avg_rr` | `entry_price` (or zone midpoint), `sl`, `chosen_tp_price(tp1, tp2, tp1_share)` | mean planned `|chosen_tp - entry| / |entry - sl|` across closed trades with valid geometry (`None` when none), rounded to 2 decimals |
| `avg_volume` | `auto_scan_signals.qty` / `leverage` | mean per-order capital in USDT (`qty / leverage` on Futures because `qty` stores notional; plain `qty` on Spot; `None` when none), rounded to 2 decimals |

## Data / state it owns
`_BALANCE_CACHE` (3 s TTL), `_AGENT_NEED_CACHE` (3 s TTL), and `_LAST_PRICE_CACHE` (pruned at 2048
entries). No DB writes except lazy `whitelist.username` caching.

## Dependencies
* **Depends on**: `credentials.key_store`, `credentials.auth`, `execution.executor`,
  `core.analyze` (`capital_needs`, `_capital_parse_qty`, `_capital_leverage`,
  `get_miniapp_agent_configs`, `get_agent_scan_times`, `get_agent_quota_paused_map`), `api.server`.
* **Depended on by**: `api/server.py` (`_safe_market_data`, `_safe_market_portfolio`,
  `_safe_agent_status`, `_settings_payload`).

## Failure modes
* Balance reads never raise: failures degrade to `(None, "Không tải được số dư lúc này")` cached for
  3 s so a dead exchange is not hammered and cards do not falsely lock.
* Broken agent rows or failed PnL reads are isolated per row and logged without blanking sibling
  cards.
* Plans with `intent_status='user_controlled'` are excluded from every PnL total.
