"""Recovery / plan-close / signal-ledger helpers extracted from analyze.py.

Pure move: every function body is byte-identical to its previous definition in
analyze.py except for the lazy ``from analyze import ...`` lines that resolve
names which still live in (or are re-exported by) the ``analyze`` module.

Those imports are deliberately INSIDE the function bodies: tests monkeypatch
``analyze.<name>`` (e.g. DB_PATH, init_auto_scan_db, get_current_price_raw,
_cleanup_futures_plan_algos), so every lookup has to go through analyze's
namespace at call time.  Never add a module-level ``import analyze`` here.
"""

import json
import math
import sqlite3
import threading
from datetime import datetime, timezone



def recover_spot_intent_ledger(user_id: int, keys: tuple[str, str]) -> list[dict]:
    """Recover Spot plans that were interrupted (crash/timeout) mid-flow.

    Never MARKET BUY again: first query the old entry order by newClientOrderId.
    If the entry is FILLED/PARTIALLY_FILLED, recompute sellable_qty from the fills and ONLY create
    the missing OCO (looked up by listClientOrderId so no duplicate OCO is created).
    """
    from core.analyze import DB_PATH, _mark_signal_closed, _record_spot_realized_pnl_retry, get_auto_scan_market_settings, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    from execution import executor

    base, (api_key, secret) = executor.SPOT_API_BASE, keys
    recovered: list[dict] = []
    # Existing DB rows may predate the per-agent tp1_share column. This is a
    # recovery-only fallback; new order placement is strictly per-agent.
    raw_session_share = (get_auto_scan_market_settings(user_id, "spot") or {}).get("tp1_share")
    session_share = float(raw_session_share if raw_session_share is not None else 0.8)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            """
            SELECT id, plan_id, symbol, exchange_symbol, intent_status, tp1_share,
                   entry_new_client_order_id,
                   entry_order_id, list_client_order_id, tp2_list_client_order_id,
                   tp_algo_id, tp2_algo_id, above_client_order_id,
                   below_client_order_id, tp2_above_client_order_id, tp2_below_client_order_id,
                   sl, tp1, tp2
            FROM auto_scan_signals
             WHERE user_id=? AND mode='spot'
               AND LOWER(COALESCE(order_status,'')) <> 'user_controlled'
               AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'
               AND (
                 (intent_status IS NULL AND (
                     order_status IN ('placed','send_failed')
                     OR entry_order_id IS NOT NULL OR entry_new_client_order_id IS NOT NULL
                 ))
                 OR intent_status NOT IN ('protected','closed','canceled','expired','failed',
                                          'user_controlled')
                 OR (intent_status='failed' AND (
                     entry_order_id IS NOT NULL OR entry_new_client_order_id IS NOT NULL
                 ))
             )
            """,
            (user_id,),
        ).fetchall()]

    from core.analyze_store import _plan_is_user_controlled

    for row in rows:
        # Every exchange request uses exchange_symbol (spot is usually = symbol, but if the demo
        # spot uses a different symbol it is still correct; no hard-coding).
        symbol = row.get("exchange_symbol") or row.get("symbol")
        plan_id = row.get("plan_id")
        entry_coid = row.get("entry_new_client_order_id")
        if not plan_id or not symbol:
            continue
        if _plan_is_user_controlled(user_id, "spot", str(plan_id)):
            continue

        # 1. Query the old entry by newClientOrderId - do NOT buy again even if the state is unclear.
        entry_state = None
        if entry_coid:
            try:
                entry_state = executor.spot_order_state(base, keys, symbol, entry_coid)
            except executor.ExecutorError as exc:
                if exc.code in (-2011, 404):
                    # Entry does not exist -> the request never reached the exchange.
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            "UPDATE auto_scan_signals SET order_status='canceled', "
                            "entry_margin=0, intent_status='canceled', "
                            "close_reason='ENTRY_CANCELED', "
                            "updated_at=? WHERE plan_id=? AND user_id=? AND mode='spot'",
                            (iso(utc_now()), plan_id, user_id))
                        conn.commit()
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "entry_not_found_marked_canceled"})
                    continue
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_query_error", "error": str(exc)})
                continue
            except Exception as exc:
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_query_error", "error": str(exc)})
                continue
        elif row.get("entry_order_id"):
            # An old ledger/crash window may have written orderId but not
            # clientOrderId. Such a MARKET BUY must not be skipped.
            try:
                entry_state = executor.spot_order_state_by_id(
                    base, keys, symbol, row["entry_order_id"])
            except executor.ExecutorError as exc:
                if exc.code in (-2011, 404):
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            "UPDATE auto_scan_signals SET intent_status='canceled', "
                            "entry_margin=0, updated_at=? "
                            "WHERE plan_id=? AND user_id=? AND mode='spot'",
                            (iso(utc_now()), plan_id, user_id))
                        conn.commit()
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "entry_not_found_by_order_id_marked_canceled"})
                    continue
                else:
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "entry_query_error", "error": str(exc)})
                    continue
            except Exception as exc:
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "entry_query_error", "error": str(exc)})
                continue

        if entry_state is None:
            continue

        status = entry_state["status"]
        executed = float(entry_state["executed"] or 0)

        if status in ("NEW", "PARTIALLY_FILLED") and executed > 0:
            # Partially filled: cancel the remaining open part before attaching OCO to the filled part.
            cancel_res = executor.cancel_spot_entry_remainder(
                keys, symbol, entry_state.get("order_id"))
            if not cancel_res.get("confirmed"):
                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute(
                        "UPDATE auto_scan_signals SET intent_status='recovery_required', updated_at=? "
                        "WHERE plan_id=? AND user_id=? AND mode='spot'",
                        (iso(utc_now()), plan_id, user_id))
                    conn.commit()
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "partial_entry_cancel_unconfirmed"})
                continue
            status = str(cancel_res.get("status") or status).upper()
            executed = float(cancel_res.get("executed") or executed)

        if status in ("CANCELED", "EXPIRED", "REJECTED") and executed <= 0:
            # Entry is in a final state, no position -> no OCO needed.
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE auto_scan_signals SET order_status='canceled', "
                    "entry_margin=0, intent_status='canceled', "
                    "close_reason='ENTRY_CANCELED', "
                    "updated_at=? WHERE plan_id=? AND user_id=? AND mode='spot'",
                    (iso(utc_now()), plan_id, user_id))
                conn.commit()
            recovered.append({"plan_id": plan_id, "symbol": symbol, "status": status,
                              "action": "no_position_marked_canceled"})
            continue

        if status == "NEW" and executed <= 0:
            if str(row.get("intent_status") or "") in ("market_submitting", "market_unknown"):
                # Old ledger of type MARKET that is still NEW: no position, close the ledger.
                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute(
                        "UPDATE auto_scan_signals SET intent_status='canceled', "
                        "entry_margin=0, updated_at=? "
                        "WHERE plan_id=? AND user_id=? AND mode='spot'",
                        (iso(utc_now()), plan_id, user_id))
                    conn.commit()
                recovered.append({"plan_id": plan_id, "symbol": symbol, "status": status,
                                  "action": "no_position_marked_canceled"})
            else:
                # LIMIT entry still open waiting to fill -> keep the ledger active so protection attaches OCO
                # when it fills, and TTL cancels it if it expires.
                recovered.append({"plan_id": plan_id, "symbol": symbol, "status": status,
                                  "action": "waiting_entry"})
            continue

        if executed <= 0:
            # Unclear whether anything was bought -> recovery_required, do not guess.
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE auto_scan_signals SET intent_status='recovery_required', updated_at=? "
                    "WHERE plan_id=? AND user_id=? AND mode='spot'",
                    (iso(utc_now()), plan_id, user_id))
                conn.commit()
            recovered.append({"plan_id": plan_id, "symbol": symbol, "status": status,
                              "action": "marked_recovery_required"})
            continue

        # A previous protection failure may already have market-sold part/all of
        # the position (deterministic -mc/-mc2 client ids). Detect that before
        # creating another OCO or selling again.
        signal_id = int(row["id"])
        emergency_full = False
        emergency_part_q2 = False
        emergency_unknown = False
        for emergency_coid, is_full in (
            (f"{plan_id}-mc", True),
            (f"{plan_id}-mc2", False),
        ):
            try:
                em_state = executor.spot_order_state(
                    base, keys, symbol, emergency_coid)
            except executor.ExecutorError as exc:
                if exc.code in (-2011, 404):
                    continue
                emergency_unknown = True
                break
            except Exception:
                emergency_unknown = True
                break
            em_status = str(em_state.get("status") or "").upper()
            if em_status == "FILLED":
                em_order_id = em_state.get("order_id")
                if em_order_id not in (None, ""):
                    _record_spot_realized_pnl_retry(
                        user_id, signal_id, symbol, row.get("entry_order_id"),
                        str(em_order_id), keys)
                if is_full:
                    emergency_full = True
                    break
                emergency_part_q2 = True
            elif em_status in {"CANCELED", "EXPIRED", "REJECTED"}:
                continue
            else:
                # Emergency order still live/unknown: never place another.
                emergency_unknown = True
                break
        if emergency_unknown:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE auto_scan_signals SET intent_status='recovery_required', updated_at=? "
                    "WHERE plan_id=? AND user_id=? AND mode='spot'",
                    (iso(utc_now()), plan_id, user_id))
                conn.commit()
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "emergency_sell_pending_or_unknown"})
            continue
        if emergency_full:
            _mark_signal_closed(signal_id, "PROTECTION_FAILED_EMERGENCY_CLOSED")
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "emergency_close_confirmed_closed"})
            continue

        # 2. The coin was bought -> look for the existing OCO; only create the missing one.
        sellable = max(float(entry_state["sellable_qty"] or 0), executed)
        flt = executor._market_filters(base, api_key, secret, symbol, spot=True)
        sellable = executor._floor_to(sellable, flt["step"])

        tp1 = float(row["tp1"])
        sl = float(row["sl"])
        tp2 = row.get("tp2")
        row_share = row.get("tp1_share")
        plan_share = float(row_share if row_share is not None else session_share)

        existing_a = None
        if row.get("list_client_order_id"):
            existing_a = executor.spot_find_oco(base, api_key, secret, symbol,
                                                row["list_client_order_id"])
        existing_b = None
        b_list_client_id = row.get("tp2_list_client_order_id")
        if b_list_client_id:
            existing_b = executor.spot_find_oco(base, api_key, secret, symbol,
                                                b_list_client_id)

        oco_a_id = (existing_a or {}).get("orderListId") if existing_a else None
        oco_b_id = (existing_b or {}).get("orderListId") if existing_b else None
        q1, q2 = (executor.split_tp_qty(sellable, flt["step"], tp1_share=plan_share)
                  if tp2 is not None else (sellable, 0.0))
        oco_a_safe = bool(existing_a) or q1 <= 0
        oco_b_safe = bool(existing_b) or q2 <= 0 or emergency_part_q2
        oco_a_closed = False
        oco_b_closed = emergency_part_q2 or q2 <= 0

        def _record_emergency_sell(coid: str) -> bool:
            try:
                state = executor.spot_order_state(base, keys, symbol, coid)
            except Exception:
                return False
            if str(state.get("status") or "").upper() != "FILLED":
                return False
            order_id = state.get("order_id")
            if order_id not in (None, ""):
                _record_spot_realized_pnl_retry(
                    user_id, signal_id, symbol, row.get("entry_order_id"),
                    str(order_id), keys)
            return True

        # OCO-A (TP1 + SL) for the whole position or the TP1 part. tp1_share=0 -> no OCO-A.
        if q1 > 0 and not existing_a:
            try:
                posted_a = executor._post_oco(base, api_key, secret, symbol,
                                   tp_price=tp1, sl_price=sl,
                                   tp_coid=f"{plan_id}-tp", sl_coid=f"{plan_id}-sl",
                                   qty_sell=q1, flt=flt, list_coid=f"{plan_id}-list")
                oco_a_id = posted_a.get("orderListId") or posted_a.get("oco_list_id")
                oco_a_safe = True
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": "recreated_oco_a"})
            except Exception as exc:
                closed = False
                try:
                    closed = bool(executor._market_sell(base, api_key, secret, symbol, q1,
                                                        f"{plan_id}-mc1"))
                except Exception:
                    closed = False
                oco_a_safe = closed
                oco_a_closed = closed
                if closed:
                    _record_emergency_sell(f"{plan_id}-mc1")
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": ("recreate_oco_a_failed_emergency_closed"
                                             if closed else "recreate_oco_a_failed"),
                                  "error": str(exc), "qty": q1})
        # OCO-B (TP2 + SL2) for the remainder when the plan has tp2.
        if tp2 is not None and not existing_b and not emergency_part_q2:
            try:
                _, q2 = executor.split_tp_qty(sellable, flt["step"], tp1_share=plan_share)
                if q2 > 0:
                    posted_b = executor._post_oco(base, api_key, secret, symbol,
                                       tp_price=float(tp2), sl_price=sl,
                                       tp_coid=f"{plan_id}-tp2", sl_coid=f"{plan_id}-sl2",
                                       qty_sell=q2, flt=flt, list_coid=f"{plan_id}-list2")
                    oco_b_id = posted_b.get("orderListId") or posted_b.get("oco_list_id")
                    oco_b_safe = True
                    recovered.append({"plan_id": plan_id, "symbol": symbol,
                                      "action": "recreated_oco_b"})
            except Exception as exc:
                closed = False
                try:
                    closed = bool(executor._market_sell(base, api_key, secret, symbol, q2,
                                                        f"{plan_id}-mc2"))
                except Exception:
                    closed = False
                oco_b_safe = closed
                oco_b_closed = closed
                if closed:
                    _record_emergency_sell(f"{plan_id}-mc2")
                recovered.append({"plan_id": plan_id, "symbol": symbol,
                                  "action": ("recreate_oco_b_failed_emergency_closed"
                                             if closed else "recreate_oco_b_failed"),
                                  "error": str(exc), "qty": q2})

        if oco_a_closed and oco_b_closed:
            # Both halves were market-sold; no position remains.
            _mark_signal_closed(signal_id, "PROTECTION_FAILED_EMERGENCY_CLOSED")
            recovered.append({"plan_id": plan_id, "symbol": symbol,
                              "action": "both_halves_emergency_closed"})
            continue

        new_status = "protected" if (oco_a_safe and oco_b_safe) else "recovery_required"
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET intent_status=?, order_status=?, "
                "tp_algo_id=COALESCE(?, tp_algo_id), "
                "tp2_algo_id=COALESCE(?, tp2_algo_id), "
                "executed_qty=?, sellable_qty=?, updated_at=? "
                "WHERE plan_id=? AND user_id=? AND mode='spot'",
                (new_status, "placed" if new_status == "protected" else "pending",
                 str(oco_a_id) if oco_a_id else None,
                 str(oco_b_id) if oco_b_id else None,
                 executed, sellable, iso(utc_now()), plan_id, user_id))
            conn.commit()
    return recovered


