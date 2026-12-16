# AD — `trading/autoscan.py`

## Purpose
Auto Scan scheduling, per-agent Spot scan-mode cadence, per-agent quota/selection state, E1
placement-invalidation audit logging, guard alerts and the balance-alert transition map.

## Public API / entry points
* Sessions & agent config: `list_auto_scan_sessions`, `get_auto_scan_market_settings`,
  `get_miniapp_agent_symbols`, `set_miniapp_agent_settings` (persists per-card `mode` via
  `normalize_spot_mode`), `read_miniapp_agent_configs`, `get_miniapp_agent_configs`,
  `_auto_scan_order_cfg` (returns effective sizing + `mode`).
* Quota: `get_auto_scan_quota_paused`, `get_agent_quota_state`, `reserve_agent_quota_call`,
  `refund_agent_quota_call`, `get_agent_quota_paused_map`, `get_auto_scan_glm_quota_state`,
  `reserve_auto_scan_glm_call`.
* Scheduling & Spot scan-mode cadence: `maintain_auto_scan_daily_window`, `_sleep_window_active`,
  `_spot_agent_modes`, `spot_scan_mode_for_user`, `_spot_scan_mode_state`, `_log_spot_scan_mode`,
  `_spot_auto_scan_interval_seconds` (`900` s when any Spot agent is `short`, else `3600` s),
  `_auto_scan_interval_seconds`, `_slot_is_hour_aligned`, `spot_user_scan_due_in_slot`,
  `_auto_scan_slot_info`, `should_run_auto_scan_now`, `claim_auto_scan_slot`.
* Selection & guard: `get_agent_selection_state`, `agent_selection_allows`,
  `record_agent_scan_time`, `get_agent_scan_times`, `ensure_agent_intent_guard`,
  `get_agent_guard_alerts`, `_insert_agent_state_audit`.
* Lifecycle & audit logs: `disable_user_auto_scan`, `reset_user_auto_scan_config`,
  `get_auto_scan_enabled_users`, `_record_auto_scan_log`,
  `record_plan_invalidation_skip` (persists E1 live-tick invalidation skips into
  `plan_invalidation_skips`), `_auto_scan_text_header`, `_autoscan_balance_alert_once` /
  `_autoscan_balance_alert_reset`.

## Inputs / outputs
Ids, `market`, `agent`, slot strings (`"2026-01-01T10:00"`), config dicts. Outputs are dicts and
booleans (`claim_auto_scan_slot` returns `True` only for the caller that atomically claimed the
slot).

## Data / state it owns
`auto_scan_settings`, `auto_scan_market_settings`, `auto_scan_sessions`, `auto_scan_state`,
`auto_scan_logs`, `plan_invalidation_skips`, `miniapp_agent_settings`, `auto_scan_agent_quota`,
`agent_scan_state`, `agent_state_audit`, plus `_SPOT_SCAN_MODE_LOGGED` and balance-alert memory.

## Dependencies
* **Depends on**: `core.agent_mode`, `core.analyze_utils`, `core.analyze_config`,
  `core.analyze_store`, `core.telegram_icons`, `storage.evaluation_store`.
* **Depended on by**: `core/analyze_agent.py`, `core/analyze_scan.py`, `core/analyze_store.py`,
  `core/analyze.py`, `api/readers.py`, `api/server.py`, `trading/protection.py`.

## Failure modes
* `claim_auto_scan_slot` uses conditional SQLite state updates so two workers never scan the same
  slot.
* When a roster mixes `short` (15m) and `long` (1h) Spot agents, the market slot ticks every 900 s
  while `spot_user_scan_due_in_slot` restricts `long`-only users to `:00` hour-aligned slots.
* Unreadable Spot `mode` in SQLite falls back to `"long"` (hourly) with a `[SCAN]` log line.
* Quota exhaustion pauses the agent cleanly and refunds on failed scan execution.
