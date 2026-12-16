"""Analysis pipeline: packet preparation, planner call and prediction bookkeeping.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import asyncio
import json
import pandas as pd
import re
from trading.engine_plan import (
    _compat_lifecycle_status,
    _extract_json_object,
    _num_or_none,
    validate_chat_plan,
)
from trading.lifecycle import (
    _calculate_mae_mfe,
    _update_prediction_lifecycle_metrics,
    evaluate_prediction_lifecycle,
    get_due_predictions,
    get_result_check_interval,
    mark_entry_filled,
    save_prediction,
    schedule_next_check,
    update_prediction_result,
)
from trading.market_data import (
    _interval_to_timedelta,
    check_binance_symbol,
    collect_timeframe_data,
    fetch_orderbook_snapshot,
    get_binance_klines_since,
    get_current_price_raw,
    get_current_price_str,
    resolve_binance_symbol,
    summarize_orderbook,
)
from trading.packet import (
    _fetch_daily_weekly_levels,
    _fetch_futures_derivs,
    _futures_taker_windows,
    _last_close_from_data,
    _missing_critical_timeframes,
    build_feature_snapshot,
    build_futures_packet,
    build_market_snapshot,
    build_spot_packet,
)
from core.analyze_config import (
    BINANCE_QUOTE_ASSET,
    PLAN_REVIEWER_ENABLED,
)
from core.analyze_utils import (
    fmt,
    iso,
    parse_utc_datetime,
    utc_now,
)
from core.analyze_prompts import (
    _strip_public_evidence_for_user,
    build_futures_user_prompt,
    build_user_prompt,
    load_system_prompt,
    log_hidden_rejection,
    long_insufficient_data_note,
    render_chat_plan_text,
    render_plan_text,
)
from core.analyze_llm import (
    _review_plan_if_enabled,
    build_local_reasoning_summary,
    ensure_ai_config,
    get_ai_model_name,
    request_json_analysis,
)
from core.telegram_icons import FILLED, WARNING
from core.analyze_store import (
    _save_analysis_snapshot,
    init_prediction_db,
)
from core.analyze_protection import (
    _apply_futures_sl_buffer,
    _futures_atr14_pct,
    _reviewer_finished_at,
)




async def auto_check_pending_predictions(force: bool = False) -> dict:
    """Check open predictions, only updating the DB and returning a summary.

    This function intentionally no longer creates a notification for the user/admin.
    Users who want to see results actively use /history.
    """
    init_prediction_db()
    due = get_due_predictions(force=force)
    entry_filled_count = 0
    closed_count = 0
    rescheduled_count = 0
    skipped_count = 0

    check_label = "all active predictions" if force else "due predictions"
    print(f"[AUTO_CHECK] Checking {len(due)} {check_label} at {iso(utc_now())}", flush=True)

    for pred in due:
        try:
            start_dt = parse_utc_datetime(pred.get("entry_filled_at")) or parse_utc_datetime(pred.get("created_at"))
            if start_dt is None:
                skipped_count += 1
                continue
            result_interval = get_result_check_interval(pred.get("mode", "futures"))
            fetch_start = start_dt - _interval_to_timedelta(result_interval)
            market = "spot" if pred.get("mode") == "spot" else "futures"
            current_price = await asyncio.to_thread(get_current_price_raw, pred["symbol"], market) if (pred.get("result") or pred.get("entry_status")) == "PENDING_ENTRY" else None
            candles = await asyncio.to_thread(get_binance_klines_since, pred["symbol"], result_interval, fetch_start, 1000, market)
            decision = await asyncio.to_thread(
                evaluate_prediction_lifecycle, pred, candles, current_price=current_price)
            action = decision.get("action")

            if action == "fill":
                mark_entry_filled(pred["id"], decision["price"], decision["filled_at"], pred["mode"])
                _update_prediction_lifecycle_metrics(pred["id"], "ENTRY_FILLED")
                entry_filled_count += 1
                # No message is sent when Entry fills; it's only logged to Railway and saved to the DB.
                print(f"[AUTO_CHECK] #{pred['id']} ENTRY_FILLED {pred['symbol']} {decision.get('reason')}", flush=True)
                continue

            if action == "close":
                result = decision["result"]
                price = decision.get("price")
                if price is None:
                    price = await asyncio.to_thread(get_current_price_raw, pred["symbol"], market)
                if price is None:
                    schedule_next_check(pred["id"], pred["mode"])
                    rescheduled_count += 1
                    continue
                entry_price = decision.get("entry_price") or pred.get("entry_price")
                entry_filled_at = decision.get("entry_filled_at") or parse_utc_datetime(pred.get("entry_filled_at"))
                update_prediction_result(
                    pred["id"], result, float(price), decision.get("reason"),
                    trade_closed_at=decision.get("closed_at"), entry_price=entry_price,
                    direction=pred.get("direction"), sl=pred.get("sl"), entry_filled_at=entry_filled_at,
                )
                metric_candles = candles
                if entry_filled_at is not None and candles is not None and not candles.empty:
                    metric_candles = candles[candles["close_time"] >= pd.Timestamp(entry_filled_at)]
                mae, mfe = await asyncio.to_thread(
                    _calculate_mae_mfe, pred, metric_candles, entry_price)
                _update_prediction_lifecycle_metrics(pred["id"], _compat_lifecycle_status(result), mae, mfe)
                closed_count += 1
                print(
                    f"[AUTO_CHECK] #{pred['id']} CLOSED {pred['symbol']} {result} "
                    f"price={price} reason={decision.get('reason')}",
                    flush=True,
                )
                continue

            if action == "reschedule":
                schedule_next_check(pred["id"], pred["mode"])
                rescheduled_count += 1
                continue

            skipped_count += 1
        except Exception as exc:
            print(f"[AUTO_CHECK] #{pred.get('id')} ERROR {exc}", flush=True)
            skipped_count += 1

    return {
        "due_count": len(due),
        "force": force,
        "entry_filled_count": entry_filled_count,
        "closed_count": closed_count,
        "rescheduled_count": rescheduled_count,
        "skipped_count": skipped_count,
    }




async def prepare_analysis_context(
    binance_symbol: str,
    mode: str,
    user_id: int | None = None,
    timeframe_data: dict[str, pd.DataFrame | None] | None = None,
    roles: tuple[str, str, str] | None = None,
    frames: dict | None = None,
) -> dict:
    """Build the same GLM context for both manual analysis and Auto Scan.

    ``roles`` (trigger, structure, context) label the packet/prompt sections; ``frames`` pins the
    frame set to FETCH (label → (interval, limit)). Spot's "Chế độ" short agents and the Predictions
    horizons pass both, so one code path serves every frame set with the same packet shape.
    """
    if timeframe_data is None:
        timeframe_data = await collect_timeframe_data(
            binance_symbol, mode, roles=roles, frames=frames)

    if not any(df is not None and not df.empty for df in timeframe_data.values()):
        raise RuntimeError(f"Could not fetch Binance data for {binance_symbol}.")

    missing_critical = _missing_critical_timeframes(timeframe_data, mode, roles)
    if missing_critical:
        raise RuntimeError(
            f"Thiếu dữ liệu Binance cho khung quan trọng ({', '.join(missing_critical)}) của {binance_symbol}."
        )

    system_prompt, price_tuple, ref_levels, derivs_parts, orderbook_snapshot = await asyncio.gather(
        asyncio.to_thread(load_system_prompt, mode, roles),
        asyncio.to_thread(get_current_price_str, binance_symbol, "futures" if mode == "futures" else "spot"),
        # Daily/weekly reference levels (prev_day_*, today_*, prev_week_*) for BOTH markets: the
        # fetch only reads public `1d`/`1w` klines, so Spot uses it unchanged.
        asyncio.to_thread(_fetch_daily_weekly_levels, binance_symbol),
        asyncio.to_thread(_fetch_futures_derivs, binance_symbol) if mode == "futures" else asyncio.sleep(0, result=None),
        asyncio.to_thread(fetch_orderbook_snapshot, binance_symbol, "futures" if mode == "futures" else "spot"),
    )
    orderbook_context = summarize_orderbook(orderbook_snapshot, price_tuple[1] if price_tuple else None)
    funding_ctx = (derivs_parts or {}).get("funding") if mode == "futures" else None
    if mode == "futures":
        derivs = dict(derivs_parts or {})
        derivs.update(_futures_taker_windows(timeframe_data.get("1H")))
    else:
        derivs = None
    current_price_str, current_price = price_tuple
    if current_price is None:
        # The dedicated ticker call failed transiently even though the klines fetches above
        # succeeded — fall back to the freshest closed candle's close instead of building the
        # whole packet around "Current price: no data" when a usable price is one
        # indicator-tick away.
        fallback_price = _last_close_from_data(timeframe_data)
        if fallback_price is not None:
            current_price = fallback_price
            current_price_str = f"Giá hiện tại: {fmt(fallback_price)} {BINANCE_QUOTE_ASSET} (giá ticker lỗi tạm thời, dùng giá đóng nến gần nhất)"
    if mode == "futures":
        packet_text, facts = build_futures_packet(timeframe_data, ref_levels or {}, derivs or {}, current_price, symbol=binance_symbol)
        if orderbook_context:
            packet_text += "\n\n" + orderbook_context
        facts = dict(facts)
        facts["price"] = current_price
        facts["current_price"] = current_price
        user_prompt = build_futures_user_prompt(
            symbol=binance_symbol, current_price_str=current_price_str,
            feature_block=packet_text,
        )
    else:
        # Same shape as the Futures branch: one builder returns (packet text, facts). The packet
        # already contains the reference-level block in the Futures position (right after the
        # objective packet, one blank line above and below it), and no SYNCHRONIZED_DECISION_SNAPSHOT
        # block is appended for Spot.
        packet_text, facts = build_spot_packet(
            timeframe_data, ref_levels or {}, current_price,
            symbol=binance_symbol, roles=roles,
        )
        facts = dict(facts)
        facts["price"] = current_price
        facts["current_price"] = current_price
        user_prompt = build_user_prompt(
            symbol=binance_symbol,
            mode=mode,
            timeframe_data=timeframe_data,
            current_price_str=current_price_str,
            feature_block=packet_text,
            market_context_block=orderbook_context,
            roles=roles,
        )
    # Debug snapshot (written to the predictions column, not sent to the model) — restores the original phase-1 behaviour.
    feature_snapshot = build_feature_snapshot(timeframe_data, mode, current_price, roles=roles)
    market_snapshot = build_market_snapshot(timeframe_data, current_price_str)
    return {
        "timeframe_data": timeframe_data,
        "system_prompt": system_prompt,
        "current_price": current_price,
        "user_prompt": user_prompt,
        "funding_context": funding_ctx,
        "facts": facts,
        "roles": roles,
        "market_snapshot": market_snapshot,
        "feature_snapshot": feature_snapshot,
    }




def predict_chat_coin(raw: str) -> tuple[bool, str, str]:
    """Check whether a coin is a trading Spot USDT pair.

    Returns (ok, normalized_symbol, error_message). Accepts every format:
    btcusdt / BTCUSDT / BTC / btc → BTCUSDT, and even a sentence the user typed in chat
    ("Analyze BTC on the 4h timeframe") — try each ASCII token until one matches.
    """
    text = str(raw or "").strip()
    if not text:
        return False, "", "Bạn chưa nhập mã coin. Ví dụ: BTC, ETH, SOL."
    ok, symbol = check_binance_symbol(text, "spot")
    if ok:
        return True, symbol, ""
    # Full sentence → collect each token and try it; whichever token yields a symbol (even a symbol
    # that is not trading) is kept so the error names the right coin.
    seen_symbol = ""
    for token in re.findall(r"[A-Za-z0-9]{2,12}", text):
        if token.upper() == text.upper():
            continue
        token_ok, token_symbol = check_binance_symbol(token, "spot")
        if token_ok:
            return True, token_symbol, ""
        if token_symbol and not seen_symbol:
            seen_symbol = token_symbol
    base_symbol = seen_symbol or symbol
    if not base_symbol:
        # No token matched and no symbol resolved → the coin does not exist.
        cleaned = re.sub(r"[^A-Za-z0-9]", "", text)[:12]
        return False, "", (
            f"Không tìm thấy cặp {cleaned or text} hợp lệ với USDT. "
            "Ví dụ: BTC, ETH, SOL (hoặc BTCUSDT)."
        )
    base = base_symbol[:-4] if base_symbol.endswith("USDT") else base_symbol
    return False, base_symbol, (
        f"Không tìm thấy cặp {base} hợp lệ với USDT. Ví dụ: BTC, ETH, SOL (hoặc BTCUSDT)."
    )




async def predict_chat_analysis(symbol: str, horizon: str = "short") -> dict:
    """Spot analysis for the Predictions tab ("Dự đoán").

    The horizons are the Spot agent modes under their chat names — "Ngắn hạn" (short) / "Dài hạn"
    (long) — resolved by ``core.agent_mode``:

      * ``short`` → ``spot_analysis_frames/roles("short")``: the Futures frame set 4H/1H/15m, i.e.
        exactly what a Spot agent in short mode fetches.
      * ``long``  → ``PREDICT_LONG_TIMEFRAMES`` + ``SPOT_LONG_ROLES`` (1D/1W/1M, long-term
        predictions — the product intent of this tab).

    Both horizons run the ordinary Spot pipeline (``prepare_analysis_context`` →
    ``build_spot_packet``), so the prompt/packet is the same shape the Spot agents get: per-candle
    rows, REGIME_CONTEXT, the reference-level block and the ``facts`` dict (returned below, not just
    the printer text). It has NO reviewer pass, NO SL buffer modification, NO scoring and NO order
    saving: whatever the LLM returns is shown directly to the user after ``validate_chat_plan``
    verifies SL/Entry/TP geometry.
    """
    from core.agent_mode import (
        normalize_predict_horizon,
        predict_analysis_frames,
        predict_analysis_roles,
    )

    ensure_ai_config()
    horizon = normalize_predict_horizon(horizon)
    roles = predict_analysis_roles(horizon)
    frames = predict_analysis_frames(horizon)
    ctx = await prepare_analysis_context(symbol, "spot", roles=roles, frames=frames)
    print(
        f"[PREDICT_CONTEXT] symbol={symbol} horizon={horizon} "
        f"frames={','.join(frames or ())} roles={','.join(roles or ())}",
        flush=True,
    )
    raw = await asyncio.to_thread(
        request_json_analysis, ctx["system_prompt"], ctx["user_prompt"]
    )
    planner = raw if isinstance(raw, str) else str(raw or "")
    pred = _extract_json_object(planner) or {}
    direction = str(pred.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    if direction == "BUY":
        # No reviewer, no SL buffer, no scoring — only verify SL/Entry/TP geometry and pass
        # the LLM's own levels straight to the user.
        problem = validate_chat_plan(pred)
        if problem:
            pred = {"quyet_dinh": "NO_TRADE",
                    "ly_do": f"Kế hoạch không hợp lệ: {problem}"}
            direction = "NO_TRADE"
    elif direction != "NO_TRADE":
        pred = {"quyet_dinh": "NO_TRADE", "ly_do": "Không đọc được quyết định từ output."}
    if direction == "NO_TRADE":
        # Option C: newly listed coin → W/M empty, the model writes a long-winded ly_do
        # about the missing frames — replace it with a single short notice line.
        note = long_insufficient_data_note(ctx.get("timeframe_data") or {}, horizon)
        if note:
            pred["ly_do"] = note
    display = render_chat_plan_text(pred, symbol, ctx["current_price"])
    return {
        "text": display,
        "json": pred,
        # Same facts dict the Spot agents consume (validate_plan/guard) — per-candle, REGIME_CONTEXT
        # and reference-level keys included.
        "facts": ctx.get("facts") or {},
        "horizon": horizon,
        "frames": list(frames or ()),
        "roles": list(roles or ()),
    }




async def analyze_symbol(symbol: str, mode: str, user_id: int | None = None, chat_id: int | None = None) -> dict:
    """
    Async entry point used by Telegram handlers.

    Never call requests.get(), a synchronous AI API, or SQLite directly on the event loop.
    Blocking I/O is offloaded to a worker thread via asyncio.to_thread().
    """
    ensure_ai_config()

    await asyncio.to_thread(init_prediction_db)

    binance_symbol = resolve_binance_symbol(symbol, "futures" if mode == "futures" else "spot")
    loop = asyncio.get_running_loop()
    manual_started = loop.time()
    print(f"[MANUAL_START] symbol={binance_symbol} mode={mode} user_id={user_id}", flush=True)

    # Manual GLM shares the same context builder as GLM Auto Scan.
    ctx = await prepare_analysis_context(binance_symbol, mode, user_id=user_id)
    print(
        f"[MANUAL_CONTEXT_READY] symbol={binance_symbol} mode={mode} elapsed={loop.time() - manual_started:.1f}s",
        flush=True,
    )
    timeframe_data = ctx["timeframe_data"]
    system_prompt = ctx["system_prompt"]
    current_price = ctx["current_price"]
    user_prompt = ctx["user_prompt"]
    feature_snapshot = ctx["feature_snapshot"]
    market_snapshot = ctx["market_snapshot"]
    facts = ctx.get("facts") or {}

    if mode == "futures":
        return await _analyze_symbol_futures(
            binance_symbol=binance_symbol, mode=mode, user_id=user_id, chat_id=chat_id,
            ctx=ctx, timeframe_data=timeframe_data, system_prompt=system_prompt,
            current_price=current_price, user_prompt=user_prompt, facts=facts,
            market_snapshot=market_snapshot, feature_snapshot=feature_snapshot,
            manual_started=manual_started, loop=loop,
        )

    # The AI API call is synchronous, so it runs in a worker thread to avoid blocking the bot.
    print(f"[MANUAL_LLM_START] symbol={binance_symbol} mode={mode}", flush=True)
    raw_output = await asyncio.to_thread(request_json_analysis, system_prompt, user_prompt)
    print(
        f"[MANUAL_LLM_DONE] symbol={binance_symbol} mode={mode} elapsed={loop.time() - manual_started:.1f}s",
        flush=True,
    )
    planner_clean = raw_output if isinstance(raw_output, str) else str(raw_output or "")
    # Telegram users get the rendered version; the normalized JSON is returned under the "json" key for the service agent.
    spot_pred = _extract_json_object(planner_clean) or {}
    spot_direction = str(spot_pred.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    reviewer_finished_at = None
    if spot_direction == "BUY":
        # Manual Spot follows the same rule as Predictions: no reviewer and no SL buffer —
        # pass the LLM's own levels straight to the user once SL/Entry/TP geometry is valid.
        from trading.plan_validator import validate_plan
        errors = validate_plan(spot_pred, facts)
        if errors:
            spot_pred = {"quyet_dinh": "NO_TRADE", "ly_do": "Kế hoạch không đạt điều kiện kỹ thuật nên bot không đặt lệnh."}
            spot_direction = "NO_TRADE"
    await asyncio.to_thread(
        _save_analysis_snapshot,
        user_id=user_id, chat_id=chat_id, symbol=binance_symbol, mode=mode, source="manual",
        model=get_ai_model_name(), planner_input=user_prompt, planner_output=planner_clean,
        current_price=current_price, public_output=planner_clean,
        funding_context=ctx.get("funding_context"),
        snapshot_at=reviewer_finished_at,
    )
    tracker_direction = "LONG" if spot_direction == "BUY" else spot_direction
    spot_entry_low = _num_or_none(spot_pred.get("entry_thap"))
    spot_entry_high = _num_or_none(spot_pred.get("entry_cao"))
    spot_sl = _num_or_none(spot_pred.get("sl"))
    spot_tp1 = _num_or_none(spot_pred.get("tp1"))
    spot_tp2 = _num_or_none(spot_pred.get("tp2"))
    spot_saved = False
    if (
        spot_direction == "BUY"
        and all(value is not None for value in (spot_entry_low, spot_entry_high, spot_sl, spot_tp1))
    ):
        await asyncio.to_thread(
            save_prediction,
            symbol=binance_symbol,
            mode=mode,
            direction=tracker_direction,
            entry_low=spot_entry_low,
            entry_high=spot_entry_high,
            sl=spot_sl,
            tp1=spot_tp1,
            tp2=spot_tp2,
            market_snapshot=market_snapshot,
            feature_snapshot=feature_snapshot,
            reasoning_summary=build_local_reasoning_summary(planner_clean),
            full_response=planner_clean,
            user_id=user_id,
            chat_id=chat_id,
            setup_status="TRADE",
        )
        spot_saved = True
    if spot_direction in ("BUY", "NO_TRADE"):
        spot_display_plan = {**spot_pred, "quyet_dinh": spot_direction}
    else:
        spot_display_plan = {"quyet_dinh": "NO_TRADE", "ly_do": "Không đọc được quyết định từ output."}
    spot_display = _strip_public_evidence_for_user(
        render_plan_text(spot_display_plan, binance_symbol, "SPOT", current_price)
    )
    if spot_saved:
        spot_display += (
            f"\n\n{FILLED} Bot đã tự lưu lệnh này để đánh giá. Gõ /history để xem danh sách lệnh đã lưu."
            "\n_Dữ liệu chỉ dùng để hiển thị và cải thiện prompt, không truyền cho Planner._"
        )
    print(
        f"[MANUAL_DONE] symbol={binance_symbol} mode={mode} elapsed={loop.time() - manual_started:.1f}s",
        flush=True,
    )
    return {"text": spot_display, "json": json.dumps(spot_pred, ensure_ascii=False) if spot_pred else planner_clean}




async def _analyze_symbol_futures(
    *, binance_symbol: str, mode: str, user_id: int | None, chat_id: int | None,
    ctx: dict, timeframe_data: dict, system_prompt: str, current_price: float | None,
    user_prompt: str, facts: dict, market_snapshot: str | None,
    feature_snapshot: str | None, manual_started: float, loop,
) -> dict:
    from trading.plan_validator import validate_plan

    print(f"[MANUAL_LLM_START] symbol={binance_symbol} mode={mode} variant=futures_json", flush=True)
    try:
        raw_output = await asyncio.to_thread(request_json_analysis, system_prompt, user_prompt)
    except Exception as exc:
        print(f"[MANUAL_FUTURES_ERROR] symbol={binance_symbol} error={exc}", flush=True)
        raise
    print(f"[MANUAL_LLM_DONE] symbol={binance_symbol} mode={mode} elapsed={loop.time() - manual_started:.1f}s", flush=True)
    planner_clean = (raw_output or "").strip()
    plan = _extract_json_object(planner_clean)
    if plan is None:
        raise RuntimeError("Planner không trả JSON hợp lệ.")
    direction_before_review = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    reviewer_finished_at = None
    review = await _review_plan_if_enabled(mode, binance_symbol, user_prompt, plan) if direction_before_review in {"LONG", "SHORT"} else {"enabled": PLAN_REVIEWER_ENABLED, "passed": True}
    if direction_before_review in {"LONG", "SHORT"}:
        reviewer_finished_at = _reviewer_finished_at(review)
    if not review["passed"]:
        plan = {"quyet_dinh": "NO_TRADE", "ly_do": "Kế hoạch chưa đạt ngưỡng đánh giá độc lập."}
        errors = []
    else:
        errors = validate_plan(plan, facts)
    if errors:
        repair_text = (
            "Kế hoạch JSON của bạn chưa dùng được. Hãy tự rà lại toàn bộ mức giá, quan hệ giữa chúng "
            "và dữ liệu trong packet; chỉ sửa khi kế hoạch vẫn giữ đúng cấu trúc và luận điểm đã phân tích, "
            "nếu không còn vững thì đổi sang NO_TRADE.\n\n"
            "Trả lại đúng MỘT đối tượng JSON theo schema JSON mô tả trong system prompt, không thêm chữ ngoài JSON."
        )
        try:
            repaired_raw = await asyncio.to_thread(
                request_json_analysis, system_prompt,
                user_prompt + "\n\nKẾ HOẠCH TRƯỚC:\n" + planner_clean + "\n\nYÊU CẦU SỬA:\n" + repair_text,
            )
        except Exception as exc:
            print(f"[FUTURES_REPAIR_ERROR] {exc}", flush=True)
            repaired_raw = ""
        repaired = _extract_json_object(repaired_raw or "")
        if repaired is not None:
            plan = repaired
            repaired_direction = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
            review = await _review_plan_if_enabled(mode, binance_symbol, user_prompt, plan) if repaired_direction in {"LONG", "SHORT"} else {"passed": True}
            if repaired_direction in {"LONG", "SHORT"}:
                reviewer_finished_at = _reviewer_finished_at(review)
            if not review["passed"]:
                plan = {"quyet_dinh": "NO_TRADE", "ly_do": "Kế hoạch chưa đạt ngưỡng đánh giá độc lập."}
                errors = []
            else:
                errors = validate_plan(plan, facts)
    if not errors:
        # A1/A2 — the SL buffer is `3 × ATR14(4H)%` (floor 3 %), measured on the 4H frame this
        # analysis already fetched; unreadable → 4 % fallback (A4).
        plan = _apply_futures_sl_buffer(plan, atr_pct=_futures_atr14_pct(timeframe_data))
    direction = str(plan.get("quyet_dinh") or "NO_TRADE").upper().replace(" ", "_").replace("-", "_")
    if direction not in ("LONG", "SHORT", "NO_TRADE"):
        print(f"[PLANNER_INVALID_DECISION] symbol={binance_symbol} mode={mode} quyet_dinh={plan.get('quyet_dinh')!r} -> ghi nhận như NO_TRADE", flush=True)
        direction = "NO_TRADE"
    # Raw JSON for the service agent (returned under the "json" key); Telegram users get the rendered version.
    output = json.dumps({**plan, "quyet_dinh": direction}, ensure_ascii=False)
    display = _strip_public_evidence_for_user(
        render_plan_text({**plan, "quyet_dinh": direction}, binance_symbol, "FUTURES", current_price)
    )
    usage_note = f"\n\n{WARNING} Lượt phân tích hôm nay vẫn bị tính."
    tracking_note = (
        f"\n\n{FILLED} Bot đã tự lưu lệnh này để đánh giá. Gõ /history để xem danh sách lệnh đã lưu."
        "\n_Dữ liệu chỉ dùng để hiển thị và cải thiện prompt, không truyền cho Planner._"
    )
    direction_label = direction.replace("_", " ")
    await asyncio.to_thread(
        _save_analysis_snapshot,
        user_id=user_id, chat_id=chat_id, symbol=binance_symbol, mode=mode, source="manual",
        model=get_ai_model_name(), planner_input=user_prompt, planner_output=planner_clean,
        current_price=current_price, public_output=output,
        funding_context=ctx.get("funding_context"),
        snapshot_at=reviewer_finished_at,
    )
    if direction == "NO_TRADE":
        return {"text": display + usage_note, "json": output}
    if errors:
        log_hidden_rejection(binance_symbol, mode, {
            "direction": direction_label,
            "entry_low": plan.get("entry_thap"), "entry_high": plan.get("entry_cao"),
            "sl": plan.get("sl"), "tp1": plan.get("tp1"),
        }, errors, output)
        guarded_plan = {
            "quyet_dinh": "NO_TRADE",
            "ly_do": "Kế hoạch không đạt điều kiện kỹ thuật nên bot không đặt lệnh.",
        }
        guarded = json.dumps(guarded_plan, ensure_ascii=False)
        guarded_text = render_plan_text(guarded_plan, binance_symbol, "FUTURES", current_price)
        return {"text": guarded_text + usage_note, "json": guarded}
    pred = {
        "direction": direction_label,
        "entry_low": plan.get("entry_thap"), "entry_high": plan.get("entry_cao"),
        "sl": plan.get("sl"), "tp1": plan.get("tp1"), "tp2": plan.get("tp2"),
    }
    await asyncio.to_thread(
        save_prediction,
        symbol=binance_symbol, mode=mode, direction=direction_label,
        entry_low=pred.get("entry_low"), entry_high=pred.get("entry_high"),
        sl=pred.get("sl"), tp1=pred.get("tp1"), tp2=pred.get("tp2"),
        market_snapshot=market_snapshot, feature_snapshot=feature_snapshot,
        reasoning_summary=str(plan.get("kich_hoat") or "")[:420], full_response=output,
        user_id=user_id, chat_id=chat_id, setup_status="TRADE",
    )
    print(f"[MANUAL_DONE] symbol={binance_symbol} mode={mode} elapsed={loop.time() - manual_started:.1f}s", flush=True)
    return {"text": display + tracking_note, "json": output}
