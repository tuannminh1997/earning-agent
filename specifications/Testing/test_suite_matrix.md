# Testing — Backend pytest suite index (`tests/test_*.py`)

**Validates**: [AD bot_entrypoint](../AD/bot_entrypoint.md), [AD analyze_orchestrator](../AD/analyze_orchestrator.md),
[AD agent_mode](../AD/agent_mode.md), [AD api_server](../AD/api_server.md),
[AD api_readers](../AD/api_readers.md), [AD credentials](../AD/credentials.md),
[AD streams](../AD/streams.md), [AD storage](../AD/storage.md)

## Covered
Index of the backend `pytest` suites complementing the dedicated scenario specs in
`specifications/Testing/`.

## Test suites by domain
* **Bot entrypoint & Telegram notifications**: `test_start_command.py`, `test_chat_silence.py`,
  `test_telegram_icons.py`, `test_telegram_style_b.py`, `test_plan_notification.py`,
  `test_plan_event_notification.py`, `test_plan_close_notification.py`.
* **Auth, admin, API keys & input security**: `test_admin_users.py`, `test_api_permissions.py`,
  `test_miniapp_key_api.py`, `test_miniapp_key_secrecy.py`, `test_credential_redaction.py`,
  `test_miniapp_input_validation.py`, `test_executor_and_keys.py`.
* **Capital invariant, fee buffer & coin-change scope**: `test_capital_invariant.py`,
  `test_capital_reserved.py`, `test_capital_fee_buffer.py`, `test_balance_guard.py`,
  `test_coin_change_scope.py`, `test_coin_change_stale_session.py`,
  `test_autoscan_dynamic_min.py`.
* **Agent settings, status, cache & session state**: `test_agent_settings.py`,
  `test_agent_guard.py`, `test_agent_quota.py`, `test_agent_status_order.py`,
  `test_agent_detail_badges.py`, `test_agent_wallet_resilience.py`,
  `test_agent_mark_price_cache.py`, `test_market_cache_ttl.py`, `test_agent_lifecycle_matrix.py`,
  `test_autoscan_state_machine.py`, `test_autoscan_sessions_pnl.py`, `test_multicoin.py`,
  `test_agent_state_migration.py`, `test_old_schema_preserved.py`, `test_clear_and_rollback.py`.
* **Analysis, packet, Spot modes, Predictions horizons & LLM/Reviewer**: `test_futures.py`,
  `test_spot_packet_parity.py`, `test_reference_levels_spot.py`, `test_spot_prompt_templating.py`,
  `test_spot_scan_mode.py`, `test_predict_horizons.py`, `test_tp_choice_and_structure.py`,
  `test_reviewer_and_tp2_policy.py`, `test_plan_reviewer.py`, `test_planner_supplier.py`,
  `test_evaluation_tracking_robust.py`.
* **Gates, placement invalidation, execution, protection, top-up & recovery**:
  `test_plan_gates.py`, `test_plan_invalidation.py`, `test_plan_invalidation_audit.py`,
  `test_manual_position_guard.py`, `test_pipeline_mock.py`, `test_it_autoscan_order.py`,
  `test_spot_order_flow.py`, `test_spot_fill_watch.py`, `test_margin_topup.py`,
  `test_margin_topup_once.py`, `test_margin_topup_paths.py`, `test_protection_chaos.py`,
  `test_flat_close_classification.py`, `test_pnl_enrichment_resilience.py`,
  `test_fail_closed_fixes.py`, `test_user_stream_cleanup.py`, `test_v4_fixes.py`,
  `test_enable_checks.py`, `test_phase4_audit_regressions.py`.

## Command
```bash
python -m pytest tests -q
```