def update_signal_orders(
    plan_id: str,
    *,
    prediction_id: int | None = None,
    user_id: int | None = None,
    plan_id_used: str | None = None,
    entry_order_id=None,
    tp_algo_id=None,
    tp2_algo_id=None,
    sl_algo_id=None,
    sl2_algo_id=None,
    tp_client_algo_id=None,
    tp2_client_algo_id=None,
    sl_client_algo_id=None,
    sl2_client_algo_id=None,
    qty=None,
    leverage=None,
    order_status: str = "placed",
) -> int:
    """Write orderId/algoId into the correct signal row. Returns the number of updated rows.

    NEVER update with only `WHERE plan_id=?`:
    - plan_id resets every session ('futu-eth-1'), so two users scanning the same symbol collide ->
      one user's update overwrites the orderId into the other user's row;
    - the executor may bump plan_id on a duplicate clientOrderId (futu-eth-1 -> futu-eth-2), making
      2 rows with the same user and same plan_id -> updating 1 order corrupts the other row's ledger.
    Prefer prediction_id (unique, immutable); fall back to plan_id + user_id.
    """
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    sql = """
            UPDATE auto_scan_signals
            SET plan_id=COALESCE(?, plan_id), entry_order_id=COALESCE(?, entry_order_id),
                tp_algo_id=COALESCE(?, tp_algo_id), tp2_algo_id=COALESCE(?, tp2_algo_id),
                sl_algo_id=COALESCE(?, sl_algo_id),
                sl2_algo_id=COALESCE(?, sl2_algo_id),
                tp_client_algo_id=COALESCE(?, tp_client_algo_id),
                tp2_client_algo_id=COALESCE(?, tp2_client_algo_id),
                sl_client_algo_id=COALESCE(?, sl_client_algo_id),
                sl2_client_algo_id=COALESCE(?, sl2_client_algo_id),
                qty=COALESCE(?, qty), leverage=COALESCE(?, leverage), order_status=?
            WHERE 1=1
        """
    params: list = [
        plan_id_used, str(entry_order_id) if entry_order_id is not None else None,
        str(tp_algo_id) if tp_algo_id is not None else None,
        str(tp2_algo_id) if tp2_algo_id is not None else None,
        str(sl_algo_id) if sl_algo_id is not None else None,
        str(sl2_algo_id) if sl2_algo_id is not None else None,
        str(tp_client_algo_id) if tp_client_algo_id is not None else None,
        str(tp2_client_algo_id) if tp2_client_algo_id is not None else None,
        str(sl_client_algo_id) if sl_client_algo_id is not None else None,
        str(sl2_client_algo_id) if sl2_client_algo_id is not None else None,
        str(qty) if qty is not None else None,
        int(leverage) if leverage is not None else None,
        order_status,
    ]
    if prediction_id is not None:
        sql += " AND prediction_id=?"
        params.append(prediction_id)
    else:
        sql += " AND plan_id=?"
        params.append(plan_id)
        if user_id is not None:
            sql += " AND user_id=?"
            params.append(user_id)
    sql += (
        " AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'"
        " AND LOWER(COALESCE(order_status,'')) <> 'user_controlled'"
    )
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(sql, params)
        conn.commit()
        return int(cur.rowcount or 0)


