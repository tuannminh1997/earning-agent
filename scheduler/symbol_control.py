import os
import asyncio

from telegram.ext import Application, ContextTypes

DB_PATH = os.getenv("DB_PATH", "bot.db")


def init_symbol_db() -> None:
    """Kept for import compatibility — there is no table left to create."""
    return None














async def job_check_predictions(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs periodically, auto-checks due predictions, and only updates the DB without sending automatic messages."""
    from datetime import datetime
    from core.analyze import auto_check_pending_predictions, ensure_no_futures_orphan_protection, ensure_spot_protection
    from storage.evaluation_store import cleanup_evaluation_data, update_evaluation_tracking

    print(f"[AUTO_CHECK] Job chạy lúc {datetime.now().isoformat()}", flush=True)
    payload: dict = {}
    tracking: dict = {}
    try:
        payload = await auto_check_pending_predictions()
    except Exception as exc:
        print(f"[AUTO_CHECK] prediction lifecycle failed: {exc}", flush=True)

    # Each safety net is isolated: one failure must not skip the remaining
    # reconciliation/protection steps for the next 30 minutes.
    try:
        # Entry GTC pending fill (just like futures) → attach OCO as soon as a fill is detected.
        spot_protect = await asyncio.to_thread(ensure_spot_protection)
        if spot_protect.get("candidates"):
            print(f"[AUTO_CHECK] spot protection: {spot_protect}", flush=True)
    except Exception as exc:
        print(f"[AUTO_CHECK] spot protection failed: {exc}", flush=True)
    try:
        # Spot recovery: restore a plan that was interrupted mid-way.
        from core.analyze import ensure_spot_recovery
        spot_recovery = await asyncio.to_thread(ensure_spot_recovery)
        if spot_recovery.get("users"):
            print(f"[AUTO_CHECK] spot recovery: {spot_recovery}", flush=True)
    except Exception as exc:
        print(f"[AUTO_CHECK] spot recovery failed: {exc}", flush=True)
    try:
        # Futures recovery: entry was created but orderId/TP-SL is missing.
        from core.analyze import ensure_futures_recovery
        futu_recovery = await asyncio.to_thread(ensure_futures_recovery)
        if futu_recovery.get("users"):
            print(f"[AUTO_CHECK] futures recovery: {futu_recovery}", flush=True)
    except Exception as exc:
        print(f"[AUTO_CHECK] futures recovery failed: {exc}", flush=True)
    try:
        # Entry not filled but price already touched TP1/TP2 → cancel immediately, do not keep the order in the way.
        from core.analyze import cancel_waiting_entries_hit_tp
        tp_cleanup = await asyncio.to_thread(cancel_waiting_entries_hit_tp)
        if tp_cleanup.get("cancelled"):
            print(f"[AUTO_CHECK] entry missed TP: {tp_cleanup}", flush=True)
    except Exception as exc:
        print(f"[AUTO_CHECK] entry TP cleanup failed: {exc}", flush=True)
    try:
        # Cancel futures LIMIT entries pending past TTL (do not touch filled entries).
        from core.analyze import ensure_futures_entry_ttl_cleanup
        ttl_cleanup = await asyncio.to_thread(ensure_futures_entry_ttl_cleanup)
        if ttl_cleanup.get("cancelled"):
            print(f"[AUTO_CHECK] futures TTL expired: {ttl_cleanup}", flush=True)
    except Exception as exc:
        print(f"[AUTO_CHECK] futures TTL failed: {exc}", flush=True)
    try:
        from core.analyze import ensure_spot_entry_ttl_cleanup
        spot_ttl = await asyncio.to_thread(ensure_spot_entry_ttl_cleanup)
        if spot_ttl.get("cancelled"):
            print(f"[AUTO_CHECK] spot TTL expired: {spot_ttl}", flush=True)
    except Exception as exc:
        print(f"[AUTO_CHECK] spot TTL failed: {exc}", flush=True)
    try:
        # TP is filled but SL still hanging → remove it (Binance does not cancel automatically).
        futu_protect = await asyncio.to_thread(ensure_no_futures_orphan_protection)
        if futu_protect.get("candidates"):
            print(f"[AUTO_CHECK] futures orphan protection: {futu_protect}", flush=True)
    except Exception as exc:
        print(f"[AUTO_CHECK] futures orphan protection failed: {exc}", flush=True)
    try:
        await asyncio.to_thread(cleanup_evaluation_data)
    except Exception as exc:
        print(f"[AUTO_CHECK] evaluation cleanup failed: {exc}", flush=True)
    try:
        tracking = await asyncio.to_thread(update_evaluation_tracking)
    except Exception as exc:
        print(f"[AUTO_CHECK] evaluation tracking failed: {exc}", flush=True)

    if isinstance(payload, dict):
        print(
            "[AUTO_CHECK] Done: "
            f"due={payload.get('due_count', 0)}, "
            f"entry_filled={payload.get('entry_filled_count', 0)}, "
            f"closed={payload.get('closed_count', 0)}, "
            f"rescheduled={payload.get('rescheduled_count', 0)}, "
            f"eval_updated={tracking.get('updated', 0)}",
            flush=True,
        )

    # No automatic notification is sent to the user/admin.
    # Users who want to see results should use /history.


async def job_futures_protection(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fast safety loop for LIMIT entry → TP/SL handoff (futures + spot)."""
    from core.analyze import (
        cancel_waiting_entries_hit_tp,
        ensure_futures_recovery,
        ensure_no_futures_orphan_protection,
        ensure_spot_protection,
        ensure_spot_recovery,
        reconcile_margin_funded_flags,
    )

    try:
        tp_cleanup = await asyncio.to_thread(cancel_waiting_entries_hit_tp)
        if tp_cleanup.get("cancelled"):
            print(f"[FUTURES_PROTECTION] entry missed TP: {tp_cleanup}", flush=True)
    except Exception as exc:
        print(f"[FUTURES_PROTECTION] entry TP cleanup failed: {exc}", flush=True)
    try:
        payload = await asyncio.to_thread(ensure_futures_recovery)
        if payload.get("actions"):
            print(f"[FUTURES_PROTECTION] recovery: {payload}", flush=True)
    except Exception as exc:
        print(f"[FUTURES_PROTECTION] recovery failed: {exc}", flush=True)
    try:
        # User-stream events can be lost during a VPS restart/network gap.
        # Reconcile terminal TP/SL history in the same fast loop, instead of
        # waiting for the 30-minute prediction job. This guarantees that when
        # SL1+SL2 have FINISHED, sibling TP1/TP2 are canceled promptly.
        orphan = await asyncio.to_thread(ensure_no_futures_orphan_protection)
        if orphan.get("candidates"):
            print(f"[FUTURES_PROTECTION] orphan reconcile: {orphan}", flush=True)
    except Exception as exc:
        print(f"[FUTURES_PROTECTION] orphan reconcile failed: {exc}", flush=True)
    try:
        # `margin_funded` is NOT taken back when the equity drops below the target — a
        # position in loss keeps its latch (clearing it on `equity < target` re-armed the
        # pump and the bot fed the loss: isolatedWallet climbed 140 → 208). The flag only
        # goes back to 0 here when the POSITION NO LONGER EXISTS (closed by hand /
        # liquidated / isolated margin withdrawn) — otherwise every capital layer would keep
        # reserving 0 for a commitment the exchange no longer holds (HOLE 3).
        funded_flags = await asyncio.to_thread(reconcile_margin_funded_flags)
        if funded_flags.get("cleared"):
            print(f"[FUTURES_PROTECTION] margin_funded cleared: {funded_flags}", flush=True)
    except Exception as exc:
        print(f"[FUTURES_PROTECTION] margin_funded reconcile failed: {exc}", flush=True)
    try:
        # Spot gets the same fast safety net: a naked spot position must not
        # wait for the 30-minute prediction job.
        spot_protect = await asyncio.to_thread(ensure_spot_protection)
        if spot_protect.get("candidates"):
            print(f"[SPOT_PROTECTION] protection: {spot_protect}", flush=True)
    except Exception as exc:
        print(f"[SPOT_PROTECTION] protection failed: {exc}", flush=True)
    try:
        spot_recovery = await asyncio.to_thread(ensure_spot_recovery)
        if spot_recovery.get("users"):
            print(f"[SPOT_PROTECTION] recovery: {spot_recovery}", flush=True)
    except Exception as exc:
        print(f"[SPOT_PROTECTION] recovery failed: {exc}", flush=True)


async def job_refresh_futures_pnl(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Repair realized futures P/L from Binance fills once per minute."""
    from core.analyze import refresh_auto_scan_futures_pnl

    try:
        result = await asyncio.to_thread(refresh_auto_scan_futures_pnl)
        if result.get("updated") or result.get("unresolved"):
            print(f"[PNL_RECONCILE] {result}", flush=True)
    except Exception as exc:
        print(f"[PNL_RECONCILE] job failed: {exc}", flush=True)










async def job_auto_scan(context: ContextTypes.DEFAULT_TYPE) -> None:
    from core.analyze import run_auto_scan_once

    try:
        payload = await run_auto_scan_once(bot=context.bot)
        if payload.get("skipped"):
            from core.analyze import AUTOSCAN_DEBUG
            if AUTOSCAN_DEBUG:
                print(f"[AUTO_SCAN] skipped: {payload.get('reason')} next={payload.get('next_scan_at')}", flush=True)
        else:
            print(
                "[AUTO_SCAN] Done: "
                f"users={payload.get('users', 0)}, symbols={payload.get('symbols', 0)}, "
                f"checked={payload.get('checked', 0)}, sent={payload.get('sent', 0)}, errors={payload.get('errors', 0)}, "
                f"next={payload.get('next_scan_at')}",
                flush=True,
            )
    except Exception as exc:
        print(f"[AUTO_SCAN] Job failed: {exc}", flush=True)


async def job_plan_close_notifications(context: ContextTypes.DEFAULT_TYPE) -> None:
    from core.analyze import _send_pending_plan_close_notifications

    try:
        sent = await _send_pending_plan_close_notifications(context.bot)
        if sent:
            print(f"[PLAN_CLOSE_NOTIFICATION] sent={sent}", flush=True)
    except Exception as exc:
        print(f"[PLAN_CLOSE_NOTIFICATION] job failed: {exc}", flush=True)


async def job_plan_entry_notifications(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Drain the entry-event queue (entry filled / entry cancelled before the fill).

    Same interval family as `job_plan_close_notifications`: its own job so a stuck close
    message (PnL observation window) can never delay the entry news.
    """
    from core.analyze import _send_pending_plan_event_notifications

    try:
        sent = await _send_pending_plan_event_notifications(context.bot)
        if sent:
            print(f"[PLAN_EVENT_NOTIFICATION] sent={sent}", flush=True)
    except Exception as exc:
        print(f"[PLAN_EVENT_NOTIFICATION] job failed: {exc}", flush=True)


async def job_agent_guard(context: ContextTypes.DEFAULT_TYPE) -> None:
    from core.analyze import AGENT_GUARD_ENABLED, ensure_agent_intent_guard

    if not AGENT_GUARD_ENABLED:
        return
    try:
        await asyncio.to_thread(ensure_agent_intent_guard)
    except Exception as exc:
        print(f"[AGENT_GUARD] Job failed: {exc}", flush=True)






def register_symbol_jobs(app: Application) -> None:
    """Background engine jobs only — no chat handlers.

    The Mini App era keeps Auto Scan / protection / prediction jobs running
    while every chat input stays silent.
    """
    init_symbol_db()

    # Background job: check pending predictions every 30 minutes
    if app.job_queue is None:
        print("JobQueue is not available. Install python-telegram-bot[job-queue].")
    else:
        app.job_queue.run_repeating(job_check_predictions, interval=1800, first=300)
        try:
            from core.analyze import FUTURES_PROTECTION_POLL_SECONDS
            app.job_queue.run_repeating(
                job_futures_protection,
                interval=FUTURES_PROTECTION_POLL_SECONDS,
                first=5,
                job_kwargs={"misfire_grace_time": 30},
            )
        except Exception as exc:
            print(f"Futures protection job was not started: {exc}", flush=True)
        app.job_queue.run_repeating(
            job_refresh_futures_pnl,
            interval=60,
            first=20,
            job_kwargs={"misfire_grace_time": 30},
        )
        app.job_queue.run_repeating(
            job_plan_close_notifications,
            interval=60,
            first=25,
            job_kwargs={"misfire_grace_time": 30},
        )
        app.job_queue.run_repeating(
            job_plan_entry_notifications,
            interval=60,
            first=30,
            job_kwargs={"misfire_grace_time": 30},
        )
        try:
            # This job only wakes up to check whether a candle-close slot is due; it doesn't call Binance/LLM if the slot was already scanned.
            from core.analyze import AUTOSCAN_SCHEDULER_TICK_SECONDS
            app.job_queue.run_repeating(
                job_auto_scan,
                interval=AUTOSCAN_SCHEDULER_TICK_SECONDS,
                first=10,
                job_kwargs={"misfire_grace_time": 60},
            )
        except Exception as exc:
            print(f"Auto Scan job was not started: {exc}", flush=True)
        try:
            from core.analyze import AGENT_GUARD_INTERVAL_SECONDS
            app.job_queue.run_repeating(
                job_agent_guard,
                interval=AGENT_GUARD_INTERVAL_SECONDS,
                first=20,
                job_kwargs={"misfire_grace_time": 30},
            )
        except Exception as exc:
            print(f"Agent guard job was not started: {exc}", flush=True)
