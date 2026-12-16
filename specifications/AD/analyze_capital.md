# AD — `core/analyze_capital.py`

## Purpose
Single source of truth for **how much wallet money a set of agents needs**. Every layer
(enable gate, save popup, Auto Scan preflight, Mini App card lock, `GET /api/capital-preview`)
calls this module so the numbers can never disagree.

## Public API / entry points
| Symbol | Role |
|---|---|
| `capital_needs(user_id, market, symbols, overrides=None, keys=None, always_count=None, detail=None)` | returns `(total_need, parts, invalid_symbols)`; `detail` (out-param) receives `{SYMBOL: {required, reserved, need}}` for every valid symbol |
| `capital_save_plan(user_id, market, agent, symbol, qty, leverage=0, old_symbol="", keys=None)` | the ONE `{required, reserved, need}` triple behind BOTH the save gate (`api/server._save_agent_settings`) and `GET /api/capital-preview` |
| `capital_preview_need(required, reserved)` | `need = max(0, required − reserved)` — the only subtraction any layer may use |
| `capital_short_message(total, parts, advice=False)` | the server's "ví hiện tại không đủ" sentence (save rejection + preview `message`) |
| `capital_position_reserved(entry, required=None)` | the ONE `reserved` of a positionRisk row (`min(held, max(required, isolatedWallet))`) |
| `_capital_parse_qty(raw)` | user text → `float > 0` (`0.0` when unreadable); shared across enable, save, readers and `_auto_execute_plan` |
| `_capital_leverage(raw, market, symbol)` | Futures missing/`0` → `20`; Spot → `1` |
| `_enabled_agent_names(user_id, market)` | agents ENABLED right now (`None` = unreadable): session `user_enabled` + ticked coin list + admin `agent_count` quota |
| `_capital_live_plan_owners(user_id, mode)` | `{SYMBOL: {agents}}` from `auto_scan_signals.agent` for every still-live plan |
| `_disabled_agent_symbols(user_id, market)` | coins whose EVERY owner is switched OFF (`None` = cannot tell → filter is a no-op) |
| `_without_disabled_agents(..., keep, disabled)` | drops those coins from a symbol set; `keep` exempts the symbols under evaluation |
| `_capital_stored_cfg(user_id, market, symbol)` / `_capital_duplicate_cfg(user_id, market, symbol)` | stored `(qty, leverage)` resolution; a duplicate coin uses shared size or the largest requirement (`None` if unreadable) |
| `_capital_reserved_map(...)` | per-symbol amount the exchange already holds (`fully_reserved`, `filled_funded`, `partial_fill`, `funded_partial`, `released`) |
| `_capital_ledger_fill_states(user_id, market)` | one ledger read → `(funded, partial, funded_partial)` |
| `_capital_ledger_entry_margins(user_id, market)` | `{SYMBOL: entry_margin}` from `auto_scan_signals.entry_margin` (`notional / leverage = C`) |
| `_capital_position_entry(wallets, symbol)` / `_capital_position_wallet(entry)` / `_capital_num(raw)` | positionRisk row lookup (`BASE ⇄ BASEUSDT`) and numeric coercion |
| `_agents_allowed_by_admin(market)` / `_session_capital_symbols(user_id, market, symbols)` | drops symbols owned by agents beyond the admin `agent_count` cap |
| `_symbols_with_live_order` / `_symbols_user_controlled` | intent-status lookups in `auto_scan_signals` (minus disabled agents and minus `order_status='closing'`) |
| `_spot_open_order_locked` | quote value still locked by an open Spot order (`qty − executed_qty × entry_price`) |
| `_capital_agent_symbol` / `_capital_symbol_owned_by_another` / `_capital_symbol_still_held` / `_capital_invalid_config_message` | coin-change scope helpers for `capital_save_plan` (keeps `old_symbol` only when owned by another active agent or still backed by a non-closing committed plan) |
| `_capital_to_cent` / `_capital_amount_text` / `_capital_part_text` / `_capital_detail_rows` / `_capital_scope_totals` | printed-grid rounding (`CAPITAL_DISPLAY_QUANTUM = 0.01`) so `sum(parts) == total` to the cent |
| `_CAPITAL_NOT_CLOSING_SQL` / `_TERMINAL_INTENT_STATUSES` / `_CAPITAL_LIVE_INTENT_STATUSES` / `_CAPITAL_COMMITTED_INTENT_STATUSES` | SQL and intent-status sets |
| `CAPITAL_DEFAULT_FUTURES_LEVERAGE = 20`, `CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR = 1.0`, `CAPITAL_DISPLAY_QUANTUM = 0.01` | module constants (`max(1, 20 × 5%) = 1.0`, last-resort divisor only) |