def delete_session_signals(user_id: int, market: str, keep_placed: bool = False,
                           symbol: str | None = None) -> int:
    """Clean up OLD ledger rows without a session_id (legacy) on /off*.

    Rows with a session_id are session history, used for logs and lifetime PNL -> always keep.
    keep_placed=True: keep rows whose orders were placed but could not be cancelled (missing key/network error).
    `symbol` = clean up that coin only.
    """
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    # Rows belonging to a session are the historical ledger used by the 10-session
    # report and must survive /off*.  Only legacy rows without session_id are
    # removable here.
    sql = "DELETE FROM auto_scan_signals WHERE user_id=? AND mode=? AND session_id IS NULL"
    params: list = [user_id, market]
    if symbol:
        sql += " AND UPPER(symbol)=UPPER(?)"
        params.append(symbol)
    if keep_placed:
        sql += " AND COALESCE(order_status,'') NOT IN ('placed','send_failed')"
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(sql, params)
        conn.commit()
        return int(cur.rowcount or 0)


def list_session_signals(user_id: int, market: str) -> list[dict]:
    """All orders of the session (no 5-row limit) - the data source for P/L and auditing."""
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT plan_id, symbol, direction, confidence, sent_at, qty, leverage,
                   entry_low, entry_high, sl, tp1, tp2, tp1_share,
                   entry_order_id, tp_algo_id, tp2_algo_id, sl_algo_id,
                   tp_client_algo_id, tp2_client_algo_id, sl_client_algo_id,
                   order_status, close_reason, close_price, closed_at, prediction_id
            FROM auto_scan_signals
            WHERE user_id=? AND mode=?
            ORDER BY id ASC
            """,
            (user_id, market),
        ).fetchall()
    return [dict(r) for r in rows]


def _row_value(row: sqlite3.Row, key: str):
    """`row[key]` that survives an older/partial SELECT (sqlite3.Row raises on a gap)."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def _plan_close_payload(row: sqlite3.Row, closed_at: str, reason: str,
                        price: float | None) -> dict | None:
    filled = (
        bool(row["entry_filled"])
        or (float(row["executed_qty"] or 0) > 0)
        or str(row["order_status"] or "").upper() == "FILLED"
    )
    if not filled:
        return None
    mode = str(row["mode"] or "futures").lower()
    realized = float(row["realized_pnl"] or 0)
    entry_commission = float(row["entry_commission"] or 0) if mode == "futures" else 0.0
    entry = row["entry_price"]
    if entry is None and row["entry_low"] is not None and row["entry_high"] is not None:
        entry = (float(row["entry_low"]) + float(row["entry_high"])) / 2
    return {
        "signal_id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "mode": mode,
        "closed_at": closed_at,
        "close_reason": reason,
        "pnl": realized - entry_commission,
        "direction": row["direction"],
        "symbol": str(row["symbol"] or ""),
        "agent": str(row["agent"] or ""),
        "entry": entry,
        "sl": row["sl"],
        "tp1": row["tp1"],
        "tp2": row["tp2"],
        # Style B close message: the exit price, the position value the % is measured on
        # (`qty` holds the USDT size) and the agent's TP ratio for the "Không áp dụng" rule.
        "exit": price if price is not None else _row_value(row, "close_price"),
        "usdt": _row_value(row, "qty"),
        "tp1_share": _row_value(row, "tp1_share"),
    }


