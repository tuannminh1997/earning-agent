"""Core analysis entry point.

The implementation lives in the sibling ``core.analyze_*`` modules; every name that used
to be defined here is imported and re-exported below so call sites keep working unchanged.
"""

import sys as _sys
import types as _types

import asyncio
import json
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv

from storage.evaluation_store import (
    AUTOSCAN_LOG_RETENTION_DAYS,
    ENTRY_WAIT_HOURS,
    TRADE_MAX_HOLD_HOURS,
    cleanup_evaluation_data,
    clear_evaluation_data,
    prompt_hash,
    save_evaluation_case,
)
from storage.mode_migration import migrate_mode_values

from core.analyze_config import (
    AGENT_GUARD_ENABLED,
    AGENT_GUARD_INTERVAL_SECONDS,
    AUTOSCAN_AGENT_QUOTA_PER_DAY,
    AUTOSCAN_CANDLE_CLOSE_DELAY_SECONDS,
    AUTOSCAN_DEBUG,
    AUTOSCAN_INTERVAL_SECONDS,
    AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY,
    AUTOSCAN_MAX_SYMBOLS_PER_SESSION,
    AUTOSCAN_MODES,
    AUTOSCAN_SCHEDULER_TICK_SECONDS,
    AUTOSCAN_SEND_NO_TRADE,
    AUTOSCAN_SYMBOL_TIMEOUT_SECONDS,
    BINANCE_FUTURES_API_BASE,
    BINANCE_FUTURES_DEPTH_URL,
    BINANCE_FUTURES_KLINES_URL,
    BINANCE_FUTURES_SYMBOL_ALIASES,
    BINANCE_QUOTE_ASSET,
    BINANCE_SPOT_API_BASE,
    BINANCE_SPOT_DEPTH_URL,
    BINANCE_SPOT_KLINES_URL,
    CHECK_INTERVAL_HOURS,
    DB_PATH,
    FUTURES_DISPLAY,
    FUTURES_FULL_COLS_N,
    FUTURES_PROTECTION_POLL_SECONDS,
    FUTURES_TIMEFRAMES,
    HIDDEN_LEARNING_RESULTS,
    HIDDEN_LEARNING_RETENTION_LIMIT,
    MINIAPP_AGENT_COUNT_MAX,
    OPENROUTER_API_KEY,
    OPENROUTER_BASE_URL,
    OPEN_PREDICTION_RESULTS,
    ORDERBOOK_BANDS_PCT,
    ORDERBOOK_DEPTH_LIMIT,
    ORDERBOOK_ZONE_BIN_PCT,
    PLANNER_API_RETRIES,
    PLANNER_MAX_CONTINUATIONS,
    PLANNER_MAX_OUTPUT_TOKENS,
    PLANNER_MODEL,
    PLANNER_OUTPUT_TOKEN_CAP,
    PLANNER_REASONING_EFFORT,
    PLANNER_RETRY_LIMIT,
    PLANNER_RETRY_REASONING_EFFORT,
    PLANNER_RETRY_SLEEP_SECONDS,
    PLANNER_RETRY_TIMEOUT_SECONDS,
    PLANNER_SUPPLIER,
    PLANNER_TEMPERATURE,
    PLANNER_TIMEOUT_SECONDS,
    PLAN_REVIEWER_ENABLED,
    PLAN_REVIEWER_MIN_TOTAL,
    PLAN_REVIEWER_MODEL,
    PLAN_REVIEWER_TIMEOUT_SECONDS,
    PREDICT_LONG_TIMEFRAMES,
    RESULT_CHECK_INTERVAL,
    SPOT_DISPLAY,
    SPOT_FULL_COLS_N,
    SPOT_LONG_ROLES,
    SPOT_SL_BUFFER_CEILING_PCT,
    SPOT_SL_BUFFER_PCT,
    SPOT_TIMEFRAMES,
    VISIBLE_PREDICTION_RETENTION_LIMIT,
    VN_TZ,
    _AUTO_MARKET,
    _ENABLE_CHECKS,
    _ORDERBOOK_DEPTH_ALLOWED,
    _PLAN_REVIEW_QUESTIONS,
    _REVIEW_SCORE_CRITERIA,
    _env_float,
    _env_int,
    _market_bool,
    _market_env,
    _market_int,
    _normalize_auto_scan_modes,
    _normalize_provider_slug,
    _orderbook_depth_requested,
    _parse_auto_scan_symbols_text,
    _parse_futures_display,
    _parse_spot_display,
    _parse_supplier_list,
    _per_market,
    _safe_log,
    normalize_auto_scan_symbol,
)
from core.analyze_utils import (
    _log_market_mode_banner,
    _truncate_text,
    fmt,
    format_vn_datetime,
    iso,
    macd_momentum_text,
    parse_utc_datetime,
    utc_now,
)
from core.analyze_tasks import (
    _AGENT_SELECTION_LOCK,
    _BACKGROUND_TASKS,
    _RECOVERY_LOCKS,
    _spawn_background,
    agent_selection_lock,
    shutdown_background_tasks,
)
from core.analyze_prompts import (
    FUTURES_FRAME_EMA,
    FUTURES_FRAME_ORDER,
    SPOT_PROMPT_PLACEHOLDERS,
    _load_prompt_file,
    _mode_frame_roles,
    _remove_hidden_liquidity_sections,
    _strip_public_evidence_for_user,
    _v50_closed_df,
    _v50_indicator_series,
    _v50_live_line,
    _v50_raw_candles,
    _v50_raw_limit,
    _v50_time_value,
    _v50_timestamp_value,
    build_futures_user_prompt,
    build_user_prompt,
    load_system_prompt,
    log_hidden_rejection,
    long_insufficient_data_note,
    render_chat_plan_text,
    render_plan_text,
    sanitize_user_output,
    spot_prompt_frame_values,
)
from core.analyze_llm import (
    _is_length_stop,
    _is_no_provider_error,
    _is_supplier_retryable,
    _is_transient_llm_error,
    _openrouter_create_once,
    _openrouter_review_plan,
    _plan_reviewer_payload,
    _remaining_llm_timeout,
    _review_plan_if_enabled,
    _review_rejection_reason,
    _review_verdict_answer,
    _review_verdict_fields,
    build_local_reasoning_summary,
    create_with_continuation,
    ensure_ai_config,
    get_ai_model_name,
    get_ai_provider_label,
    llm_create_once,
    request_json_analysis,
)
from core.telegram_icons import FILLED
from core.analyze_store import (
    AGENT_PLAN_TERMINAL_STATES,
    _apply_sleep_window,
    _auto_scan_agent_has_active_plan,
    _auto_scan_symbol_has_active_plan,
    _ensure_v50_tables,
    _plan_is_bot_managed,
    _record_auto_scan_signal,
    _rollback_auto_scan_signal,
    _save_analysis_snapshot,
    _upsert_intent,
    get_active_agent_plan_snapshot,
    get_agent_count,
    get_sleep_window_hours,
    init_auto_scan_db,
    init_prediction_db,
    mark_futures_protection_pending,
    next_session_plan_id,
    release_user_controlled_plans,
    set_agent_count,
)
from core.analyze_capital import (
    CAPITAL_DEFAULT_FUTURES_LEVERAGE,
    CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR,
    _CAPITAL_COMMITTED_INTENT_STATUSES,
    _CAPITAL_LIVE_INTENT_STATUSES,
    _CAPITAL_WARNED,
    _QTY_THOUSANDS_SUFFIX,
    _SPOT_TERMINAL_INTENTS,
    _TERMINAL_INTENT_STATUSES,
    _agents_allowed_by_admin,
    _capital_detail_rows,
    _capital_ledger_entry_margins,
    _capital_ledger_fill_states,
    _capital_leverage,
    _capital_parse_qty,
    _capital_part_text,
    _capital_position_entry,
    _capital_reserved_map,
    _capital_scope_totals,
    _capital_stored_cfg,
    _capital_to_cent,
    _disabled_agent_symbols,
    _enabled_agent_names,
    _session_capital_symbols,
    _spot_open_order_locked,
    _symbols_user_controlled,
    _symbols_with_live_order,
    capital_needs,
    capital_position_reserved,
    capital_preview_need,
    capital_save_plan,
    capital_short_message,
)
from core.analyze_protection import (
    PLAN_CLOSE_DEADLINE_SECONDS,
    _PLAN_CLOSE_DRAIN_LOCK,
    _PLAN_EVENT_DRAIN_LOCK,
    _SPOT_SAFETY_LOCK,
    _apply_futures_sl_buffer,
    _apply_spot_sl_buffer,
    _drain_plan_close_notifications,
    _drain_plan_event_notifications,
    _futures_atr14_pct,
    _futures_sl_buffer_pct,
    _queue_entry_filled_notification,
    _reviewer_finished_at,
    _send_pending_plan_close_notifications,
    _send_pending_plan_event_notifications,
    _serialized_spot_safety,
    _spot_sl_buffer_pct,
    _watch_futures_close_and_cleanup,
    _watch_spot_fill_and_protect,
    ensure_spot_protection,
    ensure_spot_recovery,
)
from core.analyze_analysis import (
    _analyze_symbol_futures,
    analyze_symbol,
    auto_check_pending_predictions,
    predict_chat_analysis,
    predict_chat_coin,
    prepare_analysis_context,
)
from core.analyze_agent import (
    _agent_enable_block_reason,
    _agent_enable_capital_block,
    save_auto_scan_market_config,
    set_auto_scan_market_enabled,
    set_auto_scan_session_symbols,
)
from core.analyze_scan import (
    _AUTO_SCAN_RUN_LOCK,
    _auto_execute_plan,
    _describe_min_usdt,
    _example_min_usdt,
    auto_scan_min_order_infos,
)
from trading.market_data import (resolve_binance_symbol, get_binance_symbols, check_binance_symbol, _binance_get_with_retry, get_current_price_raw, fetch_orderbook_snapshot, summarize_orderbook, get_binance_klines_since, get_long_short_ratio_context, _interval_to_timedelta, get_binance_klines, get_current_price_str, load_timeframe_data_futures, collect_timeframe_data, _BINANCE_SYMBOLS_CACHE, _BINANCE_SYMBOLS_TTL_SECONDS)  # noqa: F401  (re-exported for call sites)
# The owner's pre-placement gates (A1–A4 buffer/SL budget, C1 trend, C3 entry chase) live in
# ONE pure module so the scan, the manual path and `scripts/replay_gates.py` share the maths.
from trading import plan_gates as _plan_gates
from trading.lifecycle import (get_result_check_interval, prune_prediction_history, save_prediction, get_due_predictions, schedule_next_check, mark_entry_filled, update_prediction_result, evaluate_prediction_lifecycle, clear_prediction_history, _row_to_pred, _tp_sl_result, _calculate_mae_mfe, _update_prediction_lifecycle_metrics)  # noqa: F401  (re-exported for call sites)
from trading.engine_plan import (_extract_json_object, _num_or_none, _extract_legacy_confidence, parse_prediction_from_output, parse_predict_horizon, validate_chat_plan, _calc_rr, _compat_lifecycle_status, _entry_touched, _price_in_entry_range, _entry_price, _range_low_high)  # noqa: F401  (re-exported for call sites)
from trading.engine_indicators import (calculate_ema, calculate_rsi, calculate_macd, calculate_adx, calculate_atr, calculate_daily_vwap, add_indicators, add_indicators_futures)  # noqa: F401  (re-exported for call sites)
from trading.packet import (_safe_float, _last_close_from_data, _analysis_row, _taker_buy_ratio, _candle_delta, _live_candle_progress, build_market_snapshot, _missing_critical_timeframes, build_feature_engineering_block, build_feature_snapshot, _futures_time_label, _futures_dist_text, _futures_candle_block, _futures_singles_block, _futures_hh_ll, REFERENCE_LEVEL_KEYS, REFERENCE_LEVELS_HEADER, FUTURES_HH_LL_SPEC, FRAME_DURATION_ORDER, FUTURES_REGIME_ROLES, frames_large_to_small, regime_context, reference_levels_block, structure_swing_block, build_spot_reference_levels_block, build_spot_packet, _fetch_daily_weekly_levels, get_funding_rate_history, _futures_oi_price_changes, _futures_taker_windows, _futures_regime_context, _fetch_futures_derivs, build_futures_packet)  # noqa: F401  (re-exported for call sites)
from trading.protection import (_futures_topup_isolated_margin, _can_release_futures_protection, reconcile_futures_plan_protection, reconcile_margin_funded_flags, handle_futures_algo_update, handle_spot_user_event, ensure_no_futures_orphan_protection)  # noqa: F401  (re-exported for call sites)
from trading.recovery import (recover_spot_intent_ledger, update_signal_orders, delete_session_signals, list_session_signals, _plan_close_payload, _plan_notifications_enabled, _plan_close_age_seconds, _enqueue_plan_close_notification, _mark_signal_closed, pending_plan_close_notifications, mark_plan_close_notification_sent, update_plan_close_notification_payload, _fresh_plan_close_payload, _mark_futures_plan_closing, _cleanup_futures_plan_algos, _update_signal_fields, ensure_futures_recovery, _run_intent_recovery, _run_intent_recovery_unlocked, _user_controlled_entry_coids, ensure_futures_entry_ttl_cleanup, ensure_spot_entry_ttl_cleanup, cancel_waiting_entries_hit_tp, PLAN_EVENT_ENTRY_FILLED, PLAN_EVENT_ENTRY_CANCELLED, enqueue_plan_event_notification, pending_plan_event_notifications, mark_plan_event_notification_sent)  # noqa: F401  (re-exported for call sites)
from trading.autoscan import (_auto_scan_quota_day_key, _active_auto_scan_session_id, list_auto_scan_sessions, get_auto_scan_quota_paused, _insert_agent_state_audit, _agent_quota_key, get_agent_quota_state, reserve_agent_quota_call, refund_agent_quota_call, record_agent_scan_time, get_agent_scan_times, get_agent_quota_paused_map, get_agent_guard_alerts, get_agent_selection_state, agent_selection_allows, get_auto_scan_market_settings, get_miniapp_agent_symbols, set_miniapp_agent_settings, read_miniapp_agent_configs, get_miniapp_agent_configs, _auto_scan_order_cfg, maintain_auto_scan_daily_window, _sleep_window_active, ensure_agent_intent_guard, get_auto_scan_glm_quota_state, reserve_auto_scan_glm_call, disable_user_auto_scan, reset_user_auto_scan_config, get_auto_scan_enabled_users, _auto_scan_state_get, _auto_scan_state_set, _auto_scan_interval_seconds, _slot_state_key, _auto_scan_slot_info, should_run_auto_scan_now, claim_auto_scan_slot, _record_auto_scan_log, record_plan_invalidation_skip, _auto_scan_text_header, _autoscan_balance_alert_key, _autoscan_balance_alert_once, _autoscan_balance_alert_reset, spot_scan_mode_for_user, _spot_scan_mode_state, _log_spot_scan_mode, _spot_auto_scan_interval_seconds, _slot_is_hour_aligned, spot_user_scan_due_in_slot)  # noqa: F401  (re-exported for call sites)
from trading.pnl import (_record_futures_realized_pnl, _record_futures_realized_pnl_retry, resolve_futures_flat_close, _record_futures_entry_commission, refresh_auto_scan_futures_pnl, _record_futures_funding_for_session, _record_spot_realized_pnl, _record_spot_realized_pnl_retry, _record_plan_pnl_value, _AUTO_SCAN_PNL_REFRESH_LOCK)  # noqa: F401  (re-exported for call sites)



