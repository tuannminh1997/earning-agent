# AD — `core/analyze_scan.py`

## Purpose
Per-symbol scanning helpers: minimum-order discovery for the session config and the
**order-placing step** (`_auto_execute_plan`) that turns a validated plan into a real Binance order.

## Public API / entry points
| Symbol | Role |
|---|---|
| `_auto_execute_plan(*, user_id, mode, symbol, direction, plan, plan_id, current_price)` | places the plan; returns `(block_text, info)` |
| `auto_scan_min_order_infos(symbols_text, market, leverage)` | `usdt_min` per coin |
| `_describe_min_usdt(symbol, mode, leverage, price)` | human sentence used in cancel/abort notices |
| `_example_min_usdt(described)` | suggests "enter ≥ N USDT" |
| `_AUTO_SCAN_RUN_LOCK` | asyncio lock preventing overlapping Auto Scan cycles |

## Inputs / outputs
* `_auto_execute_plan` inputs: agent config (`qty` in **USDT** parsed via `_capital_parse_qty`,
  `leverage`; `tp1_share` is derived from the model's `muc_tieu_chot` via
  `core.tp_labels.plan_tp1_share`, i.e. `1.0` for TP1 or `0.0` for TP2), `plan` (`entry_thap`,
  `entry_cao`, `sl`, `sl_original`, `tp1`, `tp2`, `muc_tieu_chot`), `direction`, `plan_id`,
  `current_price`.
* Output `info`: `{"status": "aborted", "reason", "uncertain"?}` or
  `{"status": "placed", "order": {...}, "leverage", "notional_usdt", "qty_usdt_config", "agent"}`
  (with `notional_usdt`, `qty_usdt_config` and `agent` present both on `info` and inside
  `info["order"]`).

## Stale-order cleanup before a new entry
Before calling `execution.executor.place_plan`, `_auto_execute_plan` cleans leftover bot conditional
orders on the **same symbol** that belong to no live ledger plan:
* Futures → `trading.protection.cancel_stale_futures_algos(user_id, exec_symbol, keys, {plan_id})`
  (log `[FUTURES_STALE_ALGO]`);
* Spot → `trading.protection.cancel_stale_spot_ocos(user_id, exec_symbol, keys, {plan_id})`
  (log `[SPOT_STALE_OCO]`).
Both preserve every live plan's orders and non-bot orders, and never block placement if cleanup fails.
Immediately before `executor.place_plan` (inside `agent_selection_lock`), Futures also re-checks
`_autoscan_manual_position_conflict` so a manual position or resting manual/`user_controlled` order
opened while the LLM was thinking aborts cleanly (`manual_conflict: True`, deleting the unsent
`entry_submitting` row) without stacking onto the user's trade.

## Data / state it owns
Writes the intent ledger through `_upsert_intent` (`entry_submitting` → `entry_accepted` /
`protected` / `partially_protected` / `placed`, or `entry_unknown` on uncertain network failures)
and ensures the per-user user-data stream (`ensure_futures_user_stream` /
`ensure_spot_user_stream`).

## Dependencies
* **Depends on**: `trading.autoscan` (`_auto_scan_order_cfg`, `agent_selection_allows`,
  `get_agent_selection_state`), `trading.engine_plan` (`_entry_price`, `_num_or_none`),
  `trading.market_data` (`get_current_price_raw`), `core.tp_labels`
  (`plan_tp1_share`), `trading.protection` (`cancel_stale_futures_algos`,
  `cancel_stale_spot_ocos`), `core.analyze_capital` (`_capital_parse_qty`),
  `core.analyze_tasks` (`agent_selection_lock`), `core.analyze_store` (`_upsert_intent`,
  `_auto_scan_agent_has_active_plan`), `execution.executor` (`place_plan`, `min_order_usdt`,
  `required_balance_usdt`), `credentials.key_store`, `streams.*`.
* **Depended on by**: `core/analyze.py` (`auto_scan_symbol_for_user`, `_auto_scan_futures`,
  `run_auto_scan_once`), `api/server.py` (`auto_scan_min_order_infos`).

## Failure modes (all fail **closed**)
* Missing/invalid qty, invalid leverage, missing entry zone/SL/TP1, or missing API key → abort:
  no `auto_scan_signals` row is written, an `execution/aborted` audit row is recorded in
  `auto_scan_logs`, and **no** Telegram message is sent to the user's feed.
* Stale plan (live price already outside `(sl, tp1)`), Futures SL more than `4.5 %` away from
  `entry_price` (`|entry_price − sl| / entry_price > FUTURES_MAX_SL_DISTANCE_PCT`), or qty below
  exchange minimum → abort.
* `ExecutorError(-1000)` (network) → intent stays `entry_unknown` (never assumed flat).
* Agent disabled mid-flight (`selection_epoch` mismatch) → freshly created entry is cancelled, or
  flagged `uncertain` when cancellation cannot be confirmed.