def _plan_notifications_enabled(user_id: int) -> bool:
    try:
        from credentials.auth import get_plan_notifications_enabled
        return bool(get_plan_notifications_enabled(int(user_id)))
    except Exception:
        return False


def _plan_close_age_seconds(payload: dict, item: dict) -> float:
    from core.analyze import utc_now
    raw = str(payload.get("closed_at") or item.get("created_at") or "")
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (utc_now() - moment).total_seconds())


def _plan_chat_id(conn: sqlite3.Connection, user_id: int, mode: str,
                  chat_id: int | None) -> int | None:
    """The Telegram destination of a plan message: ledger row → per-market → legacy row.

    `None` means the user never bound a chat (a Mini-App-only account): the caller then logs
    once and sends nothing instead of retrying a chat that cannot exist on every tick.
    """
    if chat_id is not None:
        return int(chat_id)
    market_row = conn.execute(
        "SELECT chat_id FROM auto_scan_market_settings WHERE user_id=? AND market=?",
        (user_id, mode),
    ).fetchone()
    if market_row is not None and market_row[0] is not None:
        return int(market_row[0])
    legacy_row = conn.execute(
        "SELECT chat_id FROM auto_scan_settings WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if legacy_row is not None and legacy_row[0] is not None:
        return int(legacy_row[0])
    return None


def _enqueue_plan_close_notification(conn: sqlite3.Connection, row: sqlite3.Row,
                                     closed_at: str, reason: str,
                                     price: float | None) -> None:
    from core.analyze import _plan_close_payload, _plan_notifications_enabled
    payload = _plan_close_payload(row, closed_at, reason, price)
    if payload is None:
        return
    if not _plan_notifications_enabled(payload["user_id"]):
        return
    mode = payload["mode"]
    resolved = _plan_chat_id(conn, payload["user_id"], mode, row["chat_id"])
    # The close queue has always fallen back to the Telegram user id (a private DM has the
    # same id); keep that behaviour byte-identical for rows written before a chat was bound.
    chat_id = int(resolved if resolved is not None else payload["user_id"])
    conn.execute(
        """INSERT OR IGNORE INTO plan_close_notifications
               (user_id, chat_id, signal_id, payload, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (payload["user_id"], chat_id, payload["signal_id"],
         json.dumps(payload, ensure_ascii=False), closed_at),
    )


# ─── plan EVENTS (entry filled / entry cancelled): the same queue pattern as the close ───
#: The entry of a plan filled (the position is open and its TP/SL is attached).
PLAN_EVENT_ENTRY_FILLED = "entry_filled"
#: The resting entry was cancelled because price hit a TP before it filled.
PLAN_EVENT_ENTRY_CANCELLED = "entry_cancelled"

#: `(user_id, kind, reason)` already reported "cannot notify this plan" — printed ONCE so a
#: 60 s drain cannot flood the log with the same unconfigured user.
_PLAN_EVENT_SKIP_LOGGED: set[tuple[int, str, str]] = set()


def _log_plan_event_skip_once(user_id: int, kind: str, reason: str) -> None:
    key = (int(user_id or 0), str(kind or ""), str(reason or ""))
    if key in _PLAN_EVENT_SKIP_LOGGED:
        return
    _PLAN_EVENT_SKIP_LOGGED.add(key)
    print(
        f"[PLAN_EVENT_NOTIFICATION_SKIPPED] user={key[0]} kind={key[1]} reason={key[2]}",
        flush=True,
    )


def _plan_event_row(conn: sqlite3.Connection, *, signal_id: int | None,
                    user_id: int | None, mode: str | None,
                    plan_id: str | None) -> sqlite3.Row | None:
    """The ledger row of the plan an event belongs to (by signal id, else by plan id)."""
    columns = ("id, user_id, chat_id, mode, symbol, agent, direction, entry_price, "
               "entry_low, entry_high, sl, tp1, tp2, tp1_share, qty, leverage, executed_qty")
    if signal_id is not None:
        return conn.execute(
            f"SELECT {columns} FROM auto_scan_signals WHERE id=?", (int(signal_id),)
        ).fetchone()
    if plan_id is None:
        return None
    sql = f"SELECT {columns} FROM auto_scan_signals WHERE plan_id=?"
    params: list = [str(plan_id)]
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(int(user_id))
    if mode:
        sql += " AND mode=?"
        params.append(str(mode).lower())
    sql += " ORDER BY id DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def _plan_event_payload(row: sqlite3.Row, kind: str, occurred_at: str,
                        extra: dict | None) -> dict | None:
    """Build ONE event message payload — the same field names the close payload uses.

    `usdt` (the ledger's `qty` = position value in USDT), `tp1_share`, `leverage` and `mode`
    are what the style-B header and the TP "Không áp dụng" rule read; an unknown kind is not
    a message this queue knows how to send, so it returns None.
    """
    try:
        signal_id = int(row["id"])
        user_id = int(row["user_id"])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    extra = dict(extra or {})
    mode = str(_row_value(row, "mode") or "futures").lower()
    entry = _row_value(row, "entry_price")
    entry_low = _row_value(row, "entry_low")
    entry_high = _row_value(row, "entry_high")
    if entry is None and entry_low is not None and entry_high is not None:
        entry = (float(entry_low) + float(entry_high)) / 2
    payload = {
        "signal_id": signal_id,
        "user_id": user_id,
        "kind": kind,
        "mode": mode,
        "symbol": str(row["symbol"] or ""),
        "agent": str(_row_value(row, "agent") or ""),
        "direction": _row_value(row, "direction"),
        "entry": entry,
        "sl": _row_value(row, "sl"),
        "tp1": _row_value(row, "tp1"),
        "tp2": _row_value(row, "tp2"),
        "usdt": _row_value(row, "qty"),
        "tp1_share": _row_value(row, "tp1_share"),
        "leverage": _row_value(row, "leverage"),
    }
    if kind == PLAN_EVENT_ENTRY_FILLED:
        payload["filled_at"] = occurred_at
        executed = extra.get("qty")
        payload["qty"] = executed if executed is not None else _row_value(row, "executed_qty")
        payload["topup"] = extra.get("topup")
    elif kind == PLAN_EVENT_ENTRY_CANCELLED:
        payload["cancelled_at"] = occurred_at
        tp_hit = str(extra.get("tp_hit") or "").upper()
        payload["tp_hit"] = tp_hit or None
        payload["close_reason"] = str(
            extra.get("close_reason") or (f"{tp_hit}_BEFORE_ENTRY" if tp_hit else ""))
    else:
        return None
    return payload


def enqueue_plan_event_notification(kind: str, *, signal_id: int | None = None,
                                    user_id: int | None = None, mode: str | None = None,
                                    plan_id: str | None = None,
                                    occurred_at: str | None = None,
                                    extra: dict | None = None) -> int | None:
    """Queue ONE plan event message; idempotent per `(signal_id, kind)`.

    Mirrors `_enqueue_plan_close_notification`: build the payload from the ledger row, honour
    the user's notification switch, resolve the chat, INSERT OR IGNORE (the unique `event_key`
    is what makes a restart / watcher-vs-recovery race harmless). Returns the new row id, or
    None when nothing was queued (unknown plan, notifications off, no chat id).
    """
    from core.analyze import DB_PATH, _plan_notifications_enabled, init_auto_scan_db, iso, utc_now

    init_auto_scan_db()
    occurred = occurred_at or iso(utc_now())
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = _plan_event_row(conn, signal_id=signal_id, user_id=user_id,
                              mode=mode, plan_id=plan_id)
        if row is None:
            return None
        payload = _plan_event_payload(row, kind, occurred, extra)
        if payload is None:
            return None
        owner_id = payload["user_id"]
        if not _plan_notifications_enabled(owner_id):
            _log_plan_event_skip_once(owner_id, kind, "notifications off")
            return None
        chat_id = _plan_chat_id(conn, owner_id, payload["mode"], row["chat_id"])
        if chat_id is None:
            # No bound Telegram chat: send nothing at all rather than failing every tick.
            _log_plan_event_skip_once(owner_id, kind, "no chat id")
            return None
        cursor = conn.execute(
            """INSERT OR IGNORE INTO plan_event_notifications
                   (user_id, chat_id, signal_id, kind, event_key, payload, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (owner_id, chat_id, payload["signal_id"], kind,
             f"{payload['signal_id']}:{kind}",
             json.dumps(payload, ensure_ascii=False), occurred),
        )
        conn.commit()
        return int(cursor.lastrowid) if cursor.rowcount else None


def pending_plan_event_notifications(user_id: int | None = None,
                                     limit: int = 50) -> list[dict]:
    """Queued plan event messages that have not been sent yet (oldest first)."""
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    where = "sent_at IS NULL"
    params: list = []
    if user_id is not None:
        where += " AND user_id=?"
        params.append(int(user_id))
    params.append(max(1, int(limit)))
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT id, user_id, chat_id, signal_id, kind, payload, created_at
                FROM plan_event_notifications
                WHERE {where} ORDER BY id LIMIT ?""",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def mark_plan_event_notification_sent(notification_id: int) -> None:
    """The sent marker — a row never leaves the queue twice."""
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE plan_event_notifications SET sent_at=? WHERE id=?",
            (iso(utc_now()), int(notification_id)),
        )
        conn.commit()


def _mark_signal_closed(signal_id: int, reason: str = "UNKNOWN",
                        price: float | None = None) -> None:
    """Store the close reason so the ledger does not just say 'closed'."""
    from core.analyze import DB_PATH, _enqueue_plan_close_notification, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    closed_at = iso(utc_now())
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT id, user_id, chat_id, mode, symbol, agent, entry_filled, executed_qty,
                      order_status, intent_status, realized_pnl, entry_commission, direction,
                      entry_price, entry_low, entry_high, sl, tp1, tp2, tp1_share, qty,
                      close_price
               FROM auto_scan_signals WHERE id=?""",
            (signal_id,),
        ).fetchone()
        cursor = conn.execute(
            """UPDATE auto_scan_signals
               SET order_status='closed', intent_status='closed', entry_margin=0,
                   completed=1, close_reason=?, close_price=?, closed_at=?, updated_at=?
               WHERE id=?
                 AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled'
                 AND LOWER(COALESCE(order_status,'')) <> 'user_controlled'""",
            (reason or "UNKNOWN", price, closed_at, closed_at, signal_id),
        )
        if (
            cursor.rowcount
            and row is not None
            and str(row["order_status"] or "").lower() != "closed"
            and str(row["intent_status"] or "").lower() != "closed"
        ):
            _enqueue_plan_close_notification(conn, row, closed_at, reason or "UNKNOWN", price)
        conn.commit()


def pending_plan_close_notifications(user_id: int | None = None,
                                    limit: int = 50) -> list[dict]:
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    where = "sent_at IS NULL"
    params: list = []
    if user_id is not None:
        where += " AND user_id=?"
        params.append(int(user_id))
    params.append(max(1, int(limit)))
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT id, user_id, chat_id, payload, created_at FROM plan_close_notifications
                WHERE {where} ORDER BY id LIMIT ?""",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def mark_plan_close_notification_sent(notification_id: int) -> None:
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE plan_close_notifications SET sent_at=? WHERE id=?",
            (iso(utc_now()), int(notification_id)),
        )
        conn.commit()


def update_plan_close_notification_payload(notification_id: int, payload: dict) -> None:
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE plan_close_notifications SET payload=? "
            "WHERE id=? AND sent_at IS NULL",
            (json.dumps(payload, ensure_ascii=False), int(notification_id)),
        )
        conn.commit()


def _fresh_plan_close_payload(payload: dict) -> dict | None:
    """Re-read the plan from the DB at send time: the PNL may still be missing a late exit order.

    Returns None if the plan no longer exists or has switched to user_controlled
    (the user turned the agent off midway -> the bot must not send results anymore).
    """
    from core.analyze import DB_PATH, _plan_close_payload, init_auto_scan_db
    try:
        signal_id = int(payload.get("signal_id"))
        user_id = int(payload.get("user_id"))
    except (TypeError, ValueError):
        return None
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT id, user_id, chat_id, mode, symbol, agent, entry_filled, executed_qty,
                      order_status, intent_status, realized_pnl, entry_commission,
                      direction, entry_price, entry_low, entry_high, sl, tp1, tp2,
                      tp1_share, qty, closed_at, close_reason, close_price
               FROM auto_scan_signals WHERE id=? AND user_id=?""",
            (signal_id, user_id),
        ).fetchone()
    if row is None:
        return None
    if str(row["intent_status"] or "").lower() == "user_controlled":
        return None
    closed_at = str(row["closed_at"] or payload.get("closed_at") or "")
    reason = str(row["close_reason"] or payload.get("close_reason") or "UNKNOWN")
    return _plan_close_payload(row, closed_at, reason, None)