def recover_intent_ledger(user_id: int, keys: tuple[str, str], mode: str) -> list[dict]:
    """Scan non-terminal intents and recover them by querying Binance.

    This handles process crashes/restarts where:
    - Order was placed but DB wasn't updated with orderId/algoId
    - TP/SL algo orders were not created
    - Network error after Binance received request (entry_unknown)

    Recovery actions per intent_status:
    - entry_submitting/entry_unknown: query Binance by origClientOrderId to get the
      real orderId/status. **Never place the order again** — only use the order that already exists.
    - entry_accepted/protection_submitting/recovery_required: check the position, create
      the missing TP/SL; if the entry is gone / no position remains, cancel the orphan algos and close the ledger.

    Returns list of recovery actions taken.
    """
    init_auto_scan_db()
    if mode == "spot":
        return recover_spot_intent_ledger(user_id, keys)
    if mode != "futures":
        return []

    from execution import executor

    api_key, secret = keys
    base = executor.FUTURES_API_BASE
    recovered: list[dict] = []
    # Existing DB rows may predate the per-agent tp1_share column. Recovery is
    # allowed to use the persisted session value only for those rows; new order
    # placement never uses this fallback.
    raw_session_share = (get_auto_scan_market_settings(user_id, "futures") or {}).get("tp1_share")
    session_share = float(raw_session_share if raw_session_share is not None else 0.8)
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, plan_id, symbol, exchange_symbol, direction, intent_status,
                   order_status, close_reason, entry_new_client_order_id, tp_client_algo_id,
                   tp2_client_algo_id, sl_client_algo_id, sl2_client_algo_id,
                   entry_order_id, tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id,
                   qty, tp1, tp2, sl, tp1_share
            FROM auto_scan_signals
            WHERE user_id=? AND mode='futures'
              AND LOWER(COALESCE(order_status,'')) <> 'user_controlled'
              AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'
              AND (
                (intent_status IS NULL AND (
                    order_status IN ('placed','send_failed')
                    OR entry_order_id IS NOT NULL OR entry_new_client_order_id IS NOT NULL
                ))
                OR intent_status NOT IN ('placed','closed','canceled','expired','failed',
                                         'manual_canceled','user_controlled')
                OR (intent_status='failed' AND (
                    entry_order_id IS NOT NULL OR entry_new_client_order_id IS NOT NULL
                ))
                OR (intent_status='placed' AND (
                    COALESCE(tp_algo_id,'')<>'' OR COALESCE(tp2_algo_id,'')<>'' OR
                    COALESCE(sl_algo_id,'')<>'' OR COALESCE(sl2_algo_id,'')<>''
                ))
            )
            """,
            (user_id,),
        ).fetchall()

    # Hedge mode is an ACCOUNT property, not per plan → ask once.
    try:
        hedge = executor._detect_hedge(base, api_key, secret)
    except Exception:
        hedge = False

    from core.analyze_store import _plan_is_user_controlled

    for row in rows:
        (signal_id, plan_id, symbol, exchange_symbol, direction, intent_status,
         order_status, close_reason, entry_coid, tp_coid, tp2_coid, sl_coid, sl2_coid,
         entry_oid, tp_oid, tp2_oid, sl_oid, sl2_oid,
         qty, tp1, tp2, sl, plan_tp1_share) = row
        if plan_id and _plan_is_user_controlled(user_id, "futures", str(plan_id)):
            continue
        symbol = exchange_symbol or symbol
        entry_executed = 0.0
        entry_status = ""
        entry_avg = 0.0

        pos_side = direction if hedge else "BOTH"

        def _set_status(status: str, **extra: str | int | None) -> None:
            sets = ["intent_status=?"]
            vals: list = [status]
            # A confirmed close ends the invisible "Completing" step right away —
            # the card must go back to Scanning, not stay on the old order.
            if str(status).lower() == "closed":
                sets.append("completed=1")
            for col, val in extra.items():
                if val is not None:
                    sets.append(f"{col}=?")
                    vals.append(str(val))
            sets.append("updated_at=?")
            vals.append(iso(utc_now()))
            vals.extend([user_id, "futures", plan_id])
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    f"UPDATE auto_scan_signals SET {', '.join(sets)} "
                    "WHERE user_id=? AND mode=? AND plan_id=? "
                    "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
                    "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled'", vals)
                conn.commit()

        # Emergency-close handling: a closed/closing plan must NEVER get new
        # TP/SL. For "closing", first query the deterministic emergency order
        # to learn whether the close actually reached the exchange.
        order_state = str(order_status or "").lower()
        reason_state = str(close_reason or "").upper()
        if order_state == "closing" and reason_state in {
                "TP1", "TP2", "SL", "PROTECTION_CLEANUP", "RECOVERY_POSITION_FLAT"}:
            cleanup = _cleanup_futures_plan_algos(
                keys, symbol, plan_id, (tp_oid, tp2_oid, sl_oid, sl2_oid))
            if cleanup.get("confirmed"):
                _mark_signal_closed(signal_id, reason_state)
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "terminal_plan_cleanup_confirmed",
                                  "canceled": cleanup.get("canceled", [])})
            else:
                _set_status("recovery_required", order_status="closing",
                            close_reason=reason_state)
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "terminal_plan_cleanup_pending",
                                  "remaining": cleanup.get("remaining")})
            continue
        if order_state in {"closed", "closing"}:
            emergency_closed = order_state == "closed"
            if order_state == "closing":
                emergency_coid = f"{plan_id}-emg"[:36]
                em = None
                em_status = ""
                try:
                    em = executor.signed_request(
                        base, api_key, secret, "GET", "/fapi/v1/order",
                        {"symbol": symbol, "origClientOrderId": emergency_coid})
                    em_status = str((em or {}).get("status") or "").upper()
                except executor.ExecutorError as exc:
                    if exc.code in (-2011, -2013):
                        em_status = "NOT_FOUND"
                    else:
                        _set_status("recovery_required", order_status="closing",
                                    close_reason="EMERGENCY_CLOSE_PENDING")
                        recovered.append({"plan_id": plan_id, "symbol": symbol,
                                          "action": "emergency_close_state_query_failed",
                                          "error": str(exc)})
                        continue
                except Exception as exc:
                    _set_status("recovery_required", order_status="closing",
                                close_reason="EMERGENCY_CLOSE_PENDING")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "emergency_close_state_query_failed",
                                      "error": str(exc)})
                    continue
                if em_status == "FILLED":
                    emergency_closed = True
                    em_oid = (em or {}).get("orderId")
                    if em_oid not in (None, ""):
                        _record_futures_realized_pnl_retry(
                            user_id, signal_id, symbol, em_oid, keys)
                elif em_status in {"CANCELED", "EXPIRED", "REJECTED", "NOT_FOUND"}:
                    # A missing emergency order is ambiguous until the live
                    # position is checked. If flat, this plan has already ended;
                    # never rebuild its old protection merely because its entry
                    # order remains FILLED in history.
                    try:
                        live_qty = executor.futures_position_qty(keys, symbol, direction)
                        open_algos = executor.open_futures_algo_orders(keys, symbol)
                    except Exception as exc:
                        _set_status("recovery_required", order_status="closing",
                                    close_reason="EMERGENCY_CLOSE_PENDING")
                        recovered.append({"plan_id": plan_id, "symbol": symbol,
                                          "action": "close_state_unresolved",
                                          "error": str(exc)})
                        continue
                    if open_algos is None:
                        _set_status("recovery_required", order_status="closing",
                                    close_reason="EMERGENCY_CLOSE_PENDING")
                        recovered.append({"plan_id": plan_id, "symbol": symbol,
                                          "action": "close_algo_state_unresolved"})
                        continue
                    plan_algos = [
                        item for item in open_algos
                        if isinstance(item, dict)
                        and str(item.get("clientAlgoId") or "").startswith(f"{plan_id}-")
                    ]
                    if live_qty <= 0 and not plan_algos:
                        resolved = resolve_futures_flat_close(
                            user_id, signal_id, symbol, direction, keys,
                            entry_order_id=entry_oid, plan_id=plan_id,
                            algo_ids=(tp_oid, tp2_oid, sl_oid, sl2_oid))
                        _mark_signal_closed(
                            signal_id,
                            resolved.get("reason") or "RECOVERY_POSITION_FLAT",
                            resolved.get("close_price"))
                        recovered.append({"plan_id": plan_id, "symbol": symbol,
                                          "action": "closed_position_already_flat"})
                        continue
                    if live_qty <= 0 and plan_algos:
                        # A flat position makes this plan terminal, but its
                        # conditional orders can still trigger against a future
                        # position. Cancel only this plan's algo IDs, then verify
                        # the exchange no longer reports any of them before close.
                        cleanup = _cleanup_futures_plan_algos(
                            keys, symbol, plan_id, (tp_oid, tp2_oid, sl_oid, sl2_oid))
                        if not cleanup.get("confirmed"):
                            _set_status("recovery_required", order_status="closing",
                                        close_reason="PROTECTION_CLEANUP")
                            recovered.append({"plan_id": plan_id, "symbol": symbol,
                                              "action": "flat_algo_cleanup_unverified",
                                              "canceled": cleanup.get("canceled", []),
                                              "remaining": cleanup.get("remaining")})
                            continue
                        resolved = resolve_futures_flat_close(
                            user_id, signal_id, symbol, direction, keys,
                            entry_order_id=entry_oid, plan_id=plan_id,
                            algo_ids=(tp_oid, tp2_oid, sl_oid, sl2_oid))
                        _mark_signal_closed(
                            signal_id,
                            resolved.get("reason") or "RECOVERY_POSITION_FLAT",
                            resolved.get("close_price"))
                        recovered.append({"plan_id": plan_id, "symbol": symbol,
                                          "action": "closed_position_flat_after_algo_cleanup",
                                          "canceled": cleanup.get("canceled", [])})
                        continue
                    # No close order exists and the position is still open. Resume
                    # protection recovery for this active plan below.
                    order_status = "recovery_required"
                else:
                    # NEW/PARTIALLY_FILLED: the close is still in flight.
                    _set_status("recovery_required", order_status="closing",
                                close_reason="EMERGENCY_CLOSE_PENDING")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "emergency_close_still_pending",
                                      "status": em_status})
                    continue
            if emergency_closed:
                open_algos = None
                try:
                    open_algos = executor.open_futures_algo_orders(keys, symbol)
                except Exception as exc:
                    print(f"[RECOVERY] {plan_id} cleanup open algos failed: {exc}", flush=True)
                if open_algos is None:
                    _set_status("recovery_required", order_status="closed",
                                close_reason="PROTECTION_CLEANUP")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "closed_cleanup_query_failed"})
                    continue
                cleanup_ids = [str(x) for x in
                               (tp_oid, tp2_oid, sl_oid, sl2_oid) if x not in (None, "")]
                for algo in open_algos:
                    if not isinstance(algo, dict):
                        continue
                    coid = str(algo.get("clientAlgoId") or "")
                    algo_id = algo.get("algoId")
                    if algo_id is not None and coid.startswith(f"{plan_id}-"):
                        cleanup_ids.append(str(algo_id))
                try:
                    if cleanup_ids:
                        executor.cancel_futures_algo_orders(keys, symbol, cleanup_ids)
                    remaining = executor.open_futures_algo_orders(keys, symbol)
                except Exception as exc:
                    remaining = None
                    print(f"[RECOVERY] {plan_id} cleanup failed: {exc}", flush=True)
                still_open = remaining is None or any(
                    isinstance(algo, dict)
                    and (str(algo.get("algoId")) in cleanup_ids
                         or str(algo.get("clientAlgoId") or "").startswith(f"{plan_id}-"))
                    for algo in (remaining or [])
                )
                if still_open:
                    _set_status("recovery_required", order_status="closed",
                                close_reason="PROTECTION_CLEANUP")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "closed_cleanup_unconfirmed",
                                      "algo_ids": cleanup_ids})
                    continue
                _set_status("closed", order_status="closed",
                            close_reason="PROTECTION_CLEANUP",
                            tp_algo_id="", tp2_algo_id="", sl_algo_id="", sl2_algo_id="")
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "closed_cleanup_only",
                                  "canceled_algo_ids": cleanup_ids})
                continue

        # 0. entry_unknown plan: the executor already failed to read BOTH the entry order and the
        # position when TP/SL placement failed (execution/orders.py → [PROTECTION_UNKNOWN]). The
        # queries below can fail again; a readable positionRisk is then the ONLY evidence that
        # there is exposure to protect, so it is consulted instead of leaving the plan unhandled.
        entry_unknown_plan = str(intent_status or "").lower() == "entry_unknown"
        unknown_position_found = False

        def _protect_unknown_entry_from_position() -> bool:
            """entry_unknown only: True when a position exists and must be protected.

            Sets entry_executed/entry_status so the protection block below attaches TP/SL for
            exactly the exchange quantity. A flat or unreadable position keeps the flag and the
            plan is retried on the next cycle — it is never cancelled or closed blindly.
            """
            nonlocal entry_executed, entry_status, unknown_position_found
            if not entry_unknown_plan:
                return False
            try:
                position = abs(float(executor.futures_position_qty(keys, symbol, direction) or 0.0))
            except Exception as pos_exc:
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_unknown_state_retry",
                                  "error": str(pos_exc)})
                return False
            if position <= 0:
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_unknown_state_retry",
                                  "error": "positionRisk không còn vị thế"})
                return False
            entry_executed = position
            entry_status = "FILLED"
            unknown_position_found = True
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "entry_unknown_position_found",
                              "executed": position})
            return True

        # 1. Get the REAL orderId/status of the entry (query, do not create).
        if entry_coid and not entry_oid:
            try:
                info = executor.signed_request(base, api_key, secret, "GET", "/fapi/v1/order",
                                      {"symbol": symbol, "origClientOrderId": entry_coid})
            except executor.ExecutorError as exc:
                if exc.code == -2011:
                    # The entry does not exist on the exchange → the request never reached it.
                    _set_status("canceled", order_status="canceled",
                                close_reason="ENTRY_CANCELED")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "entry_not_found_marked_canceled"})
                    continue
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_query_error", "error": str(exc)})
                if not _protect_unknown_entry_from_position():
                    continue
            except Exception as exc:
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_query_error", "error": str(exc)})
                if not _protect_unknown_entry_from_position():
                    continue
            else:
                entry_oid = info.get("orderId")
                entry_executed = float(info.get("executedQty") or 0)
                entry_avg = float(info.get("avgPrice") or 0) or float(info.get("price") or 0)
                status = str(info.get("status") or "").upper()
                entry_status = status
                _set_status("entry_accepted" if status in ("NEW", "PARTIALLY_FILLED") else status.lower(),
                           entry_order_id=entry_oid)
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "recovered_entry_order_id",
                                  "order_id": entry_oid, "status": status,
                                  "executed": entry_executed})

        # 2. Conclude from the entry status: expired/cancelled → no protection needed.
        # (skipped only when the entry_unknown fallback above already resolved the position —
        # the entry order itself is unreadable, so re-querying it would fail again.)
        if entry_oid and not unknown_position_found:
            try:
                info = executor.signed_request(base, api_key, secret, "GET", "/fapi/v1/order",
                                      {"symbol": symbol, "orderId": entry_oid})
            except executor.ExecutorError as exc:
                if exc.code == -2011:
                    _set_status("canceled", order_status="canceled",
                                close_reason="ENTRY_CANCELED")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "entry_gone_marked_canceled"})
                    continue
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_query_error", "error": str(exc)})
                if not _protect_unknown_entry_from_position():
                    continue
            except Exception as exc:
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_query_error", "error": str(exc)})
                if not _protect_unknown_entry_from_position():
                    continue
            else:
                entry_status = str(info.get("status") or "").upper()
                entry_executed = float(info.get("executedQty") or 0)
                entry_avg = float(info.get("avgPrice") or 0) or float(info.get("price") or 0)
            if entry_status in ("CANCELED", "EXPIRED", "REJECTED") and entry_executed <= 0:
                # The position does not exist → every pending algo is an orphan, cancel it.
                for aid in (tp_oid, tp2_oid, sl_oid, sl2_oid):
                    if not aid:
                        continue
                    try:
                        executor.signed_request(base, api_key, secret, "DELETE",
                                       "/fapi/v1/algoOrder",
                                       {"symbol": symbol, "algoId": aid})
                        recovered.append({"plan_id": plan_id, "symbol": symbol,
                                          "action": "canceled_orphan_algo", "algo_id": aid})
                    except Exception:
                        continue
                _set_status("canceled", order_status="canceled",
                            close_reason="ENTRY_CANCELED")
                continue
            if entry_status == "NEW":
                # Protection must never exist while the entry is still NEW.
                # Binance conditional orders are independent from the LIMIT
                # entry and would otherwise reduce an older aggregate position.
                orphan_ids = [x for x in (tp_oid, tp2_oid, sl_oid, sl2_oid)
                              if x not in (None, "")]
                if orphan_ids:
                    executor.cancel_futures_algo_orders(keys, symbol, orphan_ids)
                    _set_status("entry_accepted", tp_algo_id="", tp2_algo_id="",
                                sl_algo_id="", sl2_algo_id="")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "canceled_protection_while_entry_open",
                                      "algo_ids": orphan_ids})
                else:
                    _set_status("entry_accepted")
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_still_open"})
                continue

            if entry_status == "PARTIALLY_FILLED":
                # Do not allow the unfilled remainder to create extra exposure
                # after we attach protection to the executed quantity.
                remainder = executor.cancel_futures_entry_remainder(
                    keys, symbol, entry_oid)
                if not remainder.get("confirmed"):
                    _set_status("recovery_required")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "partial_entry_cancel_unconfirmed",
                                      "error": remainder.get("error") or remainder.get("status")})
                    continue
                # A cancel/fill race can complete the entry. Never attach using
                # the stale partial quantity returned by the first query.
                entry_status = str(remainder.get("status") or entry_status).upper()
                entry_executed = float(remainder.get("executed") or entry_executed)
                if entry_executed > 0:
                    # Persist HOW MUCH really filled (COINS), because the isolated-margin
                    # top-up sizes its target on the FILLED quantity, not on the ordered
                    # notional: a half-filled position must never receive the full reserve
                    # (`trading/protection._futures_topup_isolated_margin`, F8).
                    try:
                        _update_signal_fields(user_id, "futures", plan_id,
                                              executed_qty=entry_executed)
                    except Exception as exc:  # noqa: BLE001 - the ledger is best effort here
                        print(f"[MARGIN_TOPUP] plan={plan_id} không ghi được executed_qty "
                              f"({entry_executed}): {type(exc).__name__}: {exc}", flush=True)

        # Fee data is available only after at least one entry fill.  Record it
        # before protection placement so a crash/restart cannot leave the
        # session P/L permanently overstated.
        if entry_executed > 0 and entry_status in ("PARTIALLY_FILLED", "FILLED"):
            fee_result = _record_futures_entry_commission(
                user_id, signal_id, symbol, entry_oid, keys
            )
            if fee_result.get("recorded"):
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "recorded_entry_commission",
                                  "commission": fee_result.get("commission", 0)})

        # Only one watcher/recovery worker may create protection for an entry.
        # The CAS prevents a fast poll and the periodic job from submitting
        # duplicate algo orders at the same time.
        protection_cutoff = iso(utc_now() - timedelta(seconds=60))
        with sqlite3.connect(DB_PATH) as conn:
            claimed = conn.execute(
                """
                UPDATE auto_scan_signals
                SET intent_status='protection_submitting', updated_at=?
                WHERE user_id=? AND mode='futures' AND plan_id=?
                  AND (intent_status=? OR (? IS NULL AND intent_status IS NULL))
                  AND (COALESCE(intent_status,'') <> 'protection_submitting'
                       OR updated_at < ?)
                """,
                (iso(utc_now()), user_id, plan_id, intent_status, intent_status,
                 protection_cutoff),
            ).rowcount
            conn.commit()
        if not claimed:
            continue
        intent_status = "protection_submitting"

        # 3. Entry filled → ensure protection exists (create only what is missing). Test anchor kept verbatim: "# 3. Entry đã khớp"
        # Also top up ISOLATED margin to C×max(1,L×RISK_PCT)=C×1.6@x20 (liq. further).
        # (idempotent — re-running does not double the top-up). The pumped amount is what the
        # `entry filled` message reports ("đã bơm … USDT").
        topup_result: dict = {}
        try:
            _topup = _futures_topup_isolated_margin(user_id, keys, plan_id)
            topup_result = _topup if isinstance(_topup, dict) else {}
        except Exception as _tu_exc:
            print(f"[MARGIN_TOPUP] plan={plan_id} loi: {_tu_exc}", flush=True)
        try:
            positions = executor.signed_request(base, api_key, secret, "GET",
                                       "/fapi/v2/positionRisk", {"symbol": symbol})
            positions = positions.get("data") if isinstance(positions, dict) else positions
            if isinstance(positions, dict):
                positions = [positions]
            position_amt = 0.0
            for pos in positions or []:
                if pos.get("symbol") == symbol and str(pos.get("positionSide") or "BOTH") == pos_side:
                    position_amt += float(pos.get("positionAmt") or 0)
        except Exception as exc:
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "position_query_error", "error": str(exc)})
            continue

        # positionRisk can briefly lag the order endpoint immediately after a
        # fill.  executedQty is authoritative for the protection quantity; a
        # transient zero position must never turn a filled entry into "closed".
        recorded_algo_ids = (tp_oid, tp2_oid, sl_oid, sl2_oid)
        if position_amt == 0 and any(x not in (None, "") for x in recorded_algo_ids):
            # If an already-recorded protection leg is terminal at Binance and
            # the position is flat, this is an exit/cancel cleanup case, not a
            # reason to recreate that leg from the old plan. Confirm flat again
            # to avoid acting on the brief positionRisk lag after entry fill.
            try:
                algo_history = executor.futures_algo_order_history(keys, symbol)
                terminal_ids = {
                    str(item.get("algoId") or "")
                    for item in (algo_history or []) if isinstance(item, dict)
                    and str(item.get("algoStatus") or item.get("status") or "").upper()
                        in {"FINISHED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"}
                }
                has_terminal_recorded_leg = bool(
                    terminal_ids.intersection(str(x) for x in recorded_algo_ids if x not in (None, ""))
                )
                still_flat = (executor.futures_position_qty(keys, symbol, direction) <= 0
                              and executor.has_open_futures_position(keys, symbol) is False)
            except Exception:
                has_terminal_recorded_leg = False
                still_flat = False
            if has_terminal_recorded_leg and still_flat:
                cleanup = _cleanup_futures_plan_algos(
                    keys, symbol, plan_id, recorded_algo_ids)
                if cleanup.get("confirmed"):
                    resolved = resolve_futures_flat_close(
                        user_id, signal_id, symbol, direction, keys,
                        entry_order_id=entry_oid, plan_id=plan_id,
                        algo_ids=recorded_algo_ids)
                    _mark_signal_closed(
                        signal_id,
                        resolved.get("reason") or "RECOVERY_POSITION_FLAT",
                        resolved.get("close_price"))
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "flat_terminal_leg_cleaned",
                                      "canceled": cleanup.get("canceled", [])})
                else:
                    _set_status("recovery_required", order_status="closing",
                                close_reason="PROTECTION_CLEANUP")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "flat_terminal_cleanup_pending",
                                      "remaining": cleanup.get("remaining")})
                continue
        if position_amt == 0 and entry_executed <= 0:
            _set_status("closed", order_status="closed", entry_margin=0)
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "no_position_marked_closed"})
            continue

        from execution.executor import _market_filters
        flt = _market_filters(base, api_key, secret, symbol, spot=False)
        abs_qty = entry_executed if entry_executed > 0 else abs(position_amt)
        if abs_qty <= 0:
            _set_status("closed", order_status="closed", entry_margin=0)
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "entry_filled_but_no_quantity"})
            continue
        # TP1/SL1 and TP2/SL2 use the same per-tranche quantities. The stored
        # `sl` is already buffer-adjusted before this recovery path is reached.
        plan_share = float(plan_tp1_share if plan_tp1_share is not None else session_share)
        qty_tp1, qty_tp2 = executor.split_tp_qty(abs_qty, flt["step"], tp1_share=plan_share) if tp2 is not None \
            else (abs_qty, 0.0)
        recovered_fills = {}
        try:
            # Once any algo IDs are persisted, never blindly submit the whole
            # protection set again: one of those legs may already have filled.
            # The per-leg REST reconciler below repairs only confirmed user
            # cancellations and leaves completed legs terminal.
            persisted_algo_ids = [str(x) for x in (tp_oid, tp2_oid, sl_oid, sl2_oid)
                                  if x not in (None, "")]
            # A restart can find a ledger that still points at protection the
            # user canceled manually in Binance GUI.  Do not treat stale IDs
            # as proof that protection is alive: only when both REST endpoints
            # agree that every persisted leg is CANCELED/EXPIRED/REJECTED do
            # we clear the stale IDs and recreate the complete four-leg set.
            if persisted_algo_ids:
                try:
                    open_algos = executor.open_futures_algo_orders(keys, symbol)
                    history = executor.futures_algo_order_history(keys, symbol)
                    active_ids = {
                        str(item.get("algoId")) for item in (open_algos or [])
                        if isinstance(item, dict) and item.get("algoId") is not None
                    } if open_algos is not None else set()
                    canceled_ids = {
                        str(item.get("algoId")) for item in (history or [])
                        if isinstance(item, dict)
                        and item.get("algoId") is not None
                        and str(item.get("algoStatus") or item.get("status") or "").upper()
                            in {"CANCELED", "EXPIRED", "REJECTED"}
                    } if history is not None else set()
                    if (open_algos is not None and history is not None
                            and not active_ids.intersection(persisted_algo_ids)
                            and set(persisted_algo_ids).issubset(canceled_ids)):
                        tp_oid = tp2_oid = sl_oid = sl2_oid = None
                        _update_signal_fields(
                            user_id, "futures", plan_id,
                            tp_algo_id="", tp2_algo_id="", sl_algo_id="", sl2_algo_id="",
                            tp_client_algo_id="", tp2_client_algo_id="",
                            sl_client_algo_id="", sl2_client_algo_id="",
                        )
                except Exception as exc:
                    print(f"[RECOVERY] không xác minh được protection plan={plan_id}: {exc}",
                          flush=True)
            if any(x not in (None, "") for x in (tp_oid, tp2_oid, sl_oid, sl2_oid)):
                protection = {
                    "tp_algo_id": tp_oid, "tp2_algo_id": tp2_oid,
                    "sl_algo_id": sl_oid, "sl2_algo_id": sl2_oid,
                    "sl1_qty": qty_tp1 if tp2 is not None else abs_qty,
                    "sl2_qty": qty_tp2 if tp2 is not None else 0.0,
                }
                created_any = False
            else:
                # The process may have died after Binance accepted all protection
                # POSTs but before SQLite stored their algo IDs. Recover by the
                # pre-persisted client IDs and history before considering any POST.
                open_algos = executor.open_futures_algo_orders(keys, symbol)
                history = executor.futures_algo_order_history(keys, symbol)
                coid_names = {
                    tp_coid: "tp_algo_id", tp2_coid: "tp2_algo_id",
                    sl_coid: "sl_algo_id", sl2_coid: "sl2_algo_id",
                }
                known = {}
                for item in (open_algos or []) + (history or []):
                    if not isinstance(item, dict):
                        continue
                    coid = str(item.get("clientAlgoId") or "")
                    if coid in coid_names and item.get("algoId"):
                        known[coid] = item
                if known:
                    def _known_id(coid):
                        item = known.get(coid) or {}
                        return item.get("algoId")
                    tp_oid, tp2_oid = _known_id(tp_coid), _known_id(tp2_coid)
                    sl_oid, sl2_oid = _known_id(sl_coid), _known_id(sl2_coid)
                    for coid, field in ((tp_coid, "tp1_filled"),
                                        (tp2_coid, "tp2_filled"),
                                        (sl_coid, "sl1_filled"),
                                        (sl2_coid, "sl2_filled")):
                        status_value = str((known.get(coid) or {}).get("algoStatus") or
                                           (known.get(coid) or {}).get("status") or "").upper()
                        if status_value in {"FINISHED", "FILLED"}:
                            recovered_fills[field] = 1
                    if recovered_fills.get("sl1_filled") or recovered_fills.get("sl2_filled"):
                        recovered_fills["sl_filled"] = 1
                    required_legs = []
                    if not (tp2 is not None and qty_tp2 > 0 and qty_tp1 <= 0):
                        required_legs.extend([
                            ("tp1", tp_coid, "TAKE_PROFIT_MARKET", float(tp1),
                             qty_tp1 if tp2 is not None and qty_tp2 > 0 else abs_qty),
                            ("sl1", sl_coid, "STOP_MARKET", float(sl),
                             qty_tp1 if tp2 is not None and qty_tp2 > 0 else abs_qty),
                        ])
                    if tp2 is not None and qty_tp2 > 0:
                        required_legs.extend([
                            ("tp2", tp2_coid, "TAKE_PROFIT_MARKET", float(tp2), qty_tp2),
                            ("sl2", sl2_coid, "STOP_MARKET", float(sl), qty_tp2),
                        ])
                    id_by_role = {"tp1": tp_oid, "tp2": tp2_oid,
                                  "sl1": sl_oid, "sl2": sl2_oid}
                    for role, coid, order_type, trigger, leg_qty in required_legs:
                        if id_by_role.get(role) or not coid:
                            continue
                        if coid in known:
                            continue
                        # No history row means this leg was never accepted before
                        # the process stopped; create it with its original stable ID.
                        algo_id = executor.place_futures_single_protection(
                            symbol, direction, order_type, trigger, leg_qty, keys, coid,
                        )
                        id_by_role[role] = algo_id
                    tp_oid, tp2_oid = id_by_role["tp1"], id_by_role["tp2"]
                    sl_oid, sl2_oid = id_by_role["sl1"], id_by_role["sl2"]
                    protection = {
                        "tp_algo_id": tp_oid, "tp2_algo_id": tp2_oid,
                        "sl_algo_id": sl_oid, "sl2_algo_id": sl2_oid,
                        "qty_tp1": qty_tp1 if tp2 is not None else abs_qty,
                        "qty_tp2": qty_tp2 if tp2 is not None else 0.0,
                    }
                    created_any = False
                else:
                    protection = executor.place_futures_protection(
                        symbol=symbol, direction=direction, tp1=float(tp1), sl=float(sl),
                        qty=abs_qty, keys=keys, plan_id=plan_id, tp2=tp2,
                        tp1_share=plan_share,
                    )
                    tp_oid = protection.get("tp_algo_id")
                    tp2_oid = protection.get("tp2_algo_id")
                    sl_oid = protection.get("sl_algo_id")
                    sl2_oid = protection.get("sl2_algo_id")
                    created_any = True
        except Exception as exc:
            # A filled entry without complete protection is more dangerous than
            # losing the setup. Close exactly the confirmed entry quantity.
            emergency_coid = f"{plan_id}-emg"[:36]
            try:
                emergency = executor.emergency_close_futures_quantity(
                    symbol, direction, abs_qty, keys,
                    client_order_id=emergency_coid,
                )
            except Exception as close_exc:
                # The MARKET close may have reached Binance even though the
                # response was lost. Persist "closing" and let the next recovery
                # query the deterministic emergency order before deciding
                # whether to re-protect.
                _set_status("recovery_required", order_status="closing",
                            close_reason="EMERGENCY_CLOSE_PENDING")
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "protection_failed_emergency_close_uncertain",
                                  "error": str(exc), "close_error": str(close_exc)})
                continue
            # Emergency MARKET close is a real exit order and must be included
            # in plan P/L. Previously the position was closed safely but its
            # Binance realizedPnl disappeared from Auto Scan accounting.
            emergency_order_id = (emergency.get("orderId")
                                  if isinstance(emergency, dict) else None)
            emergency_pnl = _record_futures_realized_pnl_retry(
                user_id, signal_id, symbol, emergency_order_id, keys
            )
            # Protection placement may have succeeded for only some legs before
            # raising (for example TP1 exists but TP2/SL fails).  Once the
            # confirmed quantity has been emergency-closed, those partial algos
            # become orphan orders and can later close an unrelated aggregate
            # position with the same symbol/positionSide.  Cancel them before
            # clearing the ledger; if cleanup itself fails, keep the plan in
            # recovery_required so the next recovery tick cannot lose track of
            # the live algo IDs.
            orphan_ids = [str(x) for x in (tp_oid, tp2_oid, sl_oid, sl2_oid)
                          if x not in (None, "")]
            plan_algo_coids = {f"{plan_id}-tp", f"{plan_id}-tp2",
                               f"{plan_id}-sl", f"{plan_id}-sl2"}
            try:
                open_algos = executor.open_futures_algo_orders(keys, symbol)
                if open_algos is None:
                    _set_status("recovery_required", order_status="closed",
                                close_reason="PROTECTION_CLEANUP")
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "emergency_closed_cleanup_query_failed",
                                      "error": str(exc)})
                    continue
                for algo in open_algos:
                    if not isinstance(algo, dict):
                        continue
                    coid = str(algo.get("clientAlgoId") or "")
                    algo_id = algo.get("algoId")
                    if algo_id is not None and coid in plan_algo_coids:
                        orphan_ids.append(str(algo_id))
                if orphan_ids:
                    executor.cancel_futures_algo_orders(keys, symbol, orphan_ids)
                remaining = executor.open_futures_algo_orders(keys, symbol)
            except Exception as cleanup_exc:
                _set_status("recovery_required", order_status="closed",
                            close_reason="PROTECTION_CLEANUP")
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "protection_failed_emergency_closed_cleanup_failed",
                                  "error": str(exc), "cleanup_error": str(cleanup_exc),
                                  "algo_ids": orphan_ids})
                continue
            still_open = remaining is None or any(
                isinstance(algo, dict)
                and (str(algo.get("algoId")) in orphan_ids
                     or str(algo.get("clientAlgoId") or "") in plan_algo_coids)
                for algo in (remaining or [])
            )
            if still_open:
                _set_status("recovery_required", order_status="closed",
                            close_reason="PROTECTION_CLEANUP")
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "protection_failed_emergency_closed_cleanup_unconfirmed",
                                  "error": str(exc), "algo_ids": orphan_ids})
                continue
            _set_status("closed", order_status="closed", close_reason="PROTECTION_CLEANUP",
                        tp_algo_id="", tp2_algo_id="", sl_algo_id="", sl2_algo_id="")
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "protection_failed_emergency_closed",
                              "error": str(exc), "qty": abs_qty,
                              "emergency_order_id": emergency_order_id,
                              "pnl": emergency_pnl,
                              "canceled_orphan_algo_ids": orphan_ids})
            continue

        _set_status("placed", order_status="placed", close_reason="",
                    tp_algo_id=tp_oid, tp2_algo_id=tp2_oid, sl_algo_id=sl_oid,
                    sl2_algo_id=sl2_oid,
                    tp1_qty=protection.get("qty_tp1", qty_tp1 if tp2 is not None else abs_qty),
                    tp2_qty=protection.get("qty_tp2", qty_tp2 if tp2 is not None else 0.0),
                    entry_order_id=entry_oid,
                    entry_price=(entry_avg or None),
                    entry_filled=(1 if entry_executed > 0 else None),
                    **recovered_fills)
        if entry_executed > 0:
            # Futures entry filled AND protected → queue the `entry filled` plan message.
            # Idempotent per plan (unique `signal_id:kind`), so the fast entry watcher and this
            # recovery loop can both reach it: the owner gets one message, never two.
            try:
                enqueue_plan_event_notification(
                    PLAN_EVENT_ENTRY_FILLED,
                    signal_id=int(signal_id),
                    extra={"qty": entry_executed,
                           "topup": topup_result.get("topped")},
                )
            except Exception as _ev_exc:  # noqa: BLE001 - a message never blocks protection
                print(f"[PLAN_EVENT] plan={plan_id} khong xep duoc tin entry_filled: "
                      f"{_ev_exc}", flush=True)
        if created_any:
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "recreated_protection",
                              "tp_algo_id": tp_oid, "tp2_algo_id": tp2_oid,
                              "sl_algo_id": sl_oid, "sl2_algo_id": sl2_oid})
        else:
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "protection_already_present"})

    return recovered




# ─── Owner gates before placement (A1–A4, B3, C1, C3) ─────────────────────────────────────
#
# Every gate below is SILENT for the user (D1): it prints one `[SCAN_SKIP] …` line and the
# reason goes to `auto_scan_logs` (DB) through `log_and_return`. Telegram only ever carries
# plans that passed every gate.
#
# The last wallet read of `_autoscan_balance_preflight` is kept here for B3 so the post-gate
# preflight can re-check `required` against a balance the scan has JUST read (a scan cycle must
# never cost a second account read for a number it already has). Key: (user, market, symbol).
_PREFLIGHT_BALANCE: dict[tuple[int, str, str], dict] = {}


def _preflight_balance_key(user_id: int, mode: str, symbol: str) -> tuple[int, str, str]:
    return (int(user_id), str(mode or "futures").lower(), str(symbol or "").upper())


# ─── E1 — the plan's invalidation level, re-read at placement time ──────────────────────────────
# A scan calls the planner with a price it read BEFORE the model call, and the model may take many
# minutes (one measured run took 19 min). By the time the plan comes back the market can have moved
# far enough to BREAK the plan's own invalidation level — the planner's prompt already forbids
# placing such a plan ("Không đặt lệnh nếu giá đã vượt qua mức vô hiệu, TP1 hoặc SL"), but Python
# never enforced it: `current_price` was the pre-LLM snapshot and there was no second read.
#
# Measured case (plan futu-btc-5920124635-41): planner returned a SHORT with model SL 44,000 while
# the market was already 44,542. The plan was dead on arrival, yet it was placed; the 6 % buffer then
# moved the stop to 46,640 and the trade lost 94.12 USDT (−52 % of its margin).
#
# The check uses `sl_original` — the MODEL's structural invalidation level, NOT the buffered `sl`.
# Using the buffered stop would let the buffer widen the level until the check never fires.
def _plan_invalidated_at_placement(direction: str, plan: dict, live_price) -> str | None:
    """E1 — the reason the plan's invalidation level is already crossed, or ``None``.

    ``live_price`` is a tick read AT PLACEMENT TIME (not the pre-LLM snapshot). ``None`` (an
    unreadable tick) never blocks: the exchange-side stop protection still covers the position.
    """
    if live_price is None:
        return None
    try:
        price = float(live_price)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    ref = plan.get("sl_original")
    try:
        level = float(ref) if ref is not None else None
    except (TypeError, ValueError):
        level = None
    if level is None or level <= 0:
        try:
            level = float(plan.get("sl"))
        except (TypeError, ValueError):
            level = None
    if level is None or level <= 0:
        return None
    side = str(direction or "").upper()
    if side == "SHORT" and price > level:
        return (f"giá {price:g} đã vượt SL gốc {level:g} của kế hoạch "
                f"({(price - level) / level * 100:.2f}%) — luận điểm đã vô hiệu")
    if side in {"LONG", "BUY"} and price < level:
        return (f"giá {price:g} đã xuống dưới SL gốc {level:g} của kế hoạch "
                f"({(level - price) / level * 100:.2f}%) — luận điểm đã vô hiệu")
    return None


async def _live_price_at_placement(symbol: str, mode: str) -> float | None:
    """One ticker read taken just before placement (best-effort; ``None`` = unreadable)."""
    try:
        from trading.market_data import get_current_price_raw
        return await asyncio.to_thread(get_current_price_raw, symbol, mode)
    except Exception as exc:  # noqa: BLE001 — a failed read must not block a valid plan
        print(f"[PLAN_INVALIDATION] price read failed symbol={symbol} mode={mode}: "
              f"{type(exc).__name__}", flush=True)
        return None




def _evaluate_futures_plan_gates(direction: str, plan: dict, timeframe_data: dict | None = None,
                                 symbol: str = "", mode: str = "futures") -> dict:
    """Run A1–A4 + C1 + C3 on ONE futures plan using the frames the scan already loaded.

    Returns the `trading.plan_gates.evaluate_futures_plan` verdict; ``verdict["plan"]`` carries
    the widened SL (A2) when the plan passes, and ``verdict["reason"]`` is the `[SCAN_SKIP] …`
    line + DB reason when it does not.

    The 4H/1H frames come straight from ``timeframe_data`` (`FUTURES_TIMEFRAMES`) — no REST
    call is added for the buffer or the chase guard. The 1D frame the C1 LONG block needs is
    read at most once per symbol per hour (`plan_gates.load_daily_frame`, cached), and a
    failure there only disables that one block: a missing frame is not a market signal.
    """
    frames = timeframe_data or {}
    frame_1d = None
    if str(direction or "").upper() in {"LONG", "BUY"}:
        frame_1d = frames.get("1D")
        if frame_1d is None:
            frame_1d = _plan_gates.load_daily_frame(symbol, mode)
    return _plan_gates.evaluate_futures_plan(
        direction, plan, frames, symbol=symbol, frame_1d=frame_1d)




def _evaluate_spot_plan_gates(direction: str, plan: dict, timeframe_data: dict | None = None,
                              symbol: str = "", mode: str = "spot",
                              spot_mode: str | None = None) -> dict:
    """Run the SPOT gates (S1 buffer + C1 + C3) on ONE spot plan — the mirror of the futures one.

    Returns the `trading.plan_gates.evaluate_spot_plan` verdict; ``verdict["plan"]`` carries the
    widened SL (A2) when the plan passes, and ``verdict["reason"]`` is the `[SCAN_SKIP] …` line +
    DB reason when it does not.

    ``spot_mode`` is the agent's «Chế độ» ("short"/"long"). It selects which frame the SL buffer
    reads: `short` → ATR7(4H) clamped to 3–6 % (the futures formula), `long` → ATR7(1D) clamped
    to 10–20 %. Unset behaves as `short` here, matching `spot_sl_buffer_pct`'s own default.

    Same inputs as the futures call site: the frames come straight from ``timeframe_data`` (no
    REST call added) and the 1D frame the C1 LONG block needs is read at most once per symbol per
    hour (`plan_gates.load_daily_frame`, cached). Unlike futures there is **no `SL_total <= 7 %`
    rule** — spot has no liquidation — so the only skip reasons are the trend filter and the
    entry-chase guard.
    """
    frames = timeframe_data or {}
    frame_1d = None
    if str(direction or "").upper() in {"LONG", "BUY"}:
        frame_1d = frames.get("1D")
        if frame_1d is None:
            frame_1d = _plan_gates.load_daily_frame(symbol, mode)
    return _plan_gates.evaluate_spot_plan(
        direction, plan, frames, symbol=symbol, frame_1d=frame_1d, spot_mode=spot_mode)




def _futures_plan_preflight(user_id: int, mode: str, symbol: str,
                            sl_total_pct: float | None = None) -> str | None:
    """B3 — the wallet must cover `required` with the REAL `SL_total` behind it, else SKIP.

    `required = C × max(1, L × 5 %)` (B1) and the pre-placement SL guard aborts any Futures
    order whose SL sits > 4.5 % from Entry, so liquidation (≈ 4.5–4.6 % of entry price) stays
    BEYOND the stop. When the wallet cannot cover `required` the plan is
    DROPPED — the size is never reduced to fit ("70 % of the plan" is not the owner's plan).

    The numbers are the ones `_autoscan_balance_preflight` already read seconds earlier for
    this very scan (available balance, the other agents' reservations, this coin's
    `required_with_fee` demand); ``None`` means "no fresh read" → no verdict here and the
    balance guard inside `place_plan` stays the hard stop.

    The returned string is the whole report of the skip: it is printed and stored as the
    `auto_scan_logs` reason. Nothing is sent to the user (D1).
    """
    read = _PREFLIGHT_BALANCE.get(_preflight_balance_key(user_id, mode, symbol))
    if not read:
        return None
    try:
        available = float(read.get("available") or 0.0)
        others_need = float(read.get("others_need") or 0.0)
        required = float(read.get("required") or 0.0)
    except (TypeError, ValueError):
        return None
    if required <= 0:
        return None
    free_for_this = available - others_need
    if free_for_this >= required:
        return None
    sl_text = (f", SL_total={float(sl_total_pct) * 100:.2f}%"
               if sl_total_pct is not None else "")
    return (f"[SCAN_SKIP] {str(symbol).upper()} ví không đủ cho required="
            f"{required:.2f} USDT (khả dụng {available:.2f}, giữ cho agent khác "
            f"{others_need:.2f}{sl_text}) → bỏ plan, KHÔNG giảm khối lượng (B3)")


def _autoscan_manual_position_conflict(user_id: int, mode: str, symbol: str) -> str | None:
    """Detect any manual or ``user_controlled`` FUTURES position / resting order on ``symbol``.

    Owner rule (plan A) — FUTURES ONLY: a hand-opened futures position or resting manual/detached
    order shares Binance's hedge bucket with the bot's plan (one bucket per symbol/positionSide),
    so the bot's TP/SL (conditional orders without ``reduceOnly`` in hedge mode), its
    isolated-margin top-up and its entry would stack onto or close the user's own trade. Futures
    autoscan therefore skips the slot both BEFORE fetching candles/calling the Planner AND again
    immediately before placing the order.

    Spot is deliberately NOT guarded: the user and the bot may hold the same coin at the same
    time (the bot's OCO only sells the quantity it bought), so spot scans keep running.

    Returns ``None`` when the symbol is clean (bot may scan/place), or a short Vietnamese
    description of what was found.
    """
    if mode != "futures":
        return None

    from credentials.key_store import KeyError_, get_api_keys

    try:
        keys = get_api_keys(user_id)
    except KeyError_:
        return None
    if not keys:
        return None

    sym = str(symbol).upper()
    try:
        from execution import executor

        holdings = executor.futures_position_holdings(keys)
    except Exception:  # noqa: BLE001 — readability already proven by the balance preflight
        return None

    row = holdings.get(sym) or {}
    if row.get("has_position"):
        # The ledger already cleared this symbol (a live bot plan would have been caught above),
        # so any open position row here belongs to the user (manual or user_controlled).
        qty = executor.futures_position_qty(keys, sym, "LONG") + executor.futures_position_qty(
            keys, sym, "SHORT")
        return f"đang mở vị thế {abs(qty):g} {sym}".strip()

    # Also block when the user has a resting manual LIMIT/STOP order or an active `user_controlled`
    # entry/algo order waiting to fill on `sym` (`positionAmt == 0` until triggered).
    uc_plans: set[str] = set()
    uc_coids: set[str] = set()
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            uc_rows = conn.execute(
                "SELECT plan_id, entry_new_client_order_id FROM auto_scan_signals "
                "WHERE user_id=? AND mode='futures' "
                "AND (LOWER(COALESCE(intent_status,''))='user_controlled' "
                "     OR LOWER(COALESCE(order_status,''))='user_controlled')",
                (user_id,),
            ).fetchall()
        for p_id, c_id in uc_rows:
            if p_id:
                uc_plans.add(str(p_id))
                uc_coids.add(f"{p_id}-e")
            if c_id:
                uc_coids.add(str(c_id))
    except Exception:  # noqa: BLE001
        pass

    api_key, secret = keys
    try:
        open_orders = executor.signed_request(
            executor.FUTURES_API_BASE, api_key, secret, "GET", "/fapi/v1/openOrders", {"symbol": sym},
        )
    except Exception:  # noqa: BLE001
        open_orders = None
    if isinstance(open_orders, list):
        for item in open_orders:
            if not isinstance(item, dict):
                continue
            item_sym = str(item.get("symbol") or sym).upper()
            if item_sym != sym:
                continue
            coid = str(item.get("clientOrderId") or "")
            otype = str(item.get("type") or "LIMIT").upper()
            side = str(item.get("side") or "").upper()
            if not coid.startswith("futu-"):
                return f"đang có lệnh chờ thủ công ({otype} {side}) trên {sym}".strip()
            if coid in uc_coids or any(coid == p or coid.startswith(f"{p}-") for p in uc_plans):
                return f"đang có lệnh chờ user tự quản lý ({coid}) trên {sym}"

    try:
        open_algos = executor.open_futures_algo_orders(keys, sym)
    except Exception:  # noqa: BLE001
        open_algos = None
    if isinstance(open_algos, list):
        for algo in open_algos:
            if not isinstance(algo, dict):
                continue
            algo_sym = str(algo.get("symbol") or sym).upper()
            if algo_sym != sym:
                continue
            caid = str(algo.get("clientAlgoId") or "")
            atype = str(algo.get("type") or algo.get("orderType") or "ALGO").upper()
            if not caid.startswith("futu-"):
                return f"đang có lệnh điều kiện thủ công ({atype}) trên {sym}".strip()
            if any(caid == p or caid.startswith(f"{p}-") for p in uc_plans):
                return f"đang có lệnh điều kiện user tự quản lý ({caid}) trên {sym}"

    return None



def _autoscan_balance_preflight(user_id: int, mode: str, symbol: str) -> str | None:
    """Read the balance before calling the Planner for a session with auto order.

    This is only a pre-check to avoid wasting an AI call when the funds are definitely short. The
    guard inside ``place_plan`` must stay because the balance may change after the scan.
    """
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    cfg = _auto_scan_order_cfg(user_id, mode, symbol) or {}
    qty_raw = str((cfg or {}).get("qty") or "").strip()
    if not qty_raw:
        # The session has no quantity configured → skip the balance check (the order layer will abort the plan).
        return None

    # Permission is checked before the balance probe: an API key without trade
    # permission must be reported even when the local agent config is unreadable.
    try:
        preflight_keys = get_api_keys(user_id)
    except KeyError_ as exc:
        return str(exc)
    if not preflight_keys:
        return "chưa có API key"
    try:
        checked = executor.validate_api_credentials(preflight_keys, [mode])
    except Exception:
        return f"không kiểm tra được quyền giao dịch {str(mode).upper()}"
    if not checked.get(str(mode).lower(), {}).get("ok"):
        return f"chưa bật quyền giao dịch {str(mode).upper()}"
    # H13: one shared helper parses the quantity ("1,000"/"1.000"/"1 000") for every layer.
    required_usdt = _capital_parse_qty(qty_raw)
    if required_usdt <= 0:
        return f"khối lượng cấu hình '{qty_raw}' không hợp lệ"
    if required_usdt > 10000:
        return "khối lượng cấu hình vượt giới hạn 10000 USDT"

    # G11/G12: Futures missing/unreadable leverage → 20 (the app default) and
    # log it, instead of `or 1` under-counting capital (qty instead of qty×1.6). Spot is always1.
    leverage = _capital_leverage((cfg or {}).get("leverage"), mode, symbol)
    try:
        keys = get_api_keys(user_id)
    except KeyError_ as exc:
        return str(exc)
    if keys is None:
        return "chưa có API key để kiểm tra số dư"
    try:
        checked = executor.validate_api_credentials(keys, (mode,))
    except Exception:
        return f"không kiểm tra được quyền giao dịch {str(mode).upper()}"
    if not checked.get(str(mode).lower(), {}).get("ok"):
        return f"chưa bật quyền giao dịch {str(mode).upper()}"
    try:
        base = executor.FUTURES_API_BASE if mode == "futures" else executor.SPOT_API_BASE
        balance_result = executor.verify_order_balance(
            base, keys, symbol, mode,
            # R3: the commitment PLUS the taker fee, rounded up to the symbol step — the same
            # helper every other capital gate uses (`capital_needs` included).
            executor.required_with_fee(
                user_id, mode, symbol,
                executor.required_balance_usdt(required_usdt, leverage, mode),
                keys=keys),
            leverage=leverage if mode == "futures" else 1,
        )
    except executor.ExecutorError as exc:
        return str(exc)
    except Exception as exc:
        return f"không kiểm tra được số dư: {exc}"
    # Subtract the commitment of the OTHER agents in enabled sessions: 2 agents scanning
    # must not both "see enough" in the same wallet (A=140 already on → only the remainder is left for B,
    # otherwise block B and tell the user).
    try:
        session = get_auto_scan_market_settings(user_id, mode) or {}
        selected = [s.strip().upper()
                    for s in str(session.get("symbol") or "").split(",") if s.strip()]
        # An agent that already has orders is no longer counted0: only the part the exchange has NOT held eats
        # into the wallet (ToTo pending order:140 −100 held =40 must still be set aside).
        # D8/M18: a disabled agent / an agent over the admin quota spends nothing → drop it from the total.
        others = [other for other in _session_capital_symbols(user_id, mode, selected)
                  if other != str(symbol).upper()]
        others_need, _other_parts, other_invalid = capital_needs(
            user_id, mode, others, keys=keys)
        # HOLE 11: an unreadable qty of ANOTHER enabled agent is not a requirement of 0.
        # Printing and carrying on let the scan spend money that agent needs — the enable and
        # save layers BLOCK on exactly the same condition, so the preflight must fail CLOSED.
        if other_invalid:
            joined = ", ".join(other_invalid)
            print(f"[CAPITAL] {joined}: qty config unreadable -> chặn quét", flush=True)
            return (f"Không tính được vốn cho {joined} (khối lượng cấu hình không đọc được) "
                    "— tạm dừng quét để không tiêu quá số dư.")
        available = float((balance_result or {}).get("available") or 0)
        # The coin's OWN need is the invariant's `need` for it: an order/position that is
        # already live (e.g. a ``user_controlled`` plan the user is re-enabling) is money the
        # exchange already holds, so only the uncovered part competes with the other agents —
        # asking for the raw requirement again double-counted that hold (HOLE 10). A read that
        # fails here keeps the RAW requirement (the conservative direction: ask for more).
        own_symbol = str(symbol).upper()
        try:
            own_need, _own_parts, own_invalid = capital_needs(
                user_id, mode, [own_symbol], keys=keys, always_count=[own_symbol])
        except Exception as own_exc:  # noqa: BLE001 - fall back to the raw requirement
            print(f"[AUTOSCAN_PREFLIGHT] user={user_id} market={mode} symbol={symbol} "
                  f"own need unreadable: {type(own_exc).__name__}: {own_exc}", flush=True)
            own_need, own_invalid = 0.0, []
        if own_invalid or own_need <= 0:
            # R3: the same fee buffer + step round-up as `capital_needs` (one shared helper).
            own_need = executor.required_with_fee(
                user_id, mode, own_symbol,
                executor.required_balance_usdt(required_usdt, leverage, mode),
                keys=keys)
        if others_need > 0 and available - others_need < own_need:
            return (f"Số dư không đủ cho {symbol}: cần {own_need:.2f} USDT, "
                    f"đã giữ cho agent khác {others_need:.2f} USDT "
                    f"(khả dụng {available:.2f})")
        # B3: keep the numbers of THIS read so the post-gate preflight can re-check `required`
        # against the balance the scan has just seen — no second account read, and the plan is
        # DROPPED (never resized) if the wallet stopped covering it between here and placement.
        _PREFLIGHT_BALANCE[_preflight_balance_key(user_id, mode, symbol)] = {
            "available": available,
            "others_need": others_need,
            "own_need": own_need,
            "required": own_need,
        }
    except Exception as exc:
        # Fail CLOSED: without the other agents' reservations the scan could
        # spend money another agent already needs, so refuse the scan instead
        # of pretending the wallet is free.
        print(f"[AUTOSCAN_PREFLIGHT] user={user_id} market={mode} symbol={symbol} "
              f"cross-agent reservation failed: {type(exc).__name__}: {exc}", flush=True)
        return "Không kiểm tra được số dư của các agent khác, thử lại sau."
    return None



async def auto_scan_symbol_for_user(symbol: str, mode: str, user_id: int, chat_id: int, scan_slot: str | None = None) -> dict:
    """Run 1 symbol/mode for 1 user. Return {send: bool, text: str, plan_text?: str}."""
    init_prediction_db()
    init_auto_scan_db()
    binance_symbol = resolve_binance_symbol(symbol, "futures" if mode == "futures" else "spot")
    if not binance_symbol:
        return {"send": False, "reason": "empty symbol"}

    async def log_and_return(stage: str, status: str, reason: str, **kwargs) -> dict:
        plan_text = kwargs.pop("plan_text", None)
        if plan_text is not None:
            reason = f"{reason} | plan={plan_text}"
        await asyncio.to_thread(
            _record_auto_scan_log,
            user_id, chat_id, binance_symbol, mode,
            scan_slot=scan_slot, stage=stage, status=status, reason=reason, **kwargs,
        )
        result = {"send": False, "reason": reason, "stage": stage, "status": status, **kwargs}
        if plan_text is not None:
            result["plan_text"] = plan_text
        return result

    # One agent = one plan at a time. While the coin still has a live plan the
    # agent is Waiting/Watching, so no model call is made; the next cycle after
    # the plan closes (status back to Searching) resumes scanning automatically.
    if await asyncio.to_thread(_auto_scan_symbol_has_active_plan, user_id, mode, binance_symbol):
        return await log_and_return(
            "agent", "skipped",
            "Agent đang có plan mở — tạm dừng quét cho tới khi plan có kết quả cuối.",
        )
    order_cfg = await asyncio.to_thread(_auto_scan_order_cfg, user_id, mode, binance_symbol)
    agent_name = str((order_cfg or {}).get("agent") or "")
    if agent_name and await asyncio.to_thread(_auto_scan_agent_has_active_plan, user_id, mode, agent_name):
        return await log_and_return(
            "agent", "skipped",
            f"Agent {agent_name} đang có plan mở ở coin khác — cấu hình mới áp dụng sau khi plan đóng.",
        )

    # Quota is per agent: one agent's exhausted quota must not stop the others.
    quota_agent = _agent_quota_key(agent_name)
    quota_state = await asyncio.to_thread(
        get_agent_quota_state, user_id, mode, quota_agent)
    if not quota_state.get("allowed"):
        return await log_and_return(
            "quota",
            "skipped",
            f"Agent {agent_name or quota_agent} đã dùng đủ "
            f"{AUTOSCAN_AGENT_QUOTA_PER_DAY} lượt/ngày; agent này nghỉ tới 07:00 VN.",
        )

    # Always re-check balance before scanning. Otherwise a
    # deposit made after a -2019 can remain hidden behind a skipped cycle.
    balance_error = await asyncio.to_thread(
        _autoscan_balance_preflight, user_id, mode, binance_symbol,
    )
    if balance_error:
        # D1/B3 — a wallet shortfall SKIPS the slot silently: no Telegram message (the plan is
        # never resized to fit and never sent), the reason is only logged + stored in the DB.
        # `_autoscan_balance_alert_once` is deliberately NOT used for this skip any more.
        print(f"[SCAN_SKIP] user={user_id} {binance_symbol} ví không đủ: {balance_error}",
              flush=True)
        return await log_and_return(
            "balance", "skipped",
            f"[SCAN_SKIP] {binance_symbol} bỏ lượt quét trước khi gọi AI: {balance_error}. "
            "Không tốn lượt Planner, không giảm khối lượng.",
        )
    await asyncio.to_thread(
        _autoscan_balance_alert_reset, user_id, mode, binance_symbol,
    )

    # OWNER RULE (plan A): a MANUAL position on the same symbol means the bot must not touch
    # that symbol at all — the bot's TP/SL/margin share the same Binance hedge bucket, so a new
    # order would close/short the user's own position. This is checked BEFORE fetching candles
    # and BEFORE the Planner call, so a manual position costs zero model quota. The skip is
    # silent (log + DB only); the next 15-minute slot retries automatically.
    manual_position = await asyncio.to_thread(
        _autoscan_manual_position_conflict, user_id, mode, binance_symbol,
    )
    if manual_position:
        print(f"[SCAN_SKIP] user={user_id} {binance_symbol} đã có vị thế tay: {manual_position}",
              flush=True)
        return await log_and_return(
            "manual_position", "skipped",
            f"[SCAN_SKIP] {binance_symbol} bỏ lượt quét trước khi gọi AI: "
            f"đang có vị thế/lệnh thủ công ({manual_position}). "
            "Không tốn lượt Planner — bot không can thiệp vị thế tay.",
        )

    # "Chế độ" (Spot only): `short` analyses the SAME frame set Futures uses (15m/1H/4H,
    # reusing FUTURES_TIMEFRAMES + _mode_frame_roles("futures")); `long` and a missing mode
    # keep today's Spot set (1D/4H/1H). Nothing else changes — the indicators, the packet
    # builders and the prompts are the same ones.
    spot_frames = spot_roles = None
    if mode == "spot":
        from core.agent_mode import (
            normalize_spot_mode,
            spot_analysis_frames,
            spot_analysis_roles,
        )
        spot_mode = normalize_spot_mode((order_cfg or {}).get("mode"))
        spot_frames = spot_analysis_frames(spot_mode)
        spot_roles = spot_analysis_roles(spot_mode)
        if spot_frames is not None:
            print(
                f"[SCAN] spot mode={spot_mode} agent={agent_name or '-'} "
                f"frames={','.join(spot_roles or ())}",
                flush=True,
            )

    timeframe_data = await collect_timeframe_data(
        binance_symbol, mode, roles=spot_roles, frames=spot_frames)
    # Resolved against the frame set the mode asked for (Spot `short` → the Futures labels),
    # so a partial fetch names the frames that actually failed.
    missing_critical = _missing_critical_timeframes(timeframe_data, mode, spot_roles)
    if not any(df is not None and not df.empty for df in timeframe_data.values()):
        return await log_and_return("binance", "error", "no binance data")

    if missing_critical:
        return await log_and_return(
            "binance", "error", f"thiếu dữ liệu khung quan trọng: {', '.join(missing_critical)}"
        )

    # Auto Scan uses the exact same context builder as manual analysis.
    ctx = await prepare_analysis_context(
        binance_symbol,
        mode,
        user_id=user_id,
        timeframe_data=timeframe_data,
        roles=spot_roles,
    )
    system_prompt = ctx["system_prompt"]
    current_price = ctx["current_price"]
    feature_snapshot = ctx["feature_snapshot"]
    market_snapshot = ctx["market_snapshot"]
    facts = ctx.get("facts") or {}

    quota = await asyncio.to_thread(
        reserve_agent_quota_call, user_id, mode, quota_agent)
    if not quota.get("allowed"):
        return await log_and_return(
            "quota", "skipped",
            f"Agent {agent_name or quota_agent} đã dùng đủ "
            f"{AUTOSCAN_AGENT_QUOTA_PER_DAY} lượt/ngày; agent này nghỉ tới 07:00 VN.",
        )

    if mode == "futures":
        return await _auto_scan_futures(
            symbol=binance_symbol, mode=mode, user_id=user_id, chat_id=chat_id,
            scan_slot=scan_slot, ctx=ctx, timeframe_data=timeframe_data,
            system_prompt=system_prompt, current_price=current_price,
            market_snapshot=market_snapshot, feature_snapshot=feature_snapshot,
            facts=facts, log_and_return=log_and_return, agent=quota_agent,
        )

    user_prompt = ctx["user_prompt"]
    planner_input = user_prompt
    try:
        raw_output = await asyncio.to_thread(request_json_analysis, system_prompt, planner_input)
        planner_clean = (raw_output or "").strip()
    except Exception:
        # The quota slot was already reserved above; refund it so a Planner outage
        # (timeout, bad config, sustained API error) doesn't silently burn the day's quota.
        await asyncio.to_thread(refund_agent_quota_call, user_id, mode, quota_agent)
        raise
    await asyncio.to_thread(
        record_agent_scan_time, user_id, mode, quota_agent, binance_symbol,
        source="planner",
    )
    output = planner_clean
    plan = _extract_json_object(output)
    if plan is None:
        # The model call succeeded but returned garbage → no slot was used, refund it
        # (futures already refunds in the same case; missing it on spot ends the quota day early).
        await asyncio.to_thread(refund_agent_quota_call, user_id, mode, quota_agent)
        return await log_and_return("planner", "rejected", "Planner không trả JSON hợp lệ cho Spot.", final_direction="UNKNOWN")

    decision = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    if decision not in {"BUY", "NO_TRADE"}:
        await asyncio.to_thread(refund_agent_quota_call, user_id, mode, quota_agent)
        return await log_and_return("planner", "rejected", "Spot chỉ chấp nhận quyết định BUY hoặc NO_TRADE.", final_direction=decision or "UNKNOWN")
    reviewer_finished_at = None
    # S3 — the reviewer runs for Spot exactly as it does for Futures: the same helper, the same
    # `{"enabled": False, "passed": True, ...}` answer when `PLAN_REVIEWER=0`, and a REJECT that
    # still blocks placement (the plan never reaches the exchange).
    review: dict = {}
    if decision == "BUY":
        review = await _review_plan_if_enabled("spot", binance_symbol, planner_input, plan,
                                              roles=spot_roles)
        reviewer_finished_at = _reviewer_finished_at(review)
        if reviewer_finished_at is not None:
            await asyncio.to_thread(
                record_agent_scan_time, user_id, mode, quota_agent, binance_symbol,
                reviewer_finished_at, source="reviewer",
            )
        if not review["passed"]:
            # S3 — the refusal reason carries the C2 verdict + reason, exactly like futures
            # (`_review_rejection_reason`), so the SKIP is auditable in `auto_scan_logs`.
            return await log_and_return(
                "reviewer", "rejected",
                "[SCAN_SKIP] " + _review_rejection_reason(review),
                final_direction=decision,
            )
        from trading.plan_validator import validate_plan
        validation_errors = validate_plan(plan, facts)
        if validation_errors:
            log_hidden_rejection(binance_symbol, mode, plan, validation_errors, planner_clean)
            return await log_and_return(
                "guard", "rejected", "Kế hoạch không đạt điều kiện kỹ thuật nên bot không đặt lệnh.",
                final_direction=decision,
            )
    # ── S1 + S2 — the SPOT gates, BEFORE anything is placed ────────────────────────────────
    # The ATR buffer (3 × ATR14(4H)%, floor 3 %, SKIP at the 20 % ceiling), the trend filter and
    # the entry-chase guard all decide here, on the frames this scan already loaded — the SAME
    # maths as the futures gate minus the `SL_total <= 7 %` rule (spot has no liquidation). A
    # refused plan is a SKIPPED SLOT: one `[SCAN_SKIP] …` line + the DB reason, nothing placed,
    # no size reduced, no Telegram message.
    gate: dict = {}
    if decision == "BUY":
        gate = _evaluate_spot_plan_gates(
            "LONG", plan, timeframe_data=timeframe_data, symbol=binance_symbol, mode=mode,
            spot_mode=spot_mode)
        if not gate.get("ok"):
            print(gate.get("reason") or "[SCAN_SKIP] plan bị chặn", flush=True)
            return await log_and_return(
                "gate", "skipped", gate.get("reason") or "[SCAN_SKIP] plan bị chặn",
                final_direction="LONG")
        plan = gate.get("plan") or plan
    direction = "LONG" if decision == "BUY" else "NO_TRADE"
    await asyncio.to_thread(
        _save_analysis_snapshot,
        user_id=user_id, chat_id=chat_id, symbol=binance_symbol, mode=mode, source="autoscan",
        model=get_ai_model_name(),
        planner_input=planner_input, planner_output=planner_clean,
        current_price=current_price, public_output=output,
        funding_context=ctx.get("funding_context"),
        snapshot_at=reviewer_finished_at,
    )
    final_conf = plan.get("do_tin_cay")
    final_conf = int(final_conf) if final_conf is not None else None
    display = _strip_public_evidence_for_user(
        render_plan_text({**plan, "quyet_dinh": decision}, binance_symbol, "SPOT", current_price)
    )
    if direction == "NO_TRADE":
        # Do not send NO TRADE (unless the admin turns on AUTOSCAN_SPOT_SEND_NO_TRADE for debugging).
        if AUTOSCAN_SEND_NO_TRADE[mode]:
            return {
                "send": True,
                "text": display,
                "json": output,
                "prediction_id": None,
                "direction": direction,
                "confidence": final_conf,
                "final_direction": direction,
                "final_confidence": final_conf,
            }
        return await log_and_return(
            "planner", "rejected", "Planner chọn NO TRADE sau phân tích đầy đủ.",
            final_direction=direction, final_confidence=final_conf,
        )

    entry_low = _num_or_none(plan.get("entry_thap"))
    entry_high = _num_or_none(plan.get("entry_cao"))
    sl = _num_or_none(plan.get("sl"))
    tp1 = _num_or_none(plan.get("tp1"))
    tp2 = _num_or_none(plan.get("tp2"))
    # The exit ratio is no longer a user setting: the model picks the single level that takes the
    # whole position (`muc_tieu_chot`), mapped to tp1_share 1.0 (TP1) or 0.0 (TP2).
    from core.tp_labels import plan_tp1_share
    tp1_share = plan_tp1_share(plan)
    can_track = all(value is not None for value in (entry_low, entry_high, sl, tp1))
    prediction_id = None
    plan_id = await asyncio.to_thread(next_session_plan_id, user_id, mode, binance_symbol)
    plan_created_at = utc_now()
    # ── E1 — same invalidation re-check as futures (see `_plan_invalidated_at_placement`) ──────
    live_price = await _live_price_at_placement(binance_symbol, mode)
    invalid_reason = _plan_invalidated_at_placement("LONG", plan, live_price)
    if invalid_reason:
        line = f"[SCAN_SKIP] {binance_symbol} BUY {invalid_reason} → bỏ slot (E1)"
        print(line, flush=True)
        await asyncio.to_thread(
            record_plan_invalidation_skip,
            user_id, chat_id, binance_symbol, mode, "LONG",
            live_price=live_price, plan=plan, scan_slot=scan_slot,
            plan_created_at=iso(plan_created_at), reason=line,
        )
        return await log_and_return(
            "invalidation", "skipped", line, final_direction="LONG")
    # Place the order FIRST, save to the DB AFTER: if the combo cannot be placed → no prediction/signal saved, no plan sent.
    order_block, exec_info = await _auto_execute_plan(
        user_id=user_id, mode=mode, symbol=binance_symbol, direction="LONG",
        plan=plan, plan_id=plan_id, current_price=current_price,
    )
    if exec_info.get("status") == "aborted":
        await asyncio.to_thread(
            _record_auto_scan_log,
            user_id,
            chat_id,
            normalize_auto_scan_symbol(symbol, mode),
            mode,
            scan_slot=scan_slot,
            stage="execution",
            status="aborted",
            reason=exec_info.get("reason") or "Aborted before placement.",
            final_direction="LONG",
            final_confidence=final_conf,
        )
        return {
            "send": True,
            "order_status": "aborted",
            "text": _auto_scan_text_header(binance_symbol, mode) + "\n" + order_block,
            "json": output, "prediction_id": None,
            "direction": decision, "confidence": final_conf,
            "final_direction": decision, "final_confidence": final_conf,
            "reason": exec_info.get("reason"),
        }
    if can_track:
        prediction_id = await asyncio.to_thread(
            save_prediction,
            symbol=binance_symbol,
            mode=mode,
            direction="LONG",
            entry_low=entry_low,
            entry_high=entry_high,
            sl=sl,
            tp1=tp1,
            tp2=tp2,
            market_snapshot=market_snapshot,
            feature_snapshot=feature_snapshot,
            reasoning_summary=build_local_reasoning_summary(output),
            full_response=output,
            user_id=user_id,
            chat_id=chat_id,
            setup_status="TRADE",
        )
        entry_price = _entry_price("LONG", entry_low, entry_high)
        try:
            order = exec_info.get("order") or {}
            if mode == "spot" and exec_info.get("status") == "placed":
                filled = bool(order.get("filled")) or float(order.get("executed") or 0) > 0
                if filled:
                    filled_price = order.get("avg_price") or order.get("entry_price") or current_price
                    if filled_price is not None:
                        await asyncio.to_thread(mark_entry_filled, prediction_id, float(filled_price), utc_now(), mode)
            elif _price_in_entry_range(current_price, entry_low, entry_high):
                filled_price = _entry_price("LONG", entry_low, entry_high, current_price)
                if filled_price is not None:
                    await asyncio.to_thread(mark_entry_filled, prediction_id, float(filled_price), utc_now(), mode)
        except Exception:
            pass
        order_status = "placed"
        order = exec_info.get("order") or {}
        exec_symbol = binance_symbol
        used_plan_id = order.get("plan_id") or plan_id
        entry_new_coid = order.get("client_order_id") or f"{used_plan_id}-e"
        # `protected` is only true when the OCO is really attached; NO_AUTO / not filled keeps
        # a non-terminal state so REST reconciliation keeps tracking it.
        if mode == "spot":
            if order.get("protected"):
                spot_intent = "protected"
            elif order.get("entry_order_id"):
                spot_intent = "entry_accepted"
            else:
                spot_intent = "entry_submitting"
        else:
            # entry_unknown: the executor could not read the entry NOR the position, so this
            # plan must NOT be recorded as "placed"/protected — it stays in the live
            # "entry_unknown" state for the protection loop to resolve.
            spot_intent = "entry_unknown" if order.get("entry_unknown") else "placed"
        await asyncio.to_thread(
            _record_auto_scan_signal, user_id, chat_id, binance_symbol, mode, "BUY",
            final_conf, int(prediction_id), plan_id, order_status=order_status,
            entry_low=entry_low, entry_high=entry_high, sl=sl,
            sl_original=plan.get("sl_original"), tp1=tp1, tp2=tp2,
            tp1_share=tp1_share,
            signal_symbol=binance_symbol,
            exchange_symbol=exec_symbol,
            intent_status=spot_intent,
            agent=order.get("agent") or exec_info.get("agent"),
            entry_new_client_order_id=entry_new_coid,
            list_client_order_id=f"{used_plan_id}-list" if mode == "spot" else None,
            tp2_list_client_order_id=(f"{used_plan_id}-list2" if mode == "spot" and tp2 is not None else None),
            above_client_order_id=f"{used_plan_id}-tp" if mode == "spot" else None,
            below_client_order_id=f"{used_plan_id}-sl" if mode == "spot" else None,
            tp2_above_client_order_id=(f"{used_plan_id}-tp2" if mode == "spot" and tp2 is not None else None),
            tp2_below_client_order_id=(f"{used_plan_id}-sl2" if mode == "spot" and tp2 is not None else None),
            executed_qty=float(order.get("executed") or 0) if mode == "spot" and order.get("executed") else None,
            fee_qty=float(order.get("fee_qty") or 0) if mode == "spot" and order.get("fee_qty") else None,
            fee_asset=order.get("fee_asset") if mode == "spot" else None,
            sellable_qty=float(order.get("sellable_qty") or 0) if mode == "spot" and order.get("sellable_qty") else None,
        )
        # S3 — the reviewer verdict + reason land on the SAME two ledger columns the futures path
        # writes (`auto_scan_signals.reviewer_verdict` / `reviewer_reason`), so a placed spot plan
        # is as auditable as a futures one ("PASS total=45/50"). A REJECT never reaches this point:
        # it is skipped above and its verdict goes to `auto_scan_logs` via
        # `_review_rejection_reason`.
        reviewer_verdict, reviewer_reason = _review_verdict_fields(review)
        print(f"[PLAN_REVIEWER] plan={plan_id} {binance_symbol} verdict={reviewer_verdict} "
              f"reason={reviewer_reason or '-'}", flush=True)
        await asyncio.to_thread(
            _update_signal_fields, user_id, mode, plan_id,
            reviewer_verdict=reviewer_verdict, reviewer_reason=reviewer_reason,
        )
        filled = bool(order.get("filled")) or float(order.get("executed") or 0) > 0
        update_fields = {
            "entry_price": order.get("avg_price") or order.get("entry_price") or entry_price,
        }
        if filled:
            update_fields["entry_filled"] = 1
        await asyncio.to_thread(
            _update_signal_fields, user_id, mode, plan_id, **update_fields,
        )
        if exec_info.get("status") == "placed":
            order = exec_info.get("order") or {}
            await asyncio.to_thread(
                update_signal_orders, plan_id,
                prediction_id=int(prediction_id),
                user_id=user_id,
                plan_id_used=order.get("plan_id"),
                entry_order_id=order.get("entry_order_id"),
                tp_algo_id=order.get("tp_algo_id") or order.get("oco_list_id"),
                tp2_algo_id=order.get("tp2_algo_id") or order.get("tp2_oco_list_id"),
                sl_algo_id=order.get("sl_algo_id"),
                tp_client_algo_id=order.get("tp_client_algo_id"),
                tp2_client_algo_id=order.get("tp2_client_algo_id"),
                sl_client_algo_id=order.get("sl_client_algo_id"),
                qty=str(order.get("notional_usdt") or order.get("qty") or ""),
                leverage=exec_info.get("leverage") or 0,
                order_status="placed",
            )
            if not order.get("protected") and not order.get("entry_unknown"):
                # The spot GTC entry is unfilled (exactly like futures: resting until the price returns to the zone) → poll in the background
                # until it fills, then attach the OCO right away, never leaving a naked position until the 30-minute job.
                # entry_unknown (entry state unreadable) is left to the recovery loop instead.
                _spawn_background(_watch_spot_fill_and_protect(
                    user_id=user_id,
                    symbol=symbol,
                    plan_id=order.get("plan_id") or plan_id,
                    client_order_id=order.get("client_order_id") or f"{plan_id}-e",
                    sl=float(sl), tp1=float(tp1), tp2=tp2,
                    tp1_share=tp1_share,
                    prediction_id=int(prediction_id),
                    keys=None,
                ), f"spot-fill-watch-{plan_id}")

    return {
        "send": True,
        "text": display + order_block,
        "json": output,
        "prediction_id": int(prediction_id) if prediction_id is not None else None,
        "direction": decision,
        "confidence": final_conf,
        "final_direction": decision,
        "final_confidence": final_conf,
        "plan_notification": {
            "created_at": iso(plan_created_at),
            "direction": decision,
            "symbol": binance_symbol,
            "agent": exec_info.get("agent") or "",
            "mode": mode,
            "entry": entry_price,
            "sl": sl,
            "tp1": tp1,
            "tp2": tp2,
            # Style B header (`x{LEV} · {USDT} USDT`) + the TP "Không áp dụng" rule:
            # Spot has no leverage, so `format_plan_notification` drops that segment.
            "leverage": exec_info.get("leverage") or 0,
            "usdt": (exec_info.get("order") or {}).get("notional_usdt"),
            "tp1_share": tp1_share,
        },
    }



async def _auto_scan_futures(
    *, symbol: str, mode: str, user_id: int, chat_id: int, scan_slot: str | None,
    ctx: dict, timeframe_data: dict, system_prompt: str, current_price: float | None,
    market_snapshot: str | None, feature_snapshot: str | None, facts: dict,
    log_and_return, agent: str = "",
) -> dict:
    from trading.plan_validator import validate_plan
    from execution import executor

    binance_symbol = symbol
    quota_agent = _agent_quota_key(agent)
    user_prompt = ctx["user_prompt"]
    # The order-placing rules (including LIMIT resting orders) live in the shared system prompt
    # for Manual and Auto Scan → no separate flash_note needed.
    planner_input = user_prompt
    try:
        raw_output = await asyncio.to_thread(request_json_analysis, system_prompt, planner_input)
        planner_clean = (raw_output or "").strip()
    except Exception:
        await asyncio.to_thread(refund_agent_quota_call, user_id, mode, quota_agent)
        raise
    await asyncio.to_thread(
        record_agent_scan_time, user_id, mode, quota_agent, binance_symbol,
        source="planner",
    )
    plan = _extract_json_object(planner_clean)
    if plan is None:
        await asyncio.to_thread(refund_agent_quota_call, user_id, mode, quota_agent)
        return await log_and_return("planner", "rejected", "Planner không trả JSON hợp lệ.", final_direction="UNKNOWN")
    initial_direction = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    reviewer_finished_at = None
    review = await _review_plan_if_enabled(mode, binance_symbol, planner_input, plan) if initial_direction in {"LONG", "SHORT"} else {"passed": True}
    if initial_direction in {"LONG", "SHORT"}:
        reviewer_finished_at = _reviewer_finished_at(review)
        if reviewer_finished_at is not None:
            await asyncio.to_thread(
                record_agent_scan_time, user_id, mode, quota_agent, binance_symbol,
                reviewer_finished_at, source="reviewer",
            )
    if not review["passed"]:
        output = json.dumps({**plan, "quyet_dinh": initial_direction}, ensure_ascii=False)
        await asyncio.to_thread(
            _save_analysis_snapshot,
            user_id=user_id, chat_id=chat_id, symbol=binance_symbol, mode=mode, source="autoscan",
            model=get_ai_model_name(), planner_input=planner_input, planner_output=planner_clean,
            current_price=current_price, public_output=output,
            funding_context=ctx.get("funding_context"),
            snapshot_at=reviewer_finished_at,
        )
        return await log_and_return(
            "reviewer", "rejected",
            "[SCAN_SKIP] " + _review_rejection_reason(review),
            final_direction=initial_direction,
            plan_text=output,
        )
    errors = validate_plan(plan, facts)
    if errors:
        # Quota rule: every real model call (including the repair call) must reserve 1 slot.
        repair_quota = await asyncio.to_thread(
            reserve_agent_quota_call, user_id, mode, quota_agent)
        if not repair_quota.get("allowed"):
            return await log_and_return(
                "quota", "skipped",
                f"Hết quota agent ({AUTOSCAN_AGENT_QUOTA_PER_DAY} lượt/ngày) nên không gọi được lần sửa lỗi; kế hoạch bị loại.",
                final_direction="UNKNOWN")
        repair_text = (
            "Kế hoạch JSON của bạn chưa dùng được. Hãy tự rà lại toàn bộ mức giá, quan hệ giữa chúng "
            "và dữ liệu trong packet; chỉ sửa khi kế hoạch vẫn giữ đúng cấu trúc và luận điểm đã phân tích, "
            "nếu không còn vững thì đổi sang NO_TRADE.\n\n"
            "Trả lại đúng MỘT đối tượng JSON theo schema JSON mô tả trong system prompt."
        )
        try:
            repaired_raw = await asyncio.to_thread(
                request_json_analysis, system_prompt,
                planner_input + "\n\nKẾ HOẠCH TRƯỚC:\n" + planner_clean + "\n\nYÊU CẦU SỬA:\n" + repair_text)
            repaired = _extract_json_object((repaired_raw or "").strip())
        except Exception:
            # The repair call: refund the repair call's own slot, the first call's slot is kept.
            await asyncio.to_thread(refund_agent_quota_call, user_id, mode, quota_agent)
            raise
        if repaired is None:
            # The repair call reserved 1 slot but produced no result → refund that slot.
            await asyncio.to_thread(refund_agent_quota_call, user_id, mode, quota_agent)
            return await log_and_return("planner", "rejected", "Planner sửa lỗi nhưng không trả JSON hợp lệ.", final_direction="UNKNOWN")
        plan = repaired
        repaired_direction = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
        review = await _review_plan_if_enabled(mode, binance_symbol, planner_input, plan) if repaired_direction in {"LONG", "SHORT"} else {"passed": True}
        if repaired_direction in {"LONG", "SHORT"}:
            reviewer_finished_at = _reviewer_finished_at(review)
            if reviewer_finished_at is not None:
                await asyncio.to_thread(
                    record_agent_scan_time, user_id, mode, quota_agent, binance_symbol,
                    reviewer_finished_at, source="reviewer",
                )
        if not review["passed"]:
            output = json.dumps({**plan, "quyet_dinh": repaired_direction}, ensure_ascii=False)
            await asyncio.to_thread(
                _save_analysis_snapshot,
                user_id=user_id, chat_id=chat_id, symbol=binance_symbol, mode=mode, source="autoscan",
                model=get_ai_model_name(), planner_input=planner_input, planner_output=planner_clean,
                current_price=current_price, public_output=output,
                funding_context=ctx.get("funding_context"),
                snapshot_at=reviewer_finished_at,
            )
            return await log_and_return(
                "reviewer", "rejected",
                "[SCAN_SKIP] " + _review_rejection_reason(review, after_repair=True),
                final_direction=repaired_direction,
                plan_text=output,
            )
        errors = validate_plan(plan, facts)
    direction = str(plan.get("quyet_dinh") or "NO_TRADE").upper().replace(" ", "_").replace("-", "_")
    if direction not in ("LONG", "SHORT", "NO_TRADE"):
        print(f"[PLANNER_INVALID_DECISION] symbol={binance_symbol} mode={mode} quyet_dinh={plan.get('quyet_dinh')!r} -> ghi nhận như NO_TRADE", flush=True)
        direction = "NO_TRADE"
        plan = {**plan, "quyet_dinh": "NO_TRADE"}
    # ── A1–A4 + C1 + C3 — the owner gates, BEFORE anything is placed ───────────────────────
    # The ATR buffer, the `SL_total <= 7 %` budget, the trend filter and the entry-chase guard
    # all decide here, on the frames this scan already loaded. A refused plan is a SKIPPED SLOT:
    # one `[SCAN_SKIP] …` log line + the DB reason, nothing is placed, no size is reduced and
    # the user gets no message (D1).
    gate: dict = {}
    if not errors and direction in {"LONG", "SHORT"}:
        gate = _evaluate_futures_plan_gates(
            direction, plan, timeframe_data=timeframe_data, symbol=binance_symbol, mode=mode)
        if not gate.get("ok"):
            print(gate.get("reason") or "[SCAN_SKIP] plan bị chặn", flush=True)
            return await log_and_return(
                "gate", "skipped", gate.get("reason") or "[SCAN_SKIP] plan bị chặn",
                final_direction=direction)
        plan = gate.get("plan") or plan
    final_conf = plan.get("do_tin_cay")
    try:
        final_conf = int(final_conf) if final_conf is not None else None
    except Exception:
        final_conf = None
    output = json.dumps({**plan, "quyet_dinh": direction}, ensure_ascii=False)
    display = _strip_public_evidence_for_user(
        render_plan_text({**plan, "quyet_dinh": direction}, binance_symbol, "FUTURES", current_price)
    )
    await asyncio.to_thread(
        _save_analysis_snapshot,
        user_id=user_id, chat_id=chat_id, symbol=binance_symbol, mode=mode, source="autoscan",
        model=get_ai_model_name(), planner_input=planner_input, planner_output=planner_clean,
        current_price=current_price, public_output=output,
        funding_context=ctx.get("funding_context"),
        snapshot_at=reviewer_finished_at,
    )
    direction_label = direction.replace("_", " ")
    # Two states: only LONG/SHORT are sent; NO_TRADE is skipped.
    if direction == "NO_TRADE":
        if AUTOSCAN_SEND_NO_TRADE[mode]:
            return {"send": True, "text": _auto_scan_text_header(binance_symbol, mode) + display,
                    "json": output, "prediction_id": None}
        return await log_and_return(
            "planner", "rejected", "Planner chọn NO TRADE sau phân tích đầy đủ.",
            final_direction=direction, final_confidence=final_conf,
        )
    if direction not in {"LONG", "SHORT"}:
        return await log_and_return("planner", "rejected", "Planner không trả quyết định LONG/SHORT hợp lệ.", final_direction=direction, final_confidence=final_conf)
    if errors:
        log_hidden_rejection(binance_symbol, mode, {
            "direction": direction_label,
            "entry_low": plan.get("entry_thap"), "entry_high": plan.get("entry_cao"),
            "sl": plan.get("sl"), "tp1": plan.get("tp1"),
        }, errors, output)
        return await log_and_return("guard", "rejected", "guard rejected", final_direction=direction, final_confidence=final_conf)
    if any(plan.get(k) is None for k in ("entry_thap", "entry_cao", "sl", "tp1")):
        return await log_and_return("planner", "rejected", "Planner thiếu Entry/SL/TP bắt buộc", final_direction=direction, final_confidence=final_conf)
    # ── Post-LLM Python filter: skip silently when Futures SL sits > 4.5 % from Entry ─────
    # The model decides purely from chart structure; Python enforces the 4.5 % execution cap
    # afterwards so plans exceeding the liquidation-safe stop distance are silently skipped (D1).
    entry_check = _entry_price(direction, _num_or_none(plan.get("entry_thap")), _num_or_none(plan.get("entry_cao")))
    sl_check = _num_or_none(plan.get("sl"))
    if entry_check is not None and entry_check > 0 and sl_check is not None and sl_check > 0:
        sl_dist_pct = abs(float(entry_check) - float(sl_check)) / float(entry_check)
        if sl_dist_pct > executor.FUTURES_MAX_SL_DISTANCE_PCT + 1e-9:
            skip_line = (
                f"[SCAN_SKIP] {binance_symbol} {direction} khoảng cách SL cách Entry "
                f"({sl_dist_pct * 100:.2f}%) vượt ngưỡng {executor.FUTURES_MAX_SL_DISTANCE_PCT * 100:g}% "
                "→ bỏ qua không đặt lệnh"
            )
            print(skip_line, flush=True)
            return await log_and_return(
                "sl_distance", "skipped", skip_line,
                final_direction=direction, final_confidence=final_conf,
            )
    # ── B3 — the LAST money gate, with the REAL SL_total behind it ────────────────────────
    # The requirement is `C × max(1, L × 5 %)` (B1) and `_auto_execute_plan` aborts any Futures
    # order with `|Entry − SL| / Entry > 4.5 %`, keeping liquidation beyond the stop. If the wallet cannot
    # cover `required` the PLAN IS DROPPED — never resized — and nobody is messaged (D1).
    preflight_error = _futures_plan_preflight(
        user_id, mode, binance_symbol, (gate or {}).get("sl_total_pct"))
    if preflight_error:
        print(preflight_error, flush=True)
        return await log_and_return(
            "preflight", "skipped", preflight_error,
            final_direction=direction, final_confidence=final_conf)
    plan_id = await asyncio.to_thread(next_session_plan_id, user_id, mode, binance_symbol)
    plan_created_at = utc_now()
    # ── E1 — re-read the price and drop the plan if its own invalidation level is crossed ──────
    # `current_price` was sampled BEFORE the planner call; the model can take many minutes, so the
    # live market may already be past `sl_original`. Placing then is what the planner's prompt
    # forbids, and it is how plan futu-btc-5920124635-41 lost 94.12 USDT.
    live_price = await _live_price_at_placement(binance_symbol, mode)
    invalid_reason = _plan_invalidated_at_placement(direction, plan, live_price)
    if invalid_reason:
        line = f"[SCAN_SKIP] {binance_symbol} {direction} {invalid_reason} → bỏ slot (E1)"
        print(line, flush=True)
        await asyncio.to_thread(
            record_plan_invalidation_skip,
            user_id, chat_id, binance_symbol, mode, direction,
            live_price=live_price, plan=plan, scan_slot=scan_slot,
            plan_created_at=iso(plan_created_at), reason=line,
        )
        return await log_and_return(
            "invalidation", "skipped", line,
            final_direction=direction, final_confidence=final_conf)
    # Re-check manual position / resting manual order right after the LLM finishes so a trade the
    # user opened on Binance DURING the Planner/Reviewer call is never stacked onto.
    manual_at_place = await asyncio.to_thread(
        _autoscan_manual_position_conflict, user_id, mode, binance_symbol,
    )
    if manual_at_place:
        race_line = (
            f"[SCAN_SKIP] {binance_symbol} {direction} phát hiện vị thế/lệnh thủ công mở trong lúc "
            f"AI phân tích ({manual_at_place}) → bỏ qua không đặt chồng lên lệnh tay"
        )
        print(race_line, flush=True)
        return await log_and_return(
            "manual_position", "skipped", race_line,
            final_direction=direction, final_confidence=final_conf,
        )
    # Place the order FIRST, save to the DB AFTER: if the combo cannot be placed → no prediction/signal saved, no plan sent.
    order_block, exec_info = await _auto_execute_plan(
        user_id=user_id, mode=mode, symbol=binance_symbol, direction=direction,
        plan=plan, plan_id=plan_id, current_price=current_price,
    )
    if exec_info.get("manual_conflict"):
        race_line = (
            f"[SCAN_SKIP] {binance_symbol} {direction} phát hiện vị thế/lệnh thủ công ngay trước "
            f"khi gửi lệnh ({exec_info.get('reason')}) → bỏ qua không đặt chồng lên lệnh tay"
        )
        print(race_line, flush=True)
        return await log_and_return(
            "manual_position", "skipped", race_line,
            final_direction=direction, final_confidence=final_conf,
        )
    if exec_info.get("status") == "aborted":
        await asyncio.to_thread(
            _record_auto_scan_log,
            user_id,
            chat_id,
            normalize_auto_scan_symbol(symbol, mode),
            mode,
            scan_slot=scan_slot,
            stage="execution",
            status="aborted",
            reason=exec_info.get("reason") or "Aborted before placement.",
            final_direction=direction,
            final_confidence=final_conf,
        )
        return {
            "send": True,
            "order_status": "aborted",
            "text": _auto_scan_text_header(binance_symbol, mode) + "\n" + order_block,
            "json": output, "prediction_id": None,
            "direction": direction_label, "confidence": final_conf,
            "final_direction": direction, "final_confidence": final_conf,
            "reason": exec_info.get("reason"),
        }
    prediction_id = await asyncio.to_thread(
        save_prediction,
        symbol=binance_symbol, mode=mode, direction=direction_label,
        entry_low=plan.get("entry_thap"), entry_high=plan.get("entry_cao"),
        sl=plan.get("sl"), tp1=plan.get("tp1"), tp2=plan.get("tp2"),
        market_snapshot=market_snapshot, feature_snapshot=feature_snapshot,
        reasoning_summary=str(plan.get("kich_hoat") or "")[:420], full_response=output,
        user_id=user_id, chat_id=chat_id, setup_status="TRADE",
    )
    entry_price = _entry_price(direction_label, plan.get("entry_thap"), plan.get("entry_cao"))
    try:
        order = exec_info.get("order") or {}
        order_filled = bool(order.get("filled")) or float(order.get("executed") or 0) > 0
        if order_filled:
            filled_price = order.get("avg_price") or order.get("entry_price") or entry_price
            if filled_price is not None:
                await asyncio.to_thread(mark_entry_filled, prediction_id, float(filled_price), utc_now(), mode)
    except Exception:
        pass
    order_status = "placed"
    order = exec_info.get("order") or {}
    exec_symbol = binance_symbol
    # `entry_new_client_order_id` MUST be the client id of the ENTRY order (`{plan}-e`) — recovery
    # uses it to re-query the entry. The `plan_id_used` returned by the executor may have its sequence
    # number bumped on a clientOrderId collision, so prefer the coid built from that plan_id.
    used_plan_id = order.get("plan_id") or plan_id
    entry_new_coid = f"{used_plan_id}-e"
    # The exit ratio is derived from the model's own choice (`muc_tieu_chot`), not a user setting.
    from core.tp_labels import plan_tp1_share
    tp1_share = plan_tp1_share(plan)
    await asyncio.to_thread(
        _record_auto_scan_signal, user_id, chat_id, binance_symbol, mode, direction_label,
        final_conf, int(prediction_id), plan_id, order_status=order_status,
        entry_low=plan.get("entry_thap"), entry_high=plan.get("entry_cao"),
        sl=plan.get("sl"), sl_original=plan.get("sl_original"),
        tp1=plan.get("tp1"), tp2=plan.get("tp2"),
        tp1_share=tp1_share,
        signal_symbol=binance_symbol,
        exchange_symbol=exec_symbol,
        intent_status=("entry_unknown" if order.get("entry_unknown")
                       else "entry_accepted" if order.get("protection_pending") else "placed"),
        agent=order.get("agent") or exec_info.get("agent"),
        entry_new_client_order_id=entry_new_coid,
    )
    # Store the single entry price (the LIMIT order price). Recovery overwrites it
    # with the exchange's average fill price once the entry fills.
    await asyncio.to_thread(
        _update_signal_fields, user_id, mode, plan_id,
        entry_price=order.get("entry_price") or entry_price,
    )
    # C2 — persist the reviewer verdict + its reason on the ledger row and log it, so a plan
    # that got through is auditable ("PASS total=25/50") and a fail-closed reviewer error is
    # visible next to the money it committed (the REJECT cases never reach this point: they are
    # skipped above and recorded in `auto_scan_logs`).
    reviewer_verdict, reviewer_reason = _review_verdict_fields(review)
    print(f"[PLAN_REVIEWER] plan={plan_id} {binance_symbol} verdict={reviewer_verdict} "
          f"reason={reviewer_reason or '-'}", flush=True)
    await asyncio.to_thread(
        _update_signal_fields, user_id, mode, plan_id,
        reviewer_verdict=reviewer_verdict, reviewer_reason=reviewer_reason,
    )
    if exec_info.get("status") == "placed":
        order = exec_info.get("order") or {}
        await asyncio.to_thread(
            update_signal_orders, plan_id,
            prediction_id=int(prediction_id),
            user_id=user_id,
            plan_id_used=order.get("plan_id"),
            entry_order_id=order.get("entry_order_id"),
            tp_algo_id=order.get("tp_algo_id") or order.get("oco_list_id"),
            tp2_algo_id=order.get("tp2_algo_id") or order.get("tp2_oco_list_id"),
            sl_algo_id=order.get("sl_algo_id"),
            sl2_algo_id=order.get("sl2_algo_id"),
            tp_client_algo_id=order.get("tp_client_algo_id"),
            tp2_client_algo_id=order.get("tp2_client_algo_id"),
            sl_client_algo_id=order.get("sl_client_algo_id"),
            sl2_client_algo_id=order.get("sl2_client_algo_id"),
            qty=str(order.get("notional_usdt") or order.get("qty") or ""),
            leverage=exec_info.get("leverage") or 0,
            order_status="placed",
        )
        if mode == "futures" and order.get("protection_pending"):
            _spawn_background(_watch_futures_entry_and_protect(
                user_id=user_id,
                symbol=exec_symbol,
                plan_id=order.get("plan_id") or plan_id,
                entry_order_id=order.get("entry_order_id"),
                direction=direction,
            ), f"futures-entry-watch-{plan_id}")
        # Poll until the position closes, then REMOVE the still-resting TP/SL — Binance does NOT cancel them when
        # the position closes; leave them and the old SL will close the NEW position the user opens later on the same symbol.
        # entry_unknown: never let a cleanup watcher declare this plan flat — the recovery loop
        # owns the plan until the exchange confirms whether the entry filled or not.
        if not order.get("entry_unknown"):
            _spawn_background(_watch_futures_close_and_cleanup(
                user_id=user_id,
                symbol=exec_symbol,
                plan_id=order.get("plan_id") or plan_id,
                entry_order_id=order.get("entry_order_id"),
                tp_algo_id=order.get("tp_algo_id"),
                tp2_algo_id=order.get("tp2_algo_id"),
                sl_algo_id=order.get("sl_algo_id"),
                sl2_algo_id=order.get("sl2_algo_id"),
                prediction_id=int(prediction_id),
            ), f"futures-watch-{plan_id}")
    execution_note = f"\n\n{FILLED} Có thể vào lệnh theo kế hoạch trong vùng Entry." + order_block
    text = (
        _auto_scan_text_header(binance_symbol, mode)
        + display
        + execution_note
        + "\n\nBot đã tự lưu tín hiệu Auto Scan này để theo dõi."
    )
    return {
        "send": True, "text": text, "json": output, "prediction_id": int(prediction_id),
        "direction": direction_label, "confidence": final_conf,
        "final_direction": direction, "final_confidence": final_conf,
        "plan_notification": {
            "created_at": iso(plan_created_at),
            "direction": direction,
            "symbol": binance_symbol,
            "agent": exec_info.get("agent") or agent,
            "mode": mode,
            "entry": entry_price,
            "sl": plan.get("sl"),
            "tp1": plan.get("tp1"),
            "tp2": plan.get("tp2"),
            # Style B header (`x{LEV} · {USDT} USDT`) + the TP "Không áp dụng" rule
            # (`core/tp_labels.py`) — the same ratio the ledger row was written with.
            "leverage": exec_info.get("leverage") or 0,
            "usdt": order.get("notional_usdt"),
            "tp1_share": tp1_share,
        },
    }



def _repair_cancelled_futures_leg(row: dict, keys, role: str, old_algo_id: str) -> int | None:
    """Replace one explicitly CANCELED leg, using a fresh durable Binance ID."""
    import hashlib
    from execution import executor

    user_id = int(row["user_id"])
    symbol = str(row.get("exchange_symbol") or row["symbol"])
    plan_id = str(row.get("plan_id") or "plan")
    direction = str(row.get("direction") or "LONG").upper()
    has_tp2 = row.get("tp2") is not None and float(row.get("tp2") or 0) > 0
    role_data = {
        "tp1": ("tp_algo_id", "tp_client_algo_id", "TAKE_PROFIT_MARKET", row.get("tp1"), row.get("tp1_qty")),
        "tp2": ("tp2_algo_id", "tp2_client_algo_id", "TAKE_PROFIT_MARKET", row.get("tp2"), row.get("tp2_qty")),
        "sl1": ("sl_algo_id", "sl_client_algo_id", "STOP_MARKET", row.get("sl"), row.get("tp1_qty")),
        "sl2": ("sl2_algo_id", "sl2_client_algo_id", "STOP_MARKET", row.get("sl"), row.get("tp2_qty")),
    }
    spec = role_data.get(role)
    if not spec:
        return None
    id_field, client_field, order_type, trigger, qty = spec
    if role in {"tp2", "sl2"} and not has_tp2:
        return None
    # A completed paired tranche makes its sibling obsolete; never resurrect it.
    if role == "tp1" and row.get("tp1_filled"):
        return None
    if role == "sl1" and row.get("sl1_filled"):
        return None
    if role == "sl1" and row.get("tp1_filled"):
        # Legacy plans used one full-position SL; after TP1 that ID is repurposed
        # to protect the remainder. New split-leg plans have a separate SL2.
        if row.get("sl2_algo_id") or not row.get("sl_after_tp1"):
            return None
    if role in {"tp2", "sl2"} and (row.get("tp2_filled") or row.get("sl2_filled")):
        return None
    if trigger is None or float(trigger or 0) <= 0:
        return None
    try:
        qty = float(qty or 0)
    except (TypeError, ValueError):
        qty = 0.0
    if qty <= 0:
        # Upgrade legacy plans whose filled entry predates persisted tranche sizes.
        entry = executor.futures_entry_state(
            executor.FUTURES_API_BASE, keys, symbol, row.get("entry_order_id"))
        executed = float(entry.get("executed") or 0)
        if executed <= 0:
            return None
        filters = executor._market_filters(
            executor.FUTURES_API_BASE, keys[0], keys[1], symbol, spot=False)
        share = float(row.get("tp1_share") if row.get("tp1_share") is not None else 1.0)
        q1, q2 = executor.split_tp_qty(executed, filters["step"], tp1_share=share)
        if role in {"tp2", "sl2"}:
            qty = q2
        elif role == "sl1" and has_tp2 and not row.get("sl2_algo_id"):
            qty = float(row.get("tp1_qty") or executed)
        else:
            qty = q1 if has_tp2 else executed
    digest = hashlib.sha1(f"{plan_id}:{role}:{old_algo_id}".encode()).hexdigest()[:8]
    # Binance clientAlgoId is limited in length; hash the plan portion while
    # retaining role and canceled algo identity for stable retries after restart.
    client_id = f"{plan_id[:15]}-{role}-{digest}"[:36]
    algo_id = executor.place_futures_single_protection(
        symbol, direction, order_type, float(trigger), qty, keys, client_id,
    )
    _update_signal_fields(user_id, "futures", plan_id,
                          **{id_field: algo_id, client_field: client_id})
    # Repair a single protection leg: make sure the margin top-up is FULL (it failed
    # or was missing the first time) — idempotent, does nothing when already complete.
    try:
        _futures_topup_isolated_margin(user_id, keys, plan_id)
    except Exception as _tu_exc:
        print(f"[MARGIN_TOPUP] repair plan={plan_id} loi: {_tu_exc}", flush=True)
    return int(algo_id)



async def _watch_futures_entry_and_protect(
    *, user_id: int, symbol: str, plan_id: str, entry_order_id,
    direction: str,
) -> None:
    """Poll a LIMIT entry and attach protection immediately after it fills.

    This is the fast path (5s polling).  REST recovery remains the restart and
    websocket-failure safety net.  While the entry is NEW, there must be no TP/SL
    on Binance because those conditional orders are not linked to the entry.
    """
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    try:
        keys = get_api_keys(user_id)
    except KeyError_:
        return
    if keys is None:
        return

    deadline = time.time() + max(600, int(getattr(executor, "FUTURES_ENTRY_TTL_SECONDS", 86400)))
    while time.time() < deadline:
        if not _plan_is_bot_managed(user_id, "futures", plan_id):
            return
        try:
            state = await asyncio.to_thread(
                executor.futures_entry_state, executor.FUTURES_API_BASE, keys,
                symbol, entry_order_id,
            )
        except Exception:
            await asyncio.sleep(5)
            continue

        status = str(state.get("status") or "").upper()
        executed = float(state.get("executed") or 0)
        if status == "NEW" or (status == "PARTIALLY_FILLED" and executed <= 0):
            await asyncio.sleep(5)
            continue

        # PARTIALLY_FILLED already has real exposure. Recovery cancels the
        # unfilled remainder and attaches all four applicable protection legs
        # using the confirmed executed quantity immediately; do not wait for
        # the order to become terminal.
        if not await asyncio.to_thread(_plan_is_bot_managed, user_id, "futures", plan_id):
            print(f"[FUTURES_ENTRY_WATCH] {plan_id} đã chuyển user_controlled — dừng theo dõi", flush=True)
            return
        actions = await asyncio.to_thread(recover_intent_ledger, user_id, keys, "futures")
        print(f"[FUTURES_ENTRY_WATCH] {plan_id} entry={status} recovery={actions}", flush=True)
        return

    print(f"[FUTURES_ENTRY_WATCH] {plan_id} het thoi gian theo doi entry", flush=True)



async def _run_auto_scan_cycle(bot=None, force: bool = False) -> dict:
    """Run exactly one Auto Scan candle slot without overlap/catch-up handling."""
    await _send_pending_plan_close_notifications(bot)
    window = await asyncio.to_thread(maintain_auto_scan_daily_window)
    try:
        await asyncio.to_thread(ensure_agent_intent_guard)
    except Exception as exc:
        print(f"[AGENT_GUARD] cycle guard failed: {exc}", flush=True)
    if window.get("in_sleep_window") and not force:
        return {
            "users": 0, "symbols": 0, "modes": _normalize_auto_scan_modes(),
            "sent": 0, "checked": 0, "errors": 0, "skipped": True,
            "reason": f"daily sleep window {window.get('sleep_hour'):02d}:00-{window.get('wake_hour'):02d}:00 VN",
            "next_scan_at": None,
        }
    modes = _normalize_auto_scan_modes()
    # The scan interval is split per market → each market has its own slot (e.g. futures 60', spot 240').
    # It used to be 1 shared slot for both so different intervals were impossible.
    due: dict[str, dict] = {}
    skip_reason = None
    next_scan: str | None = None
    for mkt in modes:
        should_run, info = should_run_auto_scan_now(mkt)
        if force or should_run:
            due[mkt] = info
        elif skip_reason is None:
            skip_reason = info.get("skip_reason")
        nxt = info.get("next_slot")
        if nxt and (next_scan is None or nxt < next_scan):
            next_scan = nxt

    if not due:
        return {"users": 0, "symbols": 0, "modes": modes, "sent": 0, "checked": 0,
                "errors": 0, "skipped": True, "reason": skip_reason, "next_scan_at": next_scan}

    # Claim the slot RIGHT HERE (not at the end of the cycle), PER MARKET: mark it as
    # scanned before placing orders. It used to be marked at the end → if the process died midway (Railway
    # redeploy, OOM) the restart reran the same slot, `next_session_plan_id` generated a new id →
    # DUPLICATE ORDERS for the same signal. Claiming up front trades off: a failed/power-lost cycle loses
    # 1 scan round (no retry) — far safer than placing duplicate orders.
    #
    # The claim must be ATOMIC (BEGIN IMMEDIATE), not "read then write": an in-memory lock
    # only protects within 1 process, while 2 processes sharing bot.db still pass through the check-then-set door.
    for mkt in list(due):
        slot_claimed = due[mkt].get("slot") or iso(utc_now())
        if not await asyncio.to_thread(claim_auto_scan_slot, slot_claimed, mkt):
            print(f"[AUTO_SCAN] market={mkt} slot={slot_claimed} đã bị worker khác claim — bỏ qua", flush=True)
            due.pop(mkt, None)
            continue
        due[mkt]["claimed_slot"] = slot_claimed

    if not due:
        return {"users": 0, "symbols": 0, "modes": modes, "sent": 0, "checked": 0,
                "errors": 0, "skipped": True,
                "reason": "mọi slot đến hạn đã bị worker khác claim", "next_scan_at": next_scan}

    slot_by_market = {mkt: info.get("claimed_slot") for mkt, info in due.items()}
    all_users = await asyncio.to_thread(get_auto_scan_enabled_users)
    from credentials.auth import is_admin as _is_admin, is_user_whitelisted

    def _still_authorized(uid: int) -> bool:
        try:
            return bool(_is_admin(uid) or is_user_whitelisted(uid))
        except Exception:
            return False

    users = [
        u for u in all_users
        if (u.get("market") or "futures") in slot_by_market
        and _still_authorized(int(u.get("user_id") or 0))
    ]
    modes = sorted(slot_by_market)
    payload = {"users": len(users), "symbols": 0, "modes": modes, "sent": 0, "checked": 0,
               "errors": 0, "skipped": False,
               "slot": slot_by_market.get(modes[0]) if modes else None,
               "next_scan_at": next_scan}
    if not users:
        return payload
    for user in users:
        mode = user.get("market") or "futures"
        slot_for_market = slot_by_market.get(mode)
        # Never fall back to global/env symbols for an enabled user session: an
        # empty selection must scan nothing, not coins the user never chose.
        symbols = _parse_auto_scan_symbols_text(user.get("symbols"), mode)
        payload["symbols"] += len(symbols)
        # "Chế độ" is per agent while the slot is per market: when a `short` agent pushes the
        # Spot slot to 15 minutes, an agent still set to `long` keeps today's hourly cadence.
        # Its coin is still COUNTED as checked (it was reviewed in this slot), just not scanned.
        if mode == "spot" and not force and not spot_user_scan_due_in_slot(
                user.get("user_id") or 0, slot_for_market):
            payload["checked"] += len(symbols)
            continue
        if not symbols:
            continue
        for symbol in symbols:
            payload["checked"] += 1
            try:
                # Watchdog: 1 stuck symbol must not hold the whole cycle (see AUTOSCAN_*_SYMBOL_TIMEOUT_SECONDS).
                result = await asyncio.wait_for(
                    auto_scan_symbol_for_user(symbol, mode, user["user_id"], user["chat_id"], scan_slot=slot_for_market),
                    timeout=AUTOSCAN_SYMBOL_TIMEOUT_SECONDS[mode],
                )
                from credentials.auth import get_plan_notifications_enabled
                notifications_enabled = await asyncio.to_thread(
                    get_plan_notifications_enabled, int(user["user_id"]))
                plan_notification = result.get("plan_notification")
                if bot is not None and notifications_enabled and plan_notification:
                    from scheduler.miniapp_telegram import format_plan_notification, miniapp_launch_markup
                    try:
                        await bot.send_message(
                            chat_id=user["chat_id"],
                            text=format_plan_notification(plan_notification),
                            reply_markup=miniapp_launch_markup(),
                        )
                        payload["sent"] += 1
                    except Exception as exc:
                        payload["errors"] += 1
                        print(
                            f"[PLAN_NOTIFICATION_FAILED] user={user.get('user_id')} "
                            f"market={mode} symbol={symbol} error={exc}",
                            flush=True,
                        )
                # Without the Mini App URL, retain the legacy full-text signal path,
                # but honor the same per-user notification switch.
                elif (result.get("send") and result.get("order_status") != "aborted"
                      and result.get("text") and bot is not None
                      and notifications_enabled and not os.getenv("MINI_APP_URL", "").strip()):
                    send_exc = None
                    sent_ok = False
                    for send_attempt in range(3):
                        try:
                            await bot.send_message(chat_id=user["chat_id"], text=result["text"])
                            sent_ok = True
                            break
                        except Exception as exc:
                            send_exc = exc
                            if send_attempt < 2:
                                await asyncio.sleep(2.0 * (send_attempt + 1))
                    if sent_ok:
                        # A valid Auto Scan signal has already been saved into the predictions table.
                        # After the Telegram message sends successfully, also save a separate record into
                        # auto_scan_logs to cross-check the session history.
                        await asyncio.to_thread(
                            _record_auto_scan_log,
                            user.get("user_id"),
                            user.get("chat_id"),
                            normalize_auto_scan_symbol(symbol, mode),
                            mode,
                            scan_slot=slot_for_market,
                            stage="sent",
                            status="sent",
                            reason="Đã gửi tín hiệu Auto Scan và lưu đồng thời vào history cùng Auto Scan log.",
                            final_direction=result.get("final_direction") or result.get("direction"),
                            final_confidence=result.get("final_confidence") if result.get("final_confidence") is not None else result.get("confidence"),
                            prediction_id=result.get("prediction_id"),
                        )
                        payload["sent"] += 1
                    else:
                        # Telegram send failed after retries: the prediction stays in /history (so it's
                        # not lost), but the auto_scan_signals row is rolled back so the signal-history
                        # log doesn't record a signal the user never actually saw.
                        await asyncio.to_thread(_rollback_auto_scan_signal, result.get("prediction_id"))
                        payload["errors"] += 1
                        await asyncio.to_thread(
                            _record_auto_scan_log,
                            user.get("user_id"), user.get("chat_id"), normalize_auto_scan_symbol(symbol, mode), mode,
                            scan_slot=slot_for_market, stage="sent_failed", status="error",
                            reason=f"Gửi Telegram thất bại sau 3 lần thử: {str(send_exc)[:300]}",
                            prediction_id=result.get("prediction_id"),
                        )
                        print(
                            f"[AUTO_SCAN_SEND_FAILED] user={user.get('user_id')} symbol={symbol} mode={mode} "
                            f"prediction_id={result.get('prediction_id')} error={send_exc}",
                            flush=True,
                        )
            except (asyncio.TimeoutError, TimeoutError):
                payload["errors"] += 1
                market_timeout = AUTOSCAN_SYMBOL_TIMEOUT_SECONDS[mode]
                reason = (
                    f"Watchdog: quá {market_timeout}s cho symbol này → hủy chờ. "
                    "Lưu ý: nếu đúng lúc đó đang đặt lệnh thì lệnh có thể đã lên sàn — "
                    "kiểm tra ledger DB và GUI."
                )
                await asyncio.to_thread(
                    _record_auto_scan_log,
                    user.get("user_id"), user.get("chat_id"), symbol, mode,
                    scan_slot=slot_for_market, stage="timeout", status="error",
                    reason=reason,
                )
                print(
                    f"[AUTO_SCAN_TIMEOUT] user={user.get('user_id')} symbol={symbol} mode={mode} "
                    f"timeout={market_timeout}s",
                    flush=True,
                )
            except Exception as exc:
                payload["errors"] += 1
                await asyncio.to_thread(
                    _record_auto_scan_log,
                    user.get("user_id"), user.get("chat_id"), symbol, mode,
                    scan_slot=slot_for_market, stage="error", status="error", reason=str(exc)[:500],
                )
                print(f"[AUTO_SCAN] error user={user.get('user_id')} symbol={symbol} mode={mode}: {exc}", flush=True)
    # The slot was claimed at the start of the cycle — do not mark it again here. See the reason at the claim above.
    if payload["errors"]:
        print(
            f"[AUTO_SCAN] slot={payload.get('slot')} hoàn tất với {payload['errors']} lỗi "
            f"(đã gửi {payload['sent']}/{payload['checked']})",
            flush=True,
        )
    return payload



async def run_auto_scan_once(bot=None, force: bool = False) -> dict:
    """Run Auto Scan without overlap and catch up only the newest missed slot.

    A scheduler tick that arrives while another scan is active returns immediately.
    The active runner checks for a newer due candle slot after completion and may
    process exactly one newest catch-up slot. It never queues every missed slot.
    """
    if _AUTO_SCAN_RUN_LOCK.locked():
        info = _auto_scan_slot_info(market=_normalize_auto_scan_modes()[0])
        print(
            f"[AUTO_SCAN_OVERLAP_SKIP] active_run=1 latest_slot={info.get('slot')} "
            "catch_up_by_active_run=1",
            flush=True,
        )
        return {
            "users": 0,
            "symbols": 0,
            "modes": _normalize_auto_scan_modes(),
            "sent": 0,
            "checked": 0,
            "errors": 0,
            "skipped": True,
            "reason": "previous Auto Scan cycle still active; active cycle will check newest slot",
            "next_scan_at": info.get("next_slot"),
            "overlap": True,
        }

    async with _AUTO_SCAN_RUN_LOCK:
        started = utc_now()
        first = await _run_auto_scan_cycle(bot=bot, force=force)
        aggregate = dict(first)
        aggregate["catch_up_runs"] = 0

        if force or first.get("skipped"):
            aggregate["elapsed_seconds"] = round((utc_now() - started).total_seconds(), 1)
            return aggregate

        completed_slot = first.get("slot")
        # Catch-up PER market: whichever market has a newly due slot keeps running
        # (the cycle only scans that market because slots are claimed per market).
        due_infos: list[dict] = []
        fallback_next: str | None = None
        for mkt in _normalize_auto_scan_modes():
            ok, info = should_run_auto_scan_now(mkt)
            nxt = info.get("next_slot")
            if nxt and (fallback_next is None or nxt < fallback_next):
                fallback_next = nxt
            if ok:
                due_infos.append(info)
        should_catch_up = bool(due_infos)
        due_info = due_infos[0] if due_infos else {}
        if should_catch_up and due_info.get("slot") != completed_slot:
            print(
                f"[AUTO_SCAN_CATCH_UP] completed_slot={completed_slot} "
                f"latest_slot={due_info.get('slot')} skipped_intermediate_slots=1",
                flush=True,
            )
            catch = await _run_auto_scan_cycle(bot=bot, force=False)
            aggregate["catch_up_runs"] = 1
            aggregate["catch_up_slot"] = catch.get("slot")
            for key in ("users", "symbols", "sent", "checked", "errors"):
                aggregate[key] = int(aggregate.get(key, 0) or 0) + int(catch.get(key, 0) or 0)
            aggregate["next_scan_at"] = catch.get("next_scan_at") or fallback_next

        aggregate["elapsed_seconds"] = round((utc_now() - started).total_seconds(), 1)
        print(
            f"[AUTO_SCAN_RUN_COMPLETE] slot={aggregate.get('slot')} "
            f"catch_up_runs={aggregate.get('catch_up_runs', 0)} "
            f"elapsed={aggregate.get('elapsed_seconds')}s",
            flush=True,
        )
        return aggregate

_config = _sys.modules["core.analyze_config"]
_utils = _sys.modules["core.analyze_utils"]
_tasks = _sys.modules["core.analyze_tasks"]
_prompts = _sys.modules["core.analyze_prompts"]
_llm = _sys.modules["core.analyze_llm"]
_store = _sys.modules["core.analyze_store"]
_capital = _sys.modules["core.analyze_capital"]
_protection = _sys.modules["core.analyze_protection"]
_analysis = _sys.modules["core.analyze_analysis"]
_agent = _sys.modules["core.analyze_agent"]
_scan = _sys.modules["core.analyze_scan"]


# --------------------------------------------------------------------------- state
# Implementation modules that hold a binding of the names patched through this entry point.
_SPLIT_MODULES = (
    _config, _utils, _tasks, _prompts, _llm, _store, _capital,
    _protection, _analysis, _agent, _scan,
)

# Names that live in a split module but are reassigned at runtime (sleep window,
# DB-init flags). They are read through this module by other packages, so forward
# the read to the module that owns them instead of freezing a snapshot here.
_RUNTIME_STATE_OWNERS = {
    "AUTOSCAN_SLEEP_HOUR_VN": _store,
    "AUTOSCAN_WAKE_HOUR_VN": _store,
    "_prediction_db_initialized": _store,
    "_auto_scan_db_initialized": _store,
}


def __getattr__(name):
    owner = _RUNTIME_STATE_OWNERS.get(name)
    if owner is not None:
        return getattr(owner, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _AnalyzeEntryModule(_types.ModuleType):
    """Mirror assignments on this entry module into the split implementation modules.

    Callers and tests patch names on ``core.analyze`` (e.g. ``DB_PATH``, ``_ENABLE_CHECKS``
    or an Auto Scan helper). The implementation modules hold their own binding of those
    names, so a plain module attribute write would leave them reading a stale value.
    Every write is therefore propagated to each module that carries the same name.
    """

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for module in _SPLIT_MODULES:
            if name in module.__dict__:
                setattr(module, name, value)


_sys.modules[__name__].__class__ = _AnalyzeEntryModule
