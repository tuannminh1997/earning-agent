"""TP/SL buffers, spot/futures protection watchers and plan-close notifications.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import asyncio
import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from trading.autoscan import (
    _auto_scan_interval_seconds,
    get_auto_scan_market_settings,
)
from trading.engine_plan import _num_or_none
from trading.pnl import (
    _record_spot_realized_pnl_retry,
    refresh_auto_scan_futures_pnl,
)
from trading import plan_gates as _plan_gates
from trading.recovery import (
    PLAN_EVENT_ENTRY_CANCELLED,
    PLAN_EVENT_ENTRY_FILLED,
    _cleanup_futures_plan_algos,
    _fresh_plan_close_payload,
    _mark_futures_plan_closing,
    _mark_signal_closed,
    _plan_close_age_seconds,
    _plan_notifications_enabled,
    _run_intent_recovery,
    enqueue_plan_event_notification,
    mark_plan_close_notification_sent,
    mark_plan_event_notification_sent,
    pending_plan_close_notifications,
    pending_plan_event_notifications,
    update_plan_close_notification_payload,
    update_signal_orders,
)
from core.analyze_config import DB_PATH
from core.analyze_utils import (
    iso,
    utc_now,
)
from core.analyze_store import (
    _plan_is_bot_managed,
    init_auto_scan_db,
)




def _futures_sl_buffer_pct(atr_pct: float | None = None) -> float:
    """A1/A4 — the Futures SL buffer: `3 × ATR14(4H)%`, floor 3 %, unreadable ATR → 4 %.

    The buffer used to be a step function of the entry→TP2 distance (3 % under 1.2 %, 6 %
    above). The owner replaced it with a volatility-scaled buffer (see
    `trading/plan_gates.py`): a stop must sit a few average 4H ranges away from the level the
    model read as invalidation, not a fixed percentage of the target distance.

    ``atr_pct`` is `ATR14(4H)%` (`atr_14 / close × 100`) computed from the frames the scan
    already loaded. ``None`` = unreadable → :data:`plan_gates.SL_BUFFER_ATR_FALLBACK_PCT`
    (4 %), and the caller still has to pass the A3 `SL_total <= 7 %` check.
    """
    return _plan_gates.sl_buffer_pct(atr_pct)




def _futures_atr14_pct(timeframe_data: dict | None) -> float | None:
    """`ATR7(4H)%` (the 28-hour ATR the SL buffer is built from) of the frames already loaded."""
    return _plan_gates.atr_pct_of((timeframe_data or {}).get("4H"), _plan_gates.SL_ATR_PERIOD)




def _apply_futures_sl_buffer(plan: dict | None, atr_pct: float | None = None) -> dict:
    """A2 — widen the Futures SL by the dynamic buffer; TP1/TP2 and everything else untouched.

    `SL_final = model_SL ∓ buffer` (LONG: minus, SHORT: plus) — the widening direction only,
    so the stop is never tightened. The model's own value is preserved in
    `plan["sl_original"]`. The full A1–A4 decision (including the SKIP when the buffer or the
    resulting `SL_total` is too wide) lives in `trading.plan_gates.evaluate_futures_plan`;
    this helper is the "only widen the SL" primitive used by the manual analysis path and as
    the SL step inside that decision.
    """
    plan = dict(plan or {})
    direction = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    sl = _num_or_none(plan.get("sl"))
    if sl is None:
        return plan
    plan["sl_original"] = sl
    plan["sl"] = _plan_gates.apply_sl_buffer(sl, direction, _futures_sl_buffer_pct(atr_pct))
    return plan




def _spot_sl_buffer_pct(atr_pct: float | None = None, mode: str | None = None) -> float:
    """S1 — the Spot SL buffer, per «Chế độ»:

    * ``short``/unset — `clamp(ATR7(4H)%, 3 %, 6 %)`, unreadable → 4 %;
    * ``long`` — `clamp(ATR7(1D)%, 10 %, 20 %)`, unreadable → 10 %.

    Nothing skips a spot plan for volatility any more, and there is no liquidation on spot, so
    the futures A1 skip / 7 % `SL_total` rules do NOT apply here either.
    """
    return _plan_gates.spot_sl_buffer_pct(atr_pct, mode)




def _reviewer_finished_at(review: dict) -> datetime | None:
    return utc_now() if review.get("enabled") else None




def _apply_spot_sl_buffer(plan: dict | None, atr_pct: float | None = None,
                          mode: str | None = None) -> dict:
    """S1/A2 — widen the Spot SL by the mode's clamped ATR7; only ever wider.

    `SL_final = model_SL × (1 − buffer)` for a BUY — the widening direction only, so the stop is
    never tightened; the model's own value is kept in `plan["sl_original"]`. TP1/TP2 and every
    other key are untouched.

    ``atr_pct`` is the ATR7 of the frame that matches ``mode`` (`4H` for short, `1D` for long);
    ``None`` = unreadable → that mode's fallback (4 % short / 10 % long). The full spot decision
    (C1, C3) lives in `trading.plan_gates.evaluate_spot_plan`; this helper is the "only widen the
    SL" primitive used by the manual / Predictions paths.
    """
    plan = dict(plan or {})
    decision = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    sl = _num_or_none(plan.get("sl"))
    if sl is not None and decision in ("BUY", "LONG"):
        plan["sl_original"] = sl
        plan["sl"] = _plan_gates.apply_sl_buffer(sl, "BUY", _spot_sl_buffer_pct(atr_pct, mode))
    return plan




PLAN_CLOSE_DEADLINE_SECONDS = max(
    30, int(os.getenv("PLAN_CLOSE_DEADLINE_SECONDS", "240") or "240"))




_SPOT_SAFETY_LOCK = threading.Lock()




def _serialized_spot_safety(fn):
    """Prevent the fast loop and the 30-minute job from racing spot OCO work."""
    def wrapper(*args, **kwargs):
        if not _SPOT_SAFETY_LOCK.acquire(blocking=False):
            return {"users": 0, "candidates": 0,
                    "skipped": "spot safety already running"}
        try:
            return fn(*args, **kwargs)
        finally:
            _SPOT_SAFETY_LOCK.release()
    return wrapper




@_serialized_spot_safety
def ensure_spot_protection(user_id: int | None = None) -> dict:
    """Attach TP/SL (OCO) to a spot order that filled but has no TP/SL ON THE EXCHANGE.

    Spot cannot attach TP/SL BEFORE the market BUY fills (no coin to sell yet) — unlike futures
    so a separate check step is needed. This safety net handles 2 things:
    - protect the position as soon as the fill is detected (even if the bot restarts right after the market BUY);
    - survive restarts: if the in-process watcher task dies this job still attaches the OCO.

    Important: ASK THE EXCHANGE (spot_pending_state) rather than trusting the tp_algo_id column in the DB —
    the watcher may die right after the market BUY or the OCO request may time out...
    → the DB says "protected" while the exchange has nothing = a naked position.
    Without this step you get a naked position (bought with no TP/SL) — exactly the bug we have had.
    """
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    init_auto_scan_db()
    # Recovery-only compatibility for DB rows written before per-agent sizing
    # was persisted. New plans always carry their agent's own value.
    raw_session_share = (get_auto_scan_market_settings(user_id, "spot") or {}).get("tp1_share")
    session_share = float(raw_session_share if raw_session_share is not None else 0.8)
    sql = (
        "SELECT id, user_id, symbol, exchange_symbol, plan_id, entry_order_id, "
        "entry_new_client_order_id, sl, tp1, tp2, tp1_share, tp_algo_id, "
        "tp2_algo_id, list_client_order_id, tp2_list_client_order_id "
        "FROM auto_scan_signals "
        "WHERE mode='spot' AND COALESCE(order_status,'') IN ('placed','send_failed') "
        "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' "
        "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'"
    )
    params: list = []
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    protected = waiting = failed = settled = 0
    key_cache: dict[int, tuple[str, str] | None] = {}
    for row in rows:
        uid = int(row["user_id"])
        if uid not in key_cache:
            try:
                key_cache[uid] = get_api_keys(uid)
            except KeyError_:
                key_cache[uid] = None
        keys = key_cache[uid]
        if keys is None:
            failed += 1
            continue
        sl, tp1, tp2 = row.get("sl"), row.get("tp1"), row.get("tp2")
        tp1_share = float(row.get("tp1_share") if row.get("tp1_share") is not None else session_share)
        plan_id = row.get("plan_id")
        # Exchange calls must use exchange_symbol (demo spot may differ from the analysis symbol).
        symbol = row.get("exchange_symbol") or row.get("symbol")
        if not sl or not tp1 or not plan_id or not symbol:
            failed += 1
            continue
        if not _plan_is_bot_managed(uid, "spot", str(plan_id)):
            continue

        base = executor.SPOT_API_BASE
        api_key, secret = keys
        entry_coid = row.get("entry_new_client_order_id") or f"{plan_id}-e"
        order_plan_id = entry_coid.rsplit("-", 1)[0] if entry_coid.endswith("-e") else plan_id
        try:
            state = executor.spot_order_state(base, keys, symbol, entry_coid)
        except Exception as exc:
            print(f"[SPOT_PROTECT] khong doc duoc lenh {plan_id}: {exc}", flush=True)
            failed += 1
            continue

        if not _plan_is_bot_managed(uid, "spot", str(plan_id)):
            continue

        status, executed = state.get("status"), float(state.get("executed") or 0)
        if status in ("CANCELED", "EXPIRED", "REJECTED") and executed <= 0:
            # User canceled the unfilled Spot entry: close the ledger immediately
            # so the agent can return to searching and the next slot may scan.
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE auto_scan_signals SET order_status='canceled', "
                    "intent_status='canceled', entry_margin=0, close_reason='ENTRY_CANCELED', "
                    "updated_at=? WHERE id=? AND COALESCE(entry_filled,0)=0 "
                    "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
                    "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled'",
                    (iso(utc_now()), row["id"]),
                )
                conn.commit()
            continue
        if executed <= 0:
            waiting += 1
            continue  # van chua khop -> cho lan sau
        if status in ("NEW", "PARTIALLY_FILLED"):
            cancel_res = executor.cancel_spot_entry_remainder(keys, symbol, state.get("order_id"))
            if not cancel_res.get("confirmed"):
                failed += 1
                continue
            status = str(cancel_res.get("status") or status).upper()
            executed = float(cancel_res.get("executed") or executed)
            if executed <= 0:
                waiting += 1
                continue

        # Da khop → hoi TREN SAN xem TP/SL con ton tai khong.
        protection = executor.spot_protection_state(
            base, keys, symbol, order_plan_id,
            # The plan closes 100% of the position at ONE level (`muc_tieu_chot`):
            # tp1_share = 1 → only OCO-A (TP1 + SL1) exists; tp1_share = 0 → only OCO-B
            # (TP2 + SL2). Expecting the other leg would look "missing" and rebuild it,
            # splitting the position the model deliberately chose to exit in one go.
            expect_tp1=(tp2 is None or tp1_share > 0),
            expect_tp2=(tp2 is not None and tp1_share < 1),
        )
        pending = executor.spot_pending_state(base, api_key, secret, symbol, order_plan_id)
        if protection.get("unknown"):
            waiting += 1
            continue
        if protection.get("filled"):
            if pending.get("alive"):
                if pending.get("list_id"):
                    id_column = "tp2_algo_id" if pending.get("leg") == "tp2" else "tp_algo_id"
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            f"UPDATE auto_scan_signals SET {id_column}=?, intent_status='protected' WHERE id=?",
                            (str(pending["list_id"]), row["id"]))
                        conn.commit()
                protected += 1
                _queue_entry_filled_notification(signal_id=row["id"], qty=executed)
                continue
            filled_legs = protection.get("filled") or []
            filled_leg = (pending.get("filled_leg")
                          or protection.get("filled_leg")
                          or (filled_legs[-1] if filled_legs else None))
            reason = ("SL" if filled_leg in {"sl", "sl1", "sl2"}
                      else "TP2" if filled_leg == "tp2"
                      else "TP1" if filled_leg in {"tp", "tp1"} else "UNKNOWN")
            exit_oid = pending.get("filled_order_id") or protection.get("filled_order_id")
            filled_price = (pending.get("filled_price")
                            if pending.get("filled_price") is not None
                            else protection.get("filled_price"))
            if exit_oid in (None, "") and filled_leg in {"sl", "sl1", "sl2", "tp", "tp1", "tp2"}:
                coid_suffix = {
                    "sl2": "-sl2", "sl1": "-sl", "sl": "-sl",
                    "tp2": "-tp2", "tp1": "-tp", "tp": "-tp",
                }[str(filled_leg)]
                try:
                    order_info = executor.signed_request(
                        base, api_key, secret, "GET", "/api/v3/order",
                        {"symbol": symbol, "origClientOrderId": f"{order_plan_id}{coid_suffix}"})
                    if isinstance(order_info, dict):
                        exit_oid = order_info.get("orderId")
                        if filled_price is None:
                            f_qty = float(order_info.get("executedQty") or 0)
                            f_quote = float(order_info.get("cummulativeQuoteQty") or 0)
                            if f_qty > 0 and f_quote > 0:
                                filled_price = f_quote / f_qty
                            else:
                                filled_price = float(
                                    order_info.get("price") or order_info.get("stopPrice") or 0
                                ) or None
                except Exception:
                    pass
            if exit_oid not in (None, ""):
                _record_spot_realized_pnl_retry(
                    uid, row["id"], symbol, row.get("entry_order_id"), str(exit_oid), keys)
            _mark_signal_closed(row["id"], reason, filled_price)
            settled += 1
            continue
        if protection.get("missing"):
            # Policy: any manually canceled/missing Spot protection leg is
            # rebuilt. Cancel this plan's remaining OCO lists first so the coin
            # is unlocked and the replacement uses the full position quantity.
            lists = {
                (row.get("tp_algo_id"), row.get("list_client_order_id")),
                (row.get("tp2_algo_id"), row.get("tp2_list_client_order_id")),
                (pending.get("list_id"), None),
            }
            cancel_failed = False
            for list_id, list_coid in lists:
                if not list_id and not list_coid:
                    continue
                try:
                    executor.spot_cancel_oco(
                        base, api_key, secret, symbol,
                        order_list_id=list_id, list_client_order_id=list_coid)
                except Exception as exc:
                    cancel_failed = True
                    print(f"[SPOT_PROTECT] {plan_id} khong huy duoc OCO cu: {exc}", flush=True)
                    break
            if cancel_failed:
                failed += 1
                continue
        elif pending.get("alive"):
            if pending.get("list_id"):
                id_column = "tp2_algo_id" if pending.get("leg") == "tp2" else "tp_algo_id"
                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute(
                        f"UPDATE auto_scan_signals SET {id_column}=?, intent_status='protected' WHERE id=?",
                        (str(pending["list_id"]), row["id"]))
                    conn.commit()
            protected += 1
            _queue_entry_filled_notification(signal_id=row["id"], qty=executed)
            continue

        try:
            oco = executor.attach_spot_oco(base, keys, symbol, float(tp1), float(sl),
                                           order_plan_id, executed, tp2=tp2,
                                           tp1_share=tp1_share)
        except Exception as exc:
            if getattr(exc, "code", None) == -4164:
                availability = executor.spot_base_availability(keys, symbol)
                if (availability is not None
                        and availability["free"] < availability["min_qty"]):
                    # Protection is gone AND the coins are gone → the position was sold
                    # outside the bot (manual sell on the app / old plan's OCO filled).
                    from trading.pnl import resolve_spot_flat_close
                    resolved = resolve_spot_flat_close(
                        uid, row["id"], symbol, keys,
                        entry_order_id=row.get("entry_order_id"),
                        plan_id=order_plan_id, qty=executed)
                    _mark_signal_closed(
                        row["id"], resolved.get("reason") or "MANUAL",
                        resolved.get("close_price"))
                    settled += 1
                    continue
            print(f"[SPOT_PROTECT] {plan_id} gan OCO that bai: {exc}", flush=True)
            failed += 1
            continue
        if oco.get("already_exists"):
            protected += 1
            _queue_entry_filled_notification(signal_id=row["id"], qty=executed)
            continue

        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET tp_algo_id=?, tp2_algo_id=COALESCE(?, tp2_algo_id), "
                "list_client_order_id=COALESCE(?, list_client_order_id), "
                "tp2_list_client_order_id=COALESCE(?, tp2_list_client_order_id), "
                "intent_status='protected', order_status='placed' WHERE id=?",
                (str(oco.get("oco_list_id")) if oco.get("oco_list_id") is not None else None,
                 str(oco.get("tp2_oco_list_id"))
                 if oco.get("tp2_oco_list_id") else None,
                 oco.get("list_client_order_id") if oco.get("qty_tp1", 1) > 0 else None,
                 oco.get("tp2_list_client_order_id"),
                 row["id"]),
            )
            conn.commit()
        protected += 1
        # The entry is filled AND protected on the exchange → this is the spot emission point
        # of the `entry filled` plan message (the watcher below is the fast path, this job the
        # restart safety net; the queue's unique key makes the double call harmless).
        _queue_entry_filled_notification(signal_id=row["id"], qty=executed)
        print(
            f"[SPOT_PROTECT] {plan_id} khop {executed} {symbol} → da gan OCO "
            f"{oco.get('oco_list_id')}"
            + (f" + {oco.get('tp2_oco_list_id')}" if oco.get("tp2_oco_list_id") else ""),
            flush=True,
        )

    return {"candidates": len(rows), "protected": protected, "waiting": waiting,
            "failed": failed, "settled": settled}




async def _watch_spot_fill_and_protect(
    *, user_id: int, symbol: str, plan_id: str, client_order_id: str,
    sl: float, tp1: float, tp2: float | None, tp1_share: float,
    prediction_id: int | None,
    keys=None,
) -> None:
    """Poll in the background until the spot MARKET BUY fills, then attach the OCO right away (no waiting for the 30-minute job).

    This is only the FAST PATH: the `ensure_spot_protection` and `recover_spot_intent_ledger` jobs
    are still the safety net if this task dies (GC, crash, exception). So stopping early when the
    observation window ends is acceptable — protection is never lost for good.
    """
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    if keys is None:
        try:
            keys = get_api_keys(user_id)
        except KeyError_:
            return
    if keys is None:
        return

    base = executor.SPOT_API_BASE
    poll_seconds = max(1, int(os.getenv("SPOT_OCO_DELAY_SECONDS", "3")))
    deadline = time.time() + max(600, int(os.getenv("SPOT_FILL_TIMEOUT_SECONDS", "30")))
    while time.time() < deadline:
        if not _plan_is_bot_managed(user_id, "spot", plan_id):
            return
        try:
            state = executor.spot_order_state(base, keys, symbol, client_order_id)
        except Exception as exc:
            print(f"[SPOT_FILL_WATCH] {plan_id} khong doc duoc lenh: {exc}", flush=True)
            await asyncio.sleep(poll_seconds)
            continue

        status = state.get("status")
        executed = float(state.get("executed") or 0)
        if status in ("CANCELED", "EXPIRED", "REJECTED") and executed <= 0:
            print(f"[SPOT_FILL_WATCH] {plan_id} lenh het trang thai {status} — bỏ theo dõi",
                  flush=True)
            return
        if executed <= 0:
            # Nothing filled yet: keep polling until the deadline and NEVER cancel
            # an unfilled GTC entry from this watcher. Cancelling here ran before
            # the executed<=0 check, so a fresh LIMIT entry was killed on the very
            # first poll. Same ordering as ensure_spot_protection: only a remainder
            # with executed > 0 may be canceled.
            await asyncio.sleep(poll_seconds)
            continue
        if not await asyncio.to_thread(_plan_is_bot_managed, user_id, "spot", plan_id):
            print(f"[SPOT_FILL_WATCH] {plan_id} đã chuyển user_controlled — dừng theo dõi", flush=True)
            return
        if status in ("NEW", "PARTIALLY_FILLED"):
            cancel_res = await asyncio.to_thread(
                executor.cancel_spot_entry_remainder, keys, symbol, state.get("order_id"))
            if not cancel_res.get("confirmed"):
                print(f"[SPOT_FILL_WATCH] {plan_id} khong huy duoc phan entry con lai — job se thu lai",
                      flush=True)
                return
            status = str(cancel_res.get("status") or status).upper()
            executed = float(cancel_res.get("executed") or executed)
        if executed <= 0:
            print(f"[SPOT_FILL_WATCH] {plan_id} khong co khoi luong khop — bỏ theo dõi", flush=True)
            return
        # sellable_qty already deducts the base-asset fee — use it instead of executed so we do not sell more than the balance.
        sellable = max(float(state.get("sellable_qty") or 0), executed)
        if sellable > 0:
            try:
                oco = await asyncio.to_thread(
                    executor.attach_spot_oco, base, keys, symbol, float(tp1), float(sl),
                    plan_id, sellable, tp2=tp2, tp1_share=tp1_share,
                )
            except Exception as exc:
                # That bai roi → job ensure_spot_protection se thu lai; khong re-raise de
                # task nen khong bi chet im lang ma khong ai biet.
                print(f"[SPOT_FILL_WATCH] {plan_id} gan OCO that bai (job se thu lai): {exc}",
                      flush=True)
                return
            if prediction_id is not None:
                await asyncio.to_thread(
                    update_signal_orders, plan_id,
                    prediction_id=prediction_id, user_id=user_id,
                    tp_algo_id=oco.get("oco_list_id"),
                    tp2_algo_id=oco.get("tp2_oco_list_id"),
                    order_status="placed",
                )
            # Spot fill resolved (fast path) → queue the `entry filled` message for the owner.
            await asyncio.to_thread(
                _queue_entry_filled_notification,
                user_id=user_id, mode="spot", plan_id=plan_id, qty=sellable)
            print(
                f"[SPOT_FILL_WATCH] {plan_id} khop {sellable} {symbol} → da gan OCO "
                f"{oco.get('oco_list_id')}",
                flush=True,
            )
            return
        await asyncio.sleep(poll_seconds)
    print(f"[SPOT_FILL_WATCH] {plan_id} het thoi gian do — job se tiep tuc", flush=True)




@_serialized_spot_safety
def ensure_spot_recovery(user_id: int | None = None) -> dict:
    """REST reconciliation for spot: recover plans interrupted midway.

    Runs periodically (SPOT_RECONCILIATION_INTERVAL_SECONDS) and after a restart. It is the source of truth
    when the user stream is not on yet or has just dropped:
    - the process died after the MARKET BUY / after reading executedQty / before the OCO / after the OCO before
      ghi DB;
    - the DB has an entry but lacks the OCO IDs;
    - the WebSocket event arrived before the DB update.

    Never MARKET BUY again, never create a duplicate OCO: only create the missing protection.
    """
    from streams.spot_user_stream import ensure_spot_user_stream

    return _run_intent_recovery(user_id, "spot",
                                ('protected', 'closed', 'canceled', 'expired', 'failed',
                                 'user_controlled'),
                                ensure_spot_user_stream)




async def _watch_futures_close_and_cleanup(
    *, user_id: int, symbol: str, plan_id: str, entry_order_id,
    tp_algo_id, tp2_algo_id, sl_algo_id, prediction_id: int | None,
    sl2_algo_id=None,
    keys=None,
) -> None:
    """Background task: when a futures trade ends, remove the still-resting TP/SL.

    Binance does NOT cancel TP/SL when the position closes. Left in place, the old SL leg will close the
    NEW position the user opens afterwards on the same symbol. This task polls faster than the 30-minute job, but is only
    the fast path — `ensure_no_futures_orphan_protection` is still the safety net after a restart.
    """
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    try:
        keys = get_api_keys(user_id)
    except KeyError_:
        return
    if keys is None:
        return

    deadline = time.time() + max(600, _auto_scan_interval_seconds("futures"))
    poll_seconds = 30
    while time.time() < deadline:
        if not _plan_is_bot_managed(user_id, "futures", plan_id):
            return
        try:
            entry = executor.futures_entry_state(executor.FUTURES_API_BASE, keys,
                                                 symbol, entry_order_id)
        except executor.ExecutorError as exc:
            if exc.code == -2011:  # entry khong con → tien toi
                entry = {"status": "GONE", "executed": 0.0}
            else:
                await asyncio.sleep(poll_seconds)
                continue
        except Exception:
            await asyncio.sleep(poll_seconds)
            continue

        if entry.get("status") in ("NEW", "PARTIALLY_FILLED"):
            await asyncio.sleep(poll_seconds)
            continue

        position_open = executor.has_open_futures_position(keys, symbol)
        if position_open is not False:
            # A position remains or it cannot be read → keep protection and retry.
            await asyncio.sleep(poll_seconds)
            continue

        # Protection is deferred until entry fill, so the IDs passed when this
        # task was created may all be None. Refresh the ledger after the
        # position closes before attempting cleanup.
        with sqlite3.connect(DB_PATH) as conn:
            latest = conn.execute(
                "SELECT tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id "
                "FROM auto_scan_signals WHERE user_id=? AND mode='futures' "
                "AND plan_id=? ORDER BY id DESC LIMIT 1",
                (user_id, plan_id),
            ).fetchone()
        if latest:
            tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id = latest
        cleanup = _cleanup_futures_plan_algos(
            keys, symbol, plan_id, (tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id))
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT id, symbol, exchange_symbol, direction, entry_order_id, plan_id "
                "FROM auto_scan_signals WHERE plan_id=? AND user_id=? "
                "AND mode='futures' ORDER BY id DESC LIMIT 1",
                (plan_id, user_id)).fetchone()
        if row and cleanup.get("confirmed"):
            from trading.pnl import resolve_futures_flat_close
            resolved = resolve_futures_flat_close(
                int(user_id), row[0], row[2] or row[1] or symbol, row[3], keys,
                entry_order_id=row[4], plan_id=row[5] or plan_id,
                algo_ids=(tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id))
            _mark_signal_closed(
                row[0], resolved.get("reason") or "RECOVERY_POSITION_FLAT",
                resolved.get("close_price"))
        elif not cleanup.get("confirmed"):
            _mark_futures_plan_closing(user_id, plan_id, "PROTECTION_CLEANUP")
        if cleanup.get("confirmed"):
            print(f"[FUTURES_WATCH] {plan_id} giao dich da xong → huy TP/SL con treo",
                  flush=True)
        return
    print(f"[FUTURES_WATCH] {plan_id} het thoi gian do — job se tiep tuc", flush=True)




_PLAN_CLOSE_DRAIN_LOCK = threading.Lock()




async def _send_pending_plan_close_notifications(bot) -> int:
    if bot is None:
        return 0
    if not _PLAN_CLOSE_DRAIN_LOCK.acquire(blocking=False):
        return 0
    try:
        return await _drain_plan_close_notifications(bot)
    finally:
        _PLAN_CLOSE_DRAIN_LOCK.release()




async def _drain_plan_close_notifications(bot) -> int:
    from scheduler.miniapp_telegram import format_plan_close_notification, miniapp_launch_markup

    pending = await asyncio.to_thread(pending_plan_close_notifications)
    if not pending:
        return 0
    refreshed = False
    sent = 0
    for item in pending:
        try:
            payload = json.loads(item.get("payload") or "{}")
            owner_id = payload.get("user_id") or item.get("user_id")
            if not await asyncio.to_thread(_plan_notifications_enabled, int(owner_id)):
                await asyncio.to_thread(
                    mark_plan_close_notification_sent, int(item["id"]))
                continue
            if str(payload.get("mode") or "futures").lower() == "futures" and not refreshed:
                refreshed = True
                try:
                    await asyncio.to_thread(
                        refresh_auto_scan_futures_pnl, int(owner_id))
                except Exception as exc:
                    print(f"[PLAN_CLOSE_NOTIFICATION] pnl refresh failed: {exc}",
                          flush=True)
            fresh = await asyncio.to_thread(_fresh_plan_close_payload, payload)
            if fresh is None:
                await asyncio.to_thread(
                    mark_plan_close_notification_sent, int(item["id"]))
                continue
            stored_pnl = float(payload.get("pnl") or 0)
            fresh_pnl = float(fresh.get("pnl") or 0)
            past_deadline = (
                _plan_close_age_seconds(payload, item)
                >= PLAN_CLOSE_DEADLINE_SECONDS)
            if not past_deadline:
                if abs(fresh_pnl - stored_pnl) > 1e-9:
                    fresh["observed"] = False
                    await asyncio.to_thread(
                        update_plan_close_notification_payload, int(item["id"]), fresh)
                    continue
                if not payload.get("observed"):
                    fresh["observed"] = True
                    await asyncio.to_thread(
                        update_plan_close_notification_payload, int(item["id"]), fresh)
                    continue
            chat_id = item.get("chat_id") or owner_id
            await bot.send_message(
                chat_id=int(chat_id),
                text=format_plan_close_notification(fresh),
                reply_markup=miniapp_launch_markup(),
            )
        except Exception as exc:
            print(
                f"[PLAN_CLOSE_NOTIFICATION_FAILED] user={item.get('user_id')} "
                f"notification={item.get('id')} error={exc}",
                flush=True,
            )
            continue
        await asyncio.to_thread(mark_plan_close_notification_sent, int(item["id"]))
        sent += 1
    return sent


_PLAN_EVENT_DRAIN_LOCK = threading.Lock()

#: `kind:signal:reason` already reported as "cannot send this one" — logged ONCE, not per tick.
_PLAN_EVENT_SKIPPED_LOGGED: set[str] = set()


def _queue_entry_filled_notification(*, signal_id: int | None = None,
                                     user_id: int | None = None,
                                     mode: str | None = None,
                                     plan_id: str | None = None,
                                     qty: float | None = None,
                                     topup: float | None = None) -> None:
    """Queue the `entry filled` message for ONE plan (idempotent per plan).

    Called from every place that resolves a FILL: the spot fill watcher, the spot safety net
    and the futures recovery loop. The `(signal_id, kind)` unique key makes the many call
    sites harmless — the plan owner still gets exactly one message.
    """
    try:
        enqueue_plan_event_notification(
            PLAN_EVENT_ENTRY_FILLED,
            signal_id=signal_id, user_id=user_id, mode=mode, plan_id=plan_id,
            extra={"qty": qty, "topup": topup},
        )
    except Exception as exc:  # noqa: BLE001 - a message never blocks protection work
        print(f"[PLAN_EVENT] plan={plan_id or signal_id} khong xep duoc tin "
              f"entry_filled: {exc}", flush=True)


async def _send_pending_plan_event_notifications(bot) -> int:
    """Drain the entry-event queue (one lock so two ticks never double-send)."""
    if bot is None:
        return 0
    if not _PLAN_EVENT_DRAIN_LOCK.acquire(blocking=False):
        return 0
    try:
        return await _drain_plan_event_notifications(bot)
    finally:
        _PLAN_EVENT_DRAIN_LOCK.release()


async def _drain_plan_event_notifications(bot) -> int:
    """Send queued `entry_filled` / `entry_cancelled` messages, marking each one sent.

    Same contract as `_drain_plan_close_notifications`: ONE bad item (Telegram error, garbled
    payload, missing chat) must never block the rest of the queue — the loop catches per item
    and only marks a row sent after its `send_message` returned.
    """
    from scheduler.miniapp_telegram import (
        format_entry_cancelled_notification,
        format_entry_filled_notification,
        miniapp_launch_markup,
    )

    renderers = {
        PLAN_EVENT_ENTRY_FILLED: format_entry_filled_notification,
        PLAN_EVENT_ENTRY_CANCELLED: format_entry_cancelled_notification,
    }
    pending = await asyncio.to_thread(pending_plan_event_notifications)
    if not pending:
        return 0
    sent = 0
    for item in pending:
        try:
            payload = json.loads(item.get("payload") or "{}")
            owner_id = payload.get("user_id") or item.get("user_id")
            if not await asyncio.to_thread(_plan_notifications_enabled, int(owner_id)):
                await asyncio.to_thread(
                    mark_plan_event_notification_sent, int(item["id"]))
                continue
            render = renderers.get(str(item.get("kind") or ""))
            if render is None:
                await asyncio.to_thread(
                    mark_plan_event_notification_sent, int(item["id"]))
                continue
            chat_id = item.get("chat_id")
            if chat_id is None:
                chat_id = payload.get("chat_id")
            if chat_id is None:
                # Not configured (no Telegram chat for this account): say it ONCE for this
                # notification and drop it — never send it to a made-up chat id.
                reason = "no chat id"
                key = f"{item.get('kind')}:{item.get('signal_id')}:{reason}"
                if key not in _PLAN_EVENT_SKIPPED_LOGGED:
                    _PLAN_EVENT_SKIPPED_LOGGED.add(key)
                    print(f"[PLAN_EVENT_NOTIFICATION_SKIPPED] user={owner_id} "
                          f"kind={item.get('kind')} notification={item.get('id')} "
                          f"reason={reason}", flush=True)
                await asyncio.to_thread(
                    mark_plan_event_notification_sent, int(item["id"]))
                continue
            await bot.send_message(
                chat_id=int(chat_id),
                text=render(payload),
                reply_markup=miniapp_launch_markup(),
            )
        except Exception as exc:
            print(
                f"[PLAN_EVENT_NOTIFICATION_FAILED] user={item.get('user_id')} "
                f"kind={item.get('kind')} notification={item.get('id')} error={exc}",
                flush=True,
            )
            continue
        await asyncio.to_thread(mark_plan_event_notification_sent, int(item["id"]))
        sent += 1
    return sent