def _mark_futures_plan_closing(user_id: int, plan_id: str, reason: str) -> None:
    """Keep a terminal futures plan recoverable until Binance confirms cleanup."""
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE auto_scan_signals SET order_status='closing', "
            "intent_status='recovery_required', close_reason=?, updated_at=? "
            "WHERE user_id=? AND mode='futures' AND plan_id=? "
            "AND COALESCE(intent_status,'') <> 'user_controlled'",
            (reason or "PROTECTION_CLEANUP", iso(utc_now()), user_id, plan_id),
        )
        conn.commit()


def _cleanup_futures_plan_algos(keys: tuple[str, str], symbol: str, plan_id: str,
                                known_algo_ids=()) -> dict:
    """Cancel and verify only conditional orders owned by one plan.

    A successful DELETE response is not sufficient evidence: query open algos
    again and keep the plan recoverable until none of its IDs remain.
    """
    from execution import executor

    before = executor.open_futures_algo_orders(keys, symbol)
    if before is None:
        return {"confirmed": False, "reason": "open_algo_query_failed", "remaining": None}
    prefix = f"{plan_id}-"
    ids = {str(value) for value in known_algo_ids if value not in (None, "")}
    owned_before = []
    for item in before:
        if not isinstance(item, dict):
            continue
        algo_id = item.get("algoId")
        client_id = str(item.get("clientAlgoId") or "")
        if algo_id is not None and client_id.startswith(prefix):
            ids.add(str(algo_id))
            owned_before.append(item)
    canceled = executor.cancel_futures_algo_orders(keys, symbol, sorted(ids)) if ids else []
    after = executor.open_futures_algo_orders(keys, symbol)
    if after is None:
        return {"confirmed": False, "reason": "verify_query_failed", "remaining": None,
                "canceled": canceled}
    remaining = []
    for item in after:
        if not isinstance(item, dict):
            continue
        algo_id = str(item.get("algoId") or "")
        client_id = str(item.get("clientAlgoId") or "")
        if algo_id in ids or client_id.startswith(prefix):
            remaining.append(item)
    return {"confirmed": not remaining, "remaining": remaining,
            "canceled": canceled, "found_before": owned_before}


