# UD — Session state (`auto_scan_market_settings` + `auto_scan_sessions`)

**AD refs**: [analyze_agent](../AD/analyze_agent.md), [analyze_store](../AD/analyze_store.md),
[trading_autoscan](../AD/trading_autoscan.md), [agent_status_transitions](agent_status_transitions.md)

## Fields that make up the state
| Field | Meaning | Written by |
|---|---|---|
| `user_enabled` | the user's **intent** (source of truth) | `set_auto_scan_market_enabled`, `set_auto_scan_session_symbols` |
| `enabled` | runtime flag the scheduler obeys | same + quota/night logic |
| `night_resume` | 1 while paused by the VN night window | `ensure_agent_intent_guard`, `maintain_auto_scan_daily_window` |
| `symbol` | comma list of analysis symbols (≤ `AUTOSCAN_MAX_SYMBOLS_PER_SESSION` = 5) | all writers |
| `qty`, `leverage`, `tp1_share` | sizing (qty in **USDT**, spot leverage = 0 when read; `tp1_share` is a legacy stored default — the Mini App no longer edits it, the open plan's `muc_tieu_chot` decides the exit) | enable/save |
| `selection_epoch` | monotonically increasing counter of selection changes | every effective write |
| `last_disable_source` / `last_disable_reason` | audit of the last disable | disable branch |

`auto_scan_sessions` holds `status = active|closed` with `started_at` / `ended_at`.

## State machine (per user × market)
```
                 enable (gates pass)
   idle  ─────────────────────────────▶  scanning        user_enabled=1, enabled=1, session active
     ▲                                        │
     │ disable (user)                         │ night window reached
     └────────────────────────────────────────┤  user_enabled=1, enabled=0, night_resume=1
     ▲                                        ▼
     │                                    night_paused
     │                                        │ wake hour reached
     │                                        └──▶ scanning (night_resume=0)
     │
     ├── agent quota exhausted ──▶ runtime 0, user_enabled stays 1 (intent preserved)
     └── over-quota / permission lost ──▶ Nghỉ ngơi (no write; derived at read time)
```
Terminal for **plans** (`intent_status`) is separate: a session can be idle while a plan is still
`placed` and protected — protection is never cancelled by a session change.

## Pre/postconditions
* Pre: `selection_epoch` read before placing an order (`expected_epoch`) must still match at
  placement time, else the order is cancelled (`agent_selection_allows`).
* Post: exactly one row per `(user_id, market)`; `enabled <= user_enabled`; `night_resume=1` ⇒
  `enabled=0`.
* Post: at most one `auto_scan_sessions` row with `status='active'` per `(user_id, market)`.

## Invariants (money)
1. Disabling a session **never** changes existing orders or protection; it only stops new scans.
   Only `cancel_pending_plan_orders` (explicitly) removes still-pending entries.
2. `user_controlled` plans (agent unticked across any non-terminal exchange/ledger status,
   including `NEW`, `PARTIALLY_FILLED`, `FILLED`, `placed`, `pending`, `preparing`, `send_failed`,
   `closing`, `recovery_required`) stay untouched on the exchange for manual user management, purge
   any unsent queued plan notifications, are excluded from capital shortfall and PnL, and are
   completely ignored by fill watchers, isolated-margin top-up, user-data streams, REST
   reconciliation, stale algo/OCO sweeps, TP-before-entry cancellation, and TTL cleanup.
3. Symbols of over-quota agents are not summed into the capital total
   (`_session_capital_symbols`) but their live plans keep being reconciled.
4. Disabling keeps `symbol/qty/leverage`; re-enabling with the same symbol set is a no-op
   (`already_enabled`) so the epoch does not churn.

## Error behaviour
* A non-`user` source cannot change selection (logged `[AGENT_SELECTION_BLOCKED]`) nor re-enable a
  user-disabled agent (`user_action_required`).
* `sqlite3` failures surface to the API as JSON `400/500`; the engine treats a failed read as
  "cannot tell" and skips the cycle rather than scanning with defaults.
* `selection_epoch` mismatch at placement → entry cancelled and reported; if the cancel is not
  confirmed the plan is marked uncertain (never assumed flat).

## Tests
`tests/test_autoscan_state_machine.py`, `tests/test_agent_state_migration.py`,
`tests/test_agent_lifecycle_matrix.py`, `tests/test_clear_and_rollback.py`.