## Inputs / outputs
* Inputs: `user_id`, `market` (`futures` | `spot`), symbol list, optional
  `overrides={symbol: (qty, leverage)}`, optional decrypted `keys`, optional `always_count`,
  optional out-param `detail`.
* `capital_needs` returns `(total, parts, invalid)`.
* `capital_save_plan` returns `{agent, market, symbol, old_symbol, qty, leverage, enabled,
  required, reserved, need, parts, texts, scope, invalid, blocked, reason, message}` —
  `required` / `reserved` / `need` are `None` (never `0`) when the candidate cannot be scored.

## Data / state it owns
No writes. Reads `miniapp_agent_settings`, `auto_scan_market_settings`, `auto_scan_signals`
(`intent_status`, `order_status`, `agent`, `entry_filled`, `executed_qty`, `margin_funded`,
`entry_margin`), and `bot_settings` (`agent_count`), plus live `/fapi/v2/positionRisk`.

## The closing decision (A7)
Every closing writer records `order_status='closing'` while keeping
`intent_status='recovery_required'` so the recovery loop continues retrying until cleanup is
confirmed. On the read side, `_CAPITAL_NOT_CLOSING_SQL`
(`LOWER(COALESCE(order_status,'')) <> 'closing'`) is appended to **every** committed-plan query —
including `_symbols_with_live_order`, `_spot_open_order_locked`, `_capital_ledger_fill_states`,
`_capital_ledger_entry_margins` and `_capital_symbol_still_held`. A closing plan is therefore not
treated as held/committed, and on a coin change an unwinding old plan does not keep the old coin
in `capital_save_plan`'s scope.

## Dependencies
* **Depends on**: `trading.autoscan` (`_auto_scan_order_cfg`, `get_auto_scan_market_settings`,
  `get_miniapp_agent_configs`, `get_agent_selection_state`), `core.analyze_config`,
  `core.analyze_store`, `execution.executor` (`FUTURES_BALANCE_RISK_PCT`, `required_balance_usdt`,
  `required_with_fee`, `futures_isolated_wallets`), `credentials.key_store`, and lazily
  `api.server.AGENT_DEFAULTS`.
* **Depended on by**: `core/analyze_agent.py`, `core/analyze_scan.py` (`_capital_parse_qty`),
  `core/analyze.py` (`_autoscan_balance_preflight` and static re-exports), `trading/protection.py`,
  `api/readers.py`, `api/server.py`.

## Failure modes
* `positionRisk` unreadable → every committed symbol that is NOT filled+funded reserves its
  `entry_margin` (`required / CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR` only when neither ledger
  `entry_margin` nor stored `qty` is readable; never `0`), while a filled+funded coin
  (`margin_funded=1`) reserves `required`.
* Funded position at a loss → reserves `min(required, equity)` so the shortfall stays in `need`
  (HOLE 2).
* Filled+funded position GONE (readable `positionRisk` listing other coins without this one) →
  reserves `0` so the full requirement is needed again (HOLE 3); an empty payload keeps `required`.
* Duplicate coin across two agents → never dropped as `0`; uses shared size or largest requirement
  (HOLE 5).
* Unreadable qty on a scored symbol → returned in `invalid`; callers block fail-closed.