def _update_signal_fields(user_id: int, mode: str, plan_id: str, **fields) -> None:
    """Targeted UPDATE of one plan's leg flags / algo ids / entry price."""
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    if not fields:
        return
    init_auto_scan_db()
    cols = ", ".join(f"{key}=?" for key in fields)
    values = list(fields.values())
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            f"UPDATE auto_scan_signals SET {cols}, updated_at=? "
            f"WHERE user_id=? AND mode=? AND plan_id=?",
            (*values, iso(utc_now()), user_id, mode, plan_id),
        )
        # Status column: flip 0 → 1 the moment the legs say the position is gone
        # (SL hit, or both TPs done, or TP1 alone when the plan has no TP2).
        row = conn.execute(
            "SELECT completed, sl_filled, sl1_filled, sl2_filled, "
            "tp1_filled, tp2_filled, tp2 FROM auto_scan_signals "
            "WHERE user_id=? AND mode=? AND plan_id=?",
            (user_id, mode, plan_id),
        ).fetchone()
        if row is not None:
            completed, sl_filled, sl1_filled, sl2_filled, tp1_filled, tp2_filled, tp2 = row
            if not completed and (sl_filled or sl1_filled or sl2_filled or tp2_filled
                                  or (tp1_filled and tp2 is None)):
                conn.execute(
                    "UPDATE auto_scan_signals SET completed=1 "
                    "WHERE user_id=? AND mode=? AND plan_id=?",
                    (user_id, mode, plan_id),
                )
        conn.commit()


def ensure_futures_recovery(user_id: int | None = None) -> dict:
    """REST reconciliation for futures: recover a plan interrupted midway.

    Handles these states: entry created but orderId not yet recorded, entry filled but
    TP/SL not yet created, network error after Binance already accepted the order (entry_unknown).
    NEVER re-place the entry - only query the old order and create the missing protection.
    """
    from core.analyze import _run_intent_recovery
    from streams.futures_user_stream import ensure_futures_user_stream

    return _run_intent_recovery(user_id, "futures",
                                ('closed', 'canceled', 'expired', 'failed', 'manual_canceled',
                                 'user_controlled'),
                                ensure_futures_user_stream)


def _run_intent_recovery(user_id: int | None, mode: str,
                         terminal: tuple[str, ...], ensure_stream) -> dict:
    """Serialize recovery per market: fast loop and 30-minute job must not race."""
    from core.analyze import _RECOVERY_LOCKS, _run_intent_recovery_unlocked
    lock = _RECOVERY_LOCKS.setdefault(mode, threading.Lock())
    if not lock.acquire(blocking=False):
        return {"users": 0, "skipped": "recovery already running"}
    try:
        return _run_intent_recovery_unlocked(user_id, mode, terminal, ensure_stream)
    finally:
        lock.release()


def _run_intent_recovery_unlocked(user_id: int | None, mode: str,
                                  terminal: tuple[str, ...], ensure_stream) -> dict:
    """Recover every non-terminal plan of `mode`, and restart the user stream."""
    from core.analyze import DB_PATH, init_auto_scan_db, recover_intent_ledger
    from credentials.key_store import KeyError_, get_api_keys

    init_auto_scan_db()
    marks = ",".join("?" for _ in terminal)
    sql = ("SELECT DISTINCT user_id FROM auto_scan_signals "
           f"WHERE mode=? AND ((intent_status IS NULL AND (order_status IN ('placed','send_failed') "
           f"OR entry_order_id IS NOT NULL OR entry_new_client_order_id IS NOT NULL)) "
           f"OR intent_status NOT IN ({marks}))")
    params: list = [mode, *terminal]
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        user_ids = [int(r[0]) for r in conn.execute(sql, params).fetchall()]

    recovered_total = 0
    users_recovered: list[int] = []
    key_cache: dict[int, tuple[str, str] | None] = {}
    for uid in user_ids:
        if uid not in key_cache:
            try:
                key_cache[uid] = get_api_keys(uid)
            except KeyError_:
                key_cache[uid] = None
        keys = key_cache[uid]
        if keys is None:
            continue
        # Restart the user stream if for some reason it is not running (it is only a fast path).
        try:
            ensure_stream(uid, keys)
        except Exception as exc:
            print(f"[{mode.upper()}_STREAM] khong khoi dong duoc user={uid}: {exc}",
                  flush=True)
        try:
            actions = recover_intent_ledger(uid, keys, mode)
        except Exception as exc:
            print(f"[{mode.upper()}_RECOVERY] user={uid} recovery failed: {exc}", flush=True)
            continue
        if actions:
            recovered_total += len(actions)
            users_recovered.append(uid)
            print(f"[{mode.upper()}_RECOVERY] user={uid} recovery status: {actions}",
                  flush=True)

    return {"users": len(user_ids), "users_recovered": users_recovered,
            "actions": recovered_total}


