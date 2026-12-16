# AD — `core/analyze_agent.py`

## Purpose
Owns the **agent enable/disable gate** and the **session configuration writes** for the
Mini App: which agents may run, with which coin/qty/leverage (the legacy stored `tp1_share` is
kept as a harmless default — the UI no longer edits it and placement derives the exit ratio
from the model's `muc_tieu_chot`).

## Public API / entry points
| Symbol | Role |
|---|---|
| `set_auto_scan_market_enabled(user_id, chat_id, market, enabled, symbol, qty="", leverage=None, tp1_share=None, source="user")` | enable/disable one market session; returns `{enabled, quota_blocked, glm_calls_today?, glm_calls_remaining?, already_enabled?, leverage_invalid?, enable_blocked?, user_action_required?, error?}` |
| `set_auto_scan_session_symbols(user_id, chat_id, market, symbols, enable_intent=False)` | change the coin list of an enabled (or quota-paused) session without touching qty/leverage |
| `save_auto_scan_market_config(user_id, chat_id, market, symbol, qty="", leverage=0, tp1_share=None, update_sizing=True)` | persist symbol list **without** enabling; `update_sizing=False` for the per-agent editor |
| `_agent_enable_block_reason(user_id, market, symbol)` | missing key / no trade permission / Futures not ISOLATED |
| `_agent_enable_capital_block(user_id, market, symbol_csv)` | wallet cannot cover the **total** of the selected agent set; the symbols being enabled are passed as `always_count` so they are counted even while the agent is still OFF, and coins of OTHER switched-OFF agents are dropped by `capital_needs` |

## Inputs / outputs
* Inputs: ids, `market`, symbol CSV / list, `qty` (USDT capital as text), optional `leverage`
  (`None` keeps per-agent card leverage without session override; any explicit Futures leverage must
  sit in `1..50`), legacy `tp1_share ∈ [0,1]` (optional; defaults to stored value else `0.8`, no
  longer sent by the Mini App), and `source` (`"user"` for UI actions; a non-`"user"` source cannot
  re-enable a session whose stored `user_enabled == 0`).
* Outputs: dict with the resulting runtime state or an `error` string; raises `ValueError`
  for out-of-range `tp1_share` or invalid `save_auto_scan_market_config` sizing.

## Data / state it owns
Writes `auto_scan_market_settings` (`enabled`, `user_enabled`, `symbol`, `qty`, `leverage`,
`tp1_share`, `night_resume`, `selection_epoch`), `auto_scan_sessions` (open/close),
`auto_scan_settings` (quota-resume reset), and `agent_state_audit` rows on every
before/after change.

## Dependencies
* **Depends on**: `trading.autoscan` (`_insert_agent_state_audit`,
  `_autoscan_balance_alert_reset`, `_active_auto_scan_session_id`, `_auto_scan_order_cfg`,
  `get_auto_scan_market_settings`), `core.analyze_capital` (`capital_needs`,
  `_capital_leverage`, `_session_capital_symbols`), `core.analyze_config`, `core.analyze_utils`,
  `core.analyze_store` (`init_auto_scan_db`), `execution.executor`, `credentials.key_store`.
* **Depended on by**: `api/server.py`, `core/analyze.py` ([`analyze_orchestrator.md`](./analyze_orchestrator.md)),
  `trading/recovery.py`.

## Failure modes
* Enabling is blocked (never partially applied) when: an explicit Futures leverage is outside
  `1..50` (including `0`), API key is missing, Futures/Spot trade permission is missing, coin is not
  on ISOLATED margin, qty is unreadable, or the wallet is short of the **combined** requirement.
  The combined requirement counts the agents being enabled (`always_count`) even while they are
  still OFF — the disabled-agent filter of `capital_needs` may never turn this gate into "0 needed".
* Disabling **keeps** symbol/qty/leverage, sets `enabled=0, user_enabled=0`, closes the active
  session and records `last_disable_source` / `last_disable_reason='manual_disable'`.
* A non-`user` source cannot re-enable a session the user turned off (`user_action_required=True`).
* `sqlite3` errors propagate — the API layer converts them into a JSON error.