def _user_controlled_entry_coids(user_id: int, mode: str) -> set[str]:
    from core.analyze import DB_PATH, init_auto_scan_db
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT entry_new_client_order_id, plan_id FROM auto_scan_signals "
            "WHERE user_id=? AND mode=? "
            "AND (LOWER(COALESCE(intent_status,''))='user_controlled' "
            "     OR LOWER(COALESCE(order_status,''))='user_controlled')",
            (user_id, mode),
        ).fetchall()
    coids: set[str] = set()
    for c_id, p_id in rows:
        if c_id:
            coids.add(str(c_id))
        if p_id:
            coids.add(f"{p_id}-e")
    return coids


def ensure_futures_entry_ttl_cleanup(user_id: int | None = None) -> dict:
    """Cancel futures LIMIT entries left open longer than FUTURES_ENTRY_TTL_SECONDS (every user with a key).

    Only an entry NOT yet filled (executedQty=0) and past its TTL is cancelled, with TP/SL going with it; an entry
    filled partially/fully is NOT touched because the position already exists. No user with a key ->
    returns {"cancelled": []} and does not call the exchange.
    """
    from core.analyze import DB_PATH, _user_controlled_entry_coids, init_auto_scan_db, iso, utc_now
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    init_auto_scan_db()
    sql = ("SELECT DISTINCT user_id FROM auto_scan_signals "
           "WHERE mode='futures' AND order_status IN ('placed','send_failed') "
           "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' AND "
           "(intent_status IS NULL OR LOWER(intent_status) NOT IN "
           "('closed','canceled','expired','failed','user_controlled'))")
    params: list = []
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        user_ids = [int(r[0]) for r in conn.execute(sql, params).fetchall()]

    cancelled: list[dict] = []
    key_cache: dict[int, tuple[str, str] | None] = {}
    for uid in user_ids:
        if uid not in key_cache:
            try:
                key_cache[uid] = get_api_keys(uid)
            except KeyError_:
                key_cache[uid] = None
        keys = key_cache[uid]
        if keys is None:
            continue
        try:
            items = executor.cancel_expired_futures_entry_orders(
                keys,
                exclude_client_order_ids=_user_controlled_entry_coids(uid, "futures"),
            )
        except Exception as exc:
            print(f"[FUTURES_TTL] user={uid} cleanup failed: {exc}", flush=True)
            continue
        for item in items:
            item["user_id"] = uid
            cancelled.append(item)
        # Entry just hit its TTL -> close the ledger row too so the agent returns to Searching immediately and
        # autoscan is allowed to scan again, without waiting for reconciliation.
        expired_coids = [
            item.get("client_order_id") for item in items
            if item.get("kind") == "expired_entry" and item.get("client_order_id")
        ]
        if expired_coids:
            try:
                with sqlite3.connect(DB_PATH) as conn:
                    marks = ",".join("?" for _ in expired_coids)
                    conn.execute(
                        f"UPDATE auto_scan_signals "
                        f"SET order_status='expired', intent_status='expired', "
                        f"entry_margin=0, "
                        f"close_reason='ENTRY_EXPIRED', updated_at=? "
                        f"WHERE user_id=? AND mode='futures' "
                        f"AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
                        f"AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' "
                        f"AND entry_new_client_order_id IN ({marks})",
                        (iso(utc_now()), uid, *expired_coids),
                    )
                    conn.commit()
            except sqlite3.Error as exc:
                print(f"[FUTURES_TTL] user={uid} khong cap nhat ledger: {exc}", flush=True)
    return {"cancelled": cancelled, "users": len(user_ids)}


def ensure_spot_entry_ttl_cleanup(user_id: int | None = None) -> dict:
    """Cancel Spot LIMIT entries left open longer than SPOT_ENTRY_TTL_SECONDS (every user with a key).

    Only cancel an entry not yet filled (executedQty=0); an entry filled partially/fully is kept
    intact because there is a coin to protect. No user with a key -> do not call the exchange.
    """
    from core.analyze import DB_PATH, _user_controlled_entry_coids, init_auto_scan_db, iso, utc_now
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    init_auto_scan_db()
    sql = ("SELECT DISTINCT user_id FROM auto_scan_signals "
           "WHERE mode='spot' AND order_status IN ('placed','send_failed') "
           "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' AND "
           "(intent_status IS NULL OR LOWER(intent_status) NOT IN "
           "('closed','canceled','expired','failed','user_controlled'))")
    params: list = []
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        user_ids = [int(r[0]) for r in conn.execute(sql, params).fetchall()]

    cancelled: list[dict] = []
    key_cache: dict[int, tuple[str, str] | None] = {}
    for uid in user_ids:
        if uid not in key_cache:
            try:
                key_cache[uid] = get_api_keys(uid)
            except KeyError_:
                key_cache[uid] = None
        keys = key_cache[uid]
        if keys is None:
            continue
        try:
            items = executor.cancel_expired_spot_entry_orders(
                keys,
                exclude_client_order_ids=_user_controlled_entry_coids(uid, "spot"),
            )
        except Exception as exc:
            print(f"[SPOT_TTL] user={uid} cleanup failed: {exc}", flush=True)
            continue
        for item in items:
            item["user_id"] = uid
            cancelled.append(item)
        expired_coids = [
            item.get("client_order_id") for item in items
            if item.get("kind") == "expired_entry" and item.get("client_order_id")
        ]
        if expired_coids:
            try:
                with sqlite3.connect(DB_PATH) as conn:
                    marks = ",".join("?" for _ in expired_coids)
                    conn.execute(
                        f"UPDATE auto_scan_signals "
                        f"SET order_status='expired', intent_status='expired', "
                        f"entry_margin=0, "
                        f"close_reason='ENTRY_EXPIRED', updated_at=? "
                        f"WHERE user_id=? AND mode='spot' "
                        f"AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
                        f"AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' "
                        f"AND entry_new_client_order_id IN ({marks})",
                        (iso(utc_now()), uid, *expired_coids),
                    )
                    conn.commit()
            except sqlite3.Error as exc:
                print(f"[SPOT_TTL] user={uid} khong cap nhat ledger: {exc}", flush=True)
    return {"cancelled": cancelled, "users": len(user_ids)}


def cancel_waiting_entries_hit_tp(user_id: int | None = None) -> dict:
    """Cancel an unfilled LIMIT plan if price already reached its chosen TP before Entry filled.

    Every plan exits 100% of its position at ONE chosen target (`chosen_tp_price(tp1, tp2, tp1_share)`).
    If the market runs straight to that chosen target first, keeping the resting entry would chase a
    completed move. Cancel the entry at once and close the ledger so the agent returns to Scanning.

    Only touches an entry that is not filled (entry_filled=0, executed_qty=0). If cancel returns
    FILLED/executedQty>0 because of a race, keep the plan for protection to handle.
    """
    from core.analyze import DB_PATH, _num_or_none, get_current_price_raw, init_auto_scan_db, iso, utc_now
    from core.tp_labels import chosen_tp_price
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    init_auto_scan_db()
    sql = (
        "SELECT id, user_id, mode, symbol, exchange_symbol, plan_id, direction, "
        "tp1, tp2, tp1_share, entry_order_id FROM auto_scan_signals "
        "WHERE order_status IN ('placed','send_failed') "
        "AND COALESCE(entry_filled,0)=0 "
        "AND COALESCE(executed_qty,0)<=0 "
        "AND ((tp2 IS NOT NULL AND tp2 > 0) OR (tp1 IS NOT NULL AND tp1 > 0)) "
        "AND entry_order_id IS NOT NULL AND entry_order_id <> '' "
        "AND COALESCE(intent_status,'') NOT IN "
        "('closed','canceled','expired','failed','manual_canceled','protected',"
        "'partially_filled','protection_submitting','recovery_required','user_controlled')"
    )
    params: list = []
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    cancelled: list[dict] = []
    waiting = 0
    failed = 0
    filled_race = 0
    price_cache: dict[tuple[str, str], float | None] = {}
    key_cache: dict[int, tuple[str, str] | None] = {}

    for row in rows:
        uid = int(row["user_id"])
        mode = str(row["mode"] or "").lower()
        if mode not in ("futures", "spot"):
            continue
        exchange_symbol = str(row.get("exchange_symbol") or row.get("symbol") or "").upper()
        price_symbol = str(row.get("symbol") or exchange_symbol).upper()
        direction = str(row.get("direction") or "").upper()
        is_long = direction in ("LONG", "BUY")
        is_short = direction in ("SHORT", "SELL")
        if not exchange_symbol or not (is_long or is_short):
            continue
        tp1_value = _num_or_none(row.get("tp1"))
        tp2_value = _num_or_none(row.get("tp2"))
        raw_share = row.get("tp1_share")
        try:
            share_val = float(raw_share) if raw_share is not None else None
        except (TypeError, ValueError):
            share_val = None
        if share_val is not None and share_val >= 1.0:
            target = tp1_value
            target_name = "TP1"
        elif tp2_value is not None and tp2_value > 0:
            target = tp2_value
            target_name = "TP2"
        else:
            target = tp1_value
            target_name = "TP1"
        if target is None or target <= 0:
            continue

        cache_key = (mode, price_symbol)
        if cache_key not in price_cache:
            price_cache[cache_key] = get_current_price_raw(price_symbol, market=mode)
        price = price_cache[cache_key]
        if price is None:
            failed += 1
            continue
        if not ((is_long and price >= target) or (is_short and price <= target)):
            waiting += 1
            continue

        if uid not in key_cache:
            try:
                key_cache[uid] = get_api_keys(uid)
            except KeyError_:
                key_cache[uid] = None
        keys = key_cache[uid]
        if keys is None:
            failed += 1
            continue
        if row.get("plan_id"):
            from core.analyze_store import _plan_is_bot_managed
            if not _plan_is_bot_managed(uid, mode, str(row["plan_id"])):
                continue

        try:
            if mode == "futures":
                result = executor.cancel_futures_entry_remainder(
                    keys, exchange_symbol, row["entry_order_id"])
            else:
                result = executor.cancel_spot_entry_remainder(
                    keys, exchange_symbol, row["entry_order_id"])
        except Exception as exc:
            failed += 1
            print(f"[ENTRY_TP] {row.get('plan_id')} cancel failed: {exc}", flush=True)
            continue

        status = str(result.get("status") or "").upper()
        try:
            executed = float(result.get("executed") or 0)
        except (TypeError, ValueError):
            executed = 0.0
        if not math.isfinite(executed):
            executed = 0.0
        if status == "FILLED" or executed > 0:
            filled_race += 1
            print(
                f"[ENTRY_TP] {row.get('plan_id')} entry vua khop truoc khi huy "
                f"(status={status}, executed={executed}) - giu plan",
                flush=True,
            )
            continue
        if not result.get("confirmed"):
            failed += 1
            print(f"[ENTRY_TP] {row.get('plan_id')} cancel chua xac nhan", flush=True)
            continue

        now = iso(utc_now())
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                "UPDATE auto_scan_signals SET order_status='canceled', "
                "intent_status='canceled', entry_margin=0, close_reason=?, "
                "close_price=?, updated_at=? "
                "WHERE id=? AND COALESCE(entry_filled,0)=0 "
                "AND COALESCE(executed_qty,0)<=0",
                (f"{target_name}_BEFORE_ENTRY", price, now, row["id"]),
            )
            conn.commit()
        cancelled.append({
            "plan_id": row.get("plan_id"),
            "symbol": exchange_symbol,
            "direction": direction,
            "price": price,
            "target": target,
            "target_name": target_name,
        })
        # Emission point for the "cancelled because a TP was hit before the entry filled"
        # message: only the tick that actually flipped the ledger (rowcount) queues it, and
        # the `(signal_id, kind)` unique key keeps a retry/restart from sending it twice.
        if cursor.rowcount:
            try:
                enqueue_plan_event_notification(
                    PLAN_EVENT_ENTRY_CANCELLED,
                    signal_id=int(row["id"]),
                    occurred_at=now,
                    extra={"tp_hit": target_name,
                           "close_reason": f"{target_name}_BEFORE_ENTRY"},
                )
            except Exception as exc:  # noqa: BLE001 - a message never blocks a cancel
                print(f"[ENTRY_{target_name}] {row.get('plan_id')} khong xep duoc tin "
                      f"entry_cancelled: {exc}", flush=True)
        print(
            f"[ENTRY_{target_name}] {row.get('plan_id')} {mode} {direction} chua khop nhung "
            f"gia {price} da cham {target_name} {target} - da huy entry, ve Tim kiem",
            flush=True,
        )

    return {"candidates": len(rows), "cancelled": cancelled,
            "waiting": waiting, "failed": failed, "filled_race": filled_race}
