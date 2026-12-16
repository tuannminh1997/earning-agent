"""Auto scan cycles, gates, order execution and the per-symbol scan.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import asyncio
import math
from trading.autoscan import (
    _auto_scan_order_cfg,
    agent_selection_allows,
    get_agent_selection_state,
)
from trading.engine_plan import (
    _entry_price,
    _num_or_none,
)
from trading.market_data import (
    get_current_price_raw,
)
from core.analyze_config import (
    _parse_auto_scan_symbols_text,
)
from core.analyze_utils import fmt
from core.analyze_tasks import agent_selection_lock
from core.telegram_icons import (
    CAPITAL,
    CANCELLED,
    FILLED,
    PENDING,
    TP1,
    UNKNOWN,
)
from core.analyze_store import (
    _auto_scan_agent_has_active_plan,
    _upsert_intent,
)



# Prevent overlapping Auto Scan cycles. If a candle-close slot arrives while a cycle
# is still running, the active cycle performs at most one catch-up pass for the
# newest closed slot after it finishes. Older missed slots are intentionally skipped.
_AUTO_SCAN_RUN_LOCK = asyncio.Lock()




def auto_scan_min_order_infos(symbols_text: str | None, market: str,
                              leverage: int = 1) -> list[dict]:
    """Read the minimum USDT amount for each coin in the Auto Scan session.

    A session uses one shared USDT amount per plan, so the caller must ask the user
    to enter at least the largest value in the list.
    """
    from execution import executor as _exec

    symbols = _parse_auto_scan_symbols_text(symbols_text, market)
    spot = market == "spot"
    base = _exec.SPOT_API_BASE if spot else _exec.FUTURES_API_BASE
    infos: list[dict] = []
    for analysis_symbol in symbols:
        exchange_symbol = analysis_symbol
        try:
            info = _exec.min_order_usdt(
                base, exchange_symbol, spot, leverage=max(1, int(leverage or 1)))
            infos.append({
                **info,
                "analysis_symbol": analysis_symbol,
                "exchange_symbol": exchange_symbol,
                "error": None,
            })
        except Exception as exc:
            infos.append({
                "analysis_symbol": analysis_symbol,
                "exchange_symbol": exchange_symbol,
                "usdt_min": None,
                "error": f"{type(exc).__name__}: {str(exc)[:160]}",
            })
    return infos




def _describe_min_usdt(symbol: str, mode: str, leverage: int | None,
                       price: float) -> str:
    """Sentence describing the minimum USDT for 1 order, usable in the cancellation message.

    No network read if it fails (filter read error) → return a generic hint sentence, do not
    break the flow over an auxiliary calculation.
    """
    try:
        from execution import executor

        spot = mode == "spot"
        base = executor.SPOT_API_BASE if spot else executor.FUTURES_API_BASE
        info = executor.min_order_usdt(base, symbol, spot,
                                      leverage=leverage or 1, price=price)
        if info.get("usdt_min") is None:
            raise ValueError(info.get("reason") or "không tính được")
        lev = info.get("leverage") or 1
        return (
            f"tối thiểu ≈ {fmt(info['usdt_min'])} USDT "
            f"(binance yêu cầu notional ≥ {info.get('min_notional') or 0:g} USDT"
            + (f" cho đòn bẩy x{lev}" if not spot else "")
            + f", stepSize {info.get('step_size') or 0:g})"
        )
    except Exception:
        return "nhỏ hơn mức tối thiểu Binance cho phép (minNotional/stepSize)"




def _example_min_usdt(described: str) -> str:
    """Derive a few examples from `_describe_min_usdt` to suggest how much the user should enter."""
    try:
        part = described.split("≈", 1)[1].split("USDT", 1)[0].strip()
        value = float(part)
        return fmt(round(value * 1.5, 2))
    except Exception:
        return "10"




async def _auto_execute_plan(
    *, user_id: int, mode: str, symbol: str, direction: str, plan: dict,
    plan_id: str, current_price: float | None,
) -> tuple[str, dict]:
    """Place a real order if the user configured a qty for the session.

    Returns (block text, info):
    - {"status": "aborted"} — missing config (qty/TP1/key...) or the combo (entry+TP+SL)
      CANNOT be placed → the caller does NOT save to the DB, does NOT send the plan; block is a short cancel notice.
      Signals-only mode (no_auto) has been removed: enabling a session = always place orders automatically.
    - {"status": "placed", "order": {...}, "leverage": N} — already placed → block "ĐÃ ĐẶT LỆNH".
    """
    from credentials.key_store import KeyError_, get_api_keys

    from execution import executor

    def _abort(reason: str, uncertain: bool = False) -> tuple[str, dict]:
        # Do not state the plan's Entry/SL/TP in this notice — a cancelled plan is not sent.
        if uncertain:
            # Network error: the request may have reached the exchange, so the order MAY be resting —
            # saying "no order was placed" is wrong and makes the user miss a position.
            text = (
                f"{CANCELLED} Kế hoạch bị hủy — lỗi đặt lệnh: {reason}.\n"
                f"{UNKNOWN} Trạng thái lệnh TRÊN SÀN KHÔNG XÁC ĐỊNH (lỗi mạng) — vào GUI kiểm tra "
                "lệnh treo của plan này giúp bot. Kế hoạch KHÔNG được lưu."
            )
            return text, {"status": "aborted", "reason": reason, "uncertain": True}
        text = (
            f"{CANCELLED} Kế hoạch bị hủy — không đặt được combo lệnh: {reason}.\n"
            "Không có lệnh nào trên sàn; kế hoạch KHÔNG được lưu và KHÔNG được gửi."
        )
        return text, {"status": "aborted", "reason": reason}

    cfg = _auto_scan_order_cfg(user_id, mode, symbol)
    agent_name = str((cfg or {}).get("agent") or "")
    from core.analyze_capital import _capital_parse_qty

    qty_raw = str((cfg or {}).get("qty") or "").strip()
    if not qty_raw:
        return _abort(
            f"agent {agent_name or symbol} chưa có cấu hình Khối lượng/Tỷ lệ chốt — "
            "vào Mini App → Settings nhập cho agent rồi bật lại."
        )
    qty_usdt_config = _capital_parse_qty(qty_raw)
    if not math.isfinite(qty_usdt_config) or qty_usdt_config <= 0:
        return _abort(f"khối lượng '{qty_raw}' không hợp lệ")
    if qty_usdt_config > 10000:
        return _abort("khối lượng cấu hình vượt giới hạn 10000 USDT — bật lại phiên và nhập lại")
    qty = qty_usdt_config
    if agent_name and _auto_scan_agent_has_active_plan(user_id, mode, agent_name):
        return _abort(
            f"Agent {agent_name} đang có plan mở — cấu hình mới chỉ áp dụng sau khi plan đó đóng."
        )
    selection_state = get_agent_selection_state(user_id, mode)
    selected_now = set(_parse_auto_scan_symbols_text(
        (selection_state or {}).get("symbol", ""), mode))
    if (
        not selection_state
        or not selection_state.get("user_enabled")
        or str(symbol or "").upper() not in selected_now
    ):
        return _abort("Agent đã bị tắt trong lúc phân tích — không đặt lệnh.")
    expected_epoch = int(selection_state.get("selection_epoch") or 0)
    try:
        # 1 key shared by futures + spot → no market needed.
        keys = get_api_keys(user_id)
    except KeyError_ as exc:
        return _abort(str(exc))
    if keys is None:
        # get_api_keys returns None (no key saved yet) and does NOT raise. If None slips into place_plan
        # it degrades into a TypeError "cannot unpack non-iterable" and is then misreported as a network error.
        return _abort("chưa có API key trong DB (gỡ key rồi mà phiên vẫn bật tự động đặt lệnh?)")

    tp1 = _num_or_none(plan.get("tp1"))
    sl = _num_or_none(plan.get("sl"))
    sl_original = _num_or_none(plan.get("sl_original"))
    entry_thap = _num_or_none(plan.get("entry_thap"))
    entry_cao = _num_or_none(plan.get("entry_cao"))
    if tp1 is None or sl is None or current_price is None:
        return _abort("plan thiếu TP1/SL hoặc thiếu giá hiện tại")
    if entry_thap is None or entry_cao is None:
        # Missing entry zone: no LIMIT order is placed, and the caller cannot save the signal row
        # (can_track=False) → the order placed is not in the book for the bot to track/cancel when needed.
        return _abort("plan thiếu vùng Entry (entry_thap/entry_cao)")
    leverage = int((cfg or {}).get("leverage") or 0)
    # The exit ratio comes from the model's own choice (`muc_tieu_chot`) — never a user setting.
    from core.tp_labels import plan_tp1_share
    tp1_share = plan_tp1_share(plan)
    if mode == "futures" and not (1 <= leverage <= 50):
        # leverage=0 makes the executor skip /fapi/v1/leverage → the order runs with the leverage CURRENTLY SET
        # on the symbol (possibly 125x left over from a manual order) — never place silently like that.
        return _abort(f"đòn bẩy cấu hình là {leverage}; Auto Scan chỉ cho phép x1–x50 — bật lại phiên và nhập lại")

    # The REAL price at order time (the price in the packet is stale — the LLM thinks for a few minutes).
    real_now = await asyncio.to_thread(get_current_price_raw, symbol, mode)
    if real_now is None:
        real_now = float(current_price)

    if mode == "spot":
        # Spot uses LIMIT BUY GTC at the edge that fills fastest: LONG takes entry_cao.
        # The OCO is attached only after the fill.
        # Do not allow placing when the price is already outside the SL/TP zone, otherwise the OCO would protect
        # the wrong side or be meaningless.
        if not (entry_thap <= entry_cao):
            return _abort("vùng Entry không hợp lệ: entry_thap phải ≤ entry_cao")
        if not (sl < entry_thap and entry_cao < tp1):
            return _abort("Spot cần SL < vùng Entry < TP1")
        tp2_value = _num_or_none(plan.get("tp2"))
        if tp2_value is not None and tp2_value <= tp1:
            return _abort("Spot cần TP2 > TP1")
        if not (sl < real_now < tp1):
            return _abort("giá Spot hiện tại đã nằm ngoài khoảng SL–TP1 của plan")
        entry_ref = _entry_price(direction, entry_thap, entry_cao)
        plan_stale = False
    elif direction == "LONG":
        # LONG: entry at the upper edge to fill faster.
        entry_ref = _entry_price("LONG", entry_thap, entry_cao)
        plan_stale = real_now >= tp1 or real_now <= sl
    else:
        # SHORT: entry at the lower edge to fill faster.
        entry_ref = _entry_price("SHORT", entry_thap, entry_cao)
        plan_stale = real_now <= tp1 or real_now >= sl
    if plan_stale:
        # The real price has moved outside the SL–TP1 pair: the plan is void — do not leave an orphan order.
        return _abort("giá thật đã chạy ra ngoài SL/TP1 của plan (hết hiệu lực)")

    exec_symbol = symbol
    entry_price = entry_ref if entry_ref is not None else real_now

    # The session config is entered in USDT (notional) instead of coin amount.
    #   Spot:    10 USDT → buy 10 USDT worth of ETH, NO leverage.
    #   Futures: 10 USDT x leverage 20 → a 200 USDT position worth of ETH.
    # Convert to coin amount HERE so the executor keeps every LOT_SIZE / minNotional check
    # on exactly the unit it sends to the exchange.
    if mode == "futures":
        notional_usdt = qty * (leverage or 1)
    else:
        notional_usdt = qty
    if entry_price <= 0:
        return _abort(f"giá tham chiếu không hợp lệ: {entry_price}")
    if mode == "futures":
        from execution import executor as _exec_sl

        sl_dist_pct = abs(float(entry_price) - float(sl)) / float(entry_price)
        if sl_dist_pct > _exec_sl.FUTURES_MAX_SL_DISTANCE_PCT + 1e-9:
            return _abort(
                f"khoảng cách SL cách Entry ({sl_dist_pct * 100:.2f}%) vượt ngưỡng tối đa "
                f"{_exec_sl.FUTURES_MAX_SL_DISTANCE_PCT * 100:g}% cho Futures"
            )
    qty_coins = notional_usdt / float(entry_price)

    # Check the MINIMUM USDT right here (before calling the exchange) so the cancel notice states
    # HOW MUCH TO ENTER. Do not leave the user with just a baffling "-4164 error", especially when
    # they have the OLD-style value "0.01 ETH" (now read as 0.01 USDT).
    # This calculation only reads cached filters, no extra request.
    min_info = None
    try:
        from execution import executor as _exec

        min_info = _exec.min_order_usdt(
            _exec.SPOT_API_BASE if mode == "spot" else _exec.FUTURES_API_BASE,
            exec_symbol, mode == "spot", leverage=leverage or 1, price=entry_price,
        )
    except Exception:
        min_info = None
    usdt_min = (min_info or {}).get("usdt_min")
    if isinstance(usdt_min, (int, float)) and usdt_min > 0 and qty < usdt_min:
        described = _describe_min_usdt(exec_symbol, mode, leverage, entry_price)
        return _abort(
            f"khối lượng {fmt(qty)} USDT quá nhỏ cho {symbol} — {described}\n"
            f"→ nhập số ≥ {_example_min_usdt(described)} USDT. "
            "Lưu ý: khối lượng bây giờ tính bằng USDT, KHÔNG phải số coin."
        )
    if not math.isfinite(qty_coins) or qty_coins <= 0:
        described = _describe_min_usdt(exec_symbol, mode, leverage, entry_price)
        return _abort(
            f"khối lượng {fmt(qty)} USDT quá nhỏ so với giá {fmt(entry_price)} — "
            f"không đủ tạo 1 đơn vị coin tối thiểu ({described})\n"
            f"→ nhập số ≥ {_example_min_usdt(described)} USDT. "
            "Lưu ý: khối lượng bây giờ tính bằng USDT, KHÔNG phải số coin."
        )

    # Record intent before placing order. Both markets use the *entry_* states because the entry
    # may be a LIMIT waiting to fill; Spot adds the OCO client IDs so a restart matches the right order list.
    qty = qty_coins
    requested_usdt = notional_usdt
    # The REAL initial margin of the resting entry order: notional / leverage = the
    # configured capital C, at EVERY leverage (Spot: the whole notional, leverage 1).
    # Persisted on the ledger row (`auto_scan_signals.entry_margin`) because the capital
    # layer must reserve what the exchange really locks — `required / 1.6` is only exact
    # at x20 (see specifications/UD/capital_invariant.md, HOLE 1).
    entry_margin_usdt = requested_usdt / max(1, int(leverage or 1))
    # The capital REQUIREMENT of THIS plan, frozen at placement:
    #   Futures: C × max(1, L × 5 %)      Spot: C
    # — the same `required_balance_usdt` the capital layer compares the wallet with. Persisted
    # as `auto_scan_signals.margin_target` (write-once) so the isolated-margin top-up has ONE
    # target for the life of the plan: a config edit after funding (qty 100 → 200) can neither
    # move it nor make the bot pump the position again (`specifications/UD/margin_topup.md`).
    margin_target_usdt = executor.required_balance_usdt(entry_margin_usdt, leverage, mode)
    tp2_plan = _num_or_none(plan.get("tp2"))
    tp_client_algo_id = f"{plan_id}-tp"
    tp2_client_algo_id = f"{plan_id}-tp2" if tp2_plan is not None else None
    sl_client_algo_id = f"{plan_id}-sl"
    sl2_client_algo_id = None
    entry_new_client_order_id = f"{plan_id}-e"
    is_spot = mode == "spot"
    submit_status = "entry_submitting"
    accepted_status = "entry_accepted"
    unknown_status = "entry_unknown"
    # Spot OCO client IDs — each OCO has its own list + above/below, never shared between plans.
    # `tp2_list_client_order_id` must be written IMMEDIATELY (not only once OCO-B is created) so
    # restart recovery can find OCO-B by listClientOrderId when the DB lacks orderListId.
    list_client_order_id = f"{plan_id}-list" if is_spot else None
    tp2_list_client_order_id = f"{plan_id}-list2" if is_spot and tp2_plan is not None else None
    above_client_order_id = f"{plan_id}-tp" if is_spot else None
    below_client_order_id = f"{plan_id}-sl" if is_spot else None
    tp2_above_client_order_id = f"{plan_id}-tp2" if is_spot and tp2_plan is not None else None
    tp2_below_client_order_id = f"{plan_id}-sl2" if is_spot and tp2_plan is not None else None

    await asyncio.to_thread(
        _upsert_intent,
        user_id=user_id,
        mode=mode,
        agent=agent_name,
        signal_symbol=symbol,
        exchange_symbol=exec_symbol,
        direction=direction,
        plan_id=plan_id,
        entry_new_client_order_id=entry_new_client_order_id,
        tp_client_algo_id=tp_client_algo_id,
        tp2_client_algo_id=tp2_client_algo_id,
        sl_client_algo_id=sl_client_algo_id,
        sl2_client_algo_id=sl2_client_algo_id,
        qty=requested_usdt,
        entry_margin=entry_margin_usdt,
        margin_target=margin_target_usdt,
        # The ENTRY leverage, frozen on the ledger row: the isolated-margin top-up derives a
        # missing `margin_target` from THIS, never from the current agent config.
        leverage=leverage or 0,
        entry_price=entry_price,
        tp1=float(tp1),
        tp2=tp2_plan,
        sl=float(sl),
        sl_original=sl_original,
        intent_status=submit_status,
        list_client_order_id=list_client_order_id,
        tp2_list_client_order_id=tp2_list_client_order_id,
        above_client_order_id=above_client_order_id,
        below_client_order_id=below_client_order_id,
        tp2_above_client_order_id=tp2_above_client_order_id,
        tp2_below_client_order_id=tp2_below_client_order_id,
    )

    if mode == "futures":
        try:
            # Kill leftover TP/SL from old/deleted plans on this symbol BEFORE opening a new
            # position — otherwise that stale conditional order can close this new position.
            from trading.protection import cancel_stale_futures_algos
            stale = await asyncio.to_thread(
                cancel_stale_futures_algos, user_id, exec_symbol, keys, {plan_id})
            if stale:
                print(f"[FUTURES_STALE_ALGO] {exec_symbol} hủy {len(stale)} TP/SL cũ "
                      f"trước khi đặt {plan_id}: {stale}", flush=True)
        except Exception as exc:
            print(f"[FUTURES_STALE_ALGO] {exec_symbol} kiểm tra TP/SL cũ lỗi: {exc}", flush=True)
    elif is_spot:
        try:
            # Same parity for Spot: drop bot OCOs left behind by old/deleted plans on this
            # symbol so they neither sell the new coins nor hold OCO slots.
            from trading.protection import cancel_stale_spot_ocos
            stale = await asyncio.to_thread(
                cancel_stale_spot_ocos, user_id, exec_symbol, keys, {plan_id})
            if stale:
                print(f"[SPOT_STALE_OCO] {exec_symbol} hủy {len(stale)} OCO cũ "
                      f"trước khi đặt {plan_id}: {stale}", flush=True)
        except Exception as exc:
            print(f"[SPOT_STALE_OCO] {exec_symbol} kiểm tra OCO cũ lỗi: {exc}", flush=True)

    def _place_plan_checked():
        with agent_selection_lock():
            if not agent_selection_allows(user_id, mode, symbol, expected_epoch):
                return None
            if mode == "futures":
                from core.analyze import _autoscan_manual_position_conflict
                conflict = _autoscan_manual_position_conflict(user_id, mode, exec_symbol)
                if conflict:
                    return {"_manual_conflict": conflict}
            return executor.place_plan(
                mode, exec_symbol, direction, float(entry_price),
                float(tp1), float(sl), qty, leverage or None, keys, plan_id,
                # tp2 → the executor splits by the ratio the user configured; None means TP1 takes the whole qty.
                tp2=tp2_plan,
                tp1_share=tp1_share,
                # Futures protection is attached only after Binance confirms entry fill.
                defer_futures_protection=(mode == "futures"),
                limit_entry=(mode == "spot"),
            )

    try:
        result = await asyncio.to_thread(_place_plan_checked)
        if result is None:
            return _abort("Agent đã bị tắt trước khi lệnh được gửi — không đặt lệnh.")
        if isinstance(result, dict) and result.get("_manual_conflict"):
            conflict_msg = str(result["_manual_conflict"])
            def _drop_unsent_submitting():
                from core.analyze import DB_PATH as _db_path, sqlite3 as _sqlite3
                with _sqlite3.connect(_db_path) as conn:
                    conn.execute(
                        "DELETE FROM auto_scan_signals WHERE user_id=? AND mode=? AND plan_id=? "
                        "AND intent_status='entry_submitting' AND entry_order_id IS NULL",
                        (user_id, mode, plan_id),
                    )
                    conn.commit()
            await asyncio.to_thread(_drop_unsent_submitting)
            block_txt, abort_info = _abort(
                f"Phát hiện vị thế/lệnh thủ công ngay trước khi gửi lệnh ({conflict_msg}) — không đặt lệnh."
            )
            abort_info["manual_conflict"] = True
            return block_txt, abort_info
    except executor.ExecutorError as exc:
        # -1000 = network error wrapped by the executor: the order may have been sent before the connection dropped.
        await asyncio.to_thread(
            _upsert_intent,
            user_id=user_id,
            mode=mode,
            agent=agent_name,
            signal_symbol=symbol,
            exchange_symbol=exec_symbol,
            direction=direction,
            plan_id=plan_id,
            entry_new_client_order_id=entry_new_client_order_id,
            tp_client_algo_id=tp_client_algo_id,
            tp2_client_algo_id=tp2_client_algo_id,
            sl_client_algo_id=sl_client_algo_id,
            sl2_client_algo_id=sl2_client_algo_id,
            qty=requested_usdt,
            entry_margin=entry_margin_usdt,
            margin_target=margin_target_usdt,
            # The ENTRY leverage, frozen on the ledger row: the isolated-margin top-up derives
            # a missing `margin_target` from THIS, never from the current agent config.
            leverage=leverage or 0,
            entry_price=entry_price,
            tp1=float(tp1),
            tp2=tp2_plan,
            sl=float(sl),
            sl_original=sl_original,
            # Any exception after the intent row exists is uncertain: the order
            # may have reached Binance. Keep it recoverable (never "failed")
            # so recovery queries the clientOrderId and protects/cancels it.
            intent_status=unknown_status,
            list_client_order_id=list_client_order_id,
        tp2_list_client_order_id=tp2_list_client_order_id,
            above_client_order_id=above_client_order_id,
            below_client_order_id=below_client_order_id,
            tp2_above_client_order_id=tp2_above_client_order_id,
            tp2_below_client_order_id=tp2_below_client_order_id,
        )
        return _abort(f"mã {exc.code}: {exc.msg}", uncertain=True)
    except Exception as exc:  # unexpected error — unknown whether the order reached the exchange
        await asyncio.to_thread(
            _upsert_intent,
            user_id=user_id,
            mode=mode,
            agent=agent_name,
            signal_symbol=symbol,
            exchange_symbol=exec_symbol,
            direction=direction,
            plan_id=plan_id,
            entry_new_client_order_id=entry_new_client_order_id,
            tp_client_algo_id=tp_client_algo_id,
            tp2_client_algo_id=tp2_client_algo_id,
            sl_client_algo_id=sl_client_algo_id,
            sl2_client_algo_id=sl2_client_algo_id,
            qty=requested_usdt,
            entry_margin=entry_margin_usdt,
            margin_target=margin_target_usdt,
            # The ENTRY leverage, frozen on the ledger row: the isolated-margin top-up derives
            # a missing `margin_target` from THIS, never from the current agent config.
            leverage=leverage or 0,
            entry_price=entry_price,
            tp1=float(tp1),
            tp2=tp2_plan,
            sl=float(sl),
            sl_original=sl_original,
            intent_status=unknown_status,
            list_client_order_id=list_client_order_id,
        tp2_list_client_order_id=tp2_list_client_order_id,
            above_client_order_id=above_client_order_id,
            below_client_order_id=below_client_order_id,
            tp2_above_client_order_id=tp2_above_client_order_id,
            tp2_below_client_order_id=tp2_below_client_order_id,
        )
        return _abort(str(exc), uncertain=True)

    if not agent_selection_allows(user_id, mode, symbol, expected_epoch):
        entry_order_id = result.get("entry_order_id")
        cancel_ok = False
        try:
            if entry_order_id:
                if mode == "futures":
                    cancel_res = executor.cancel_futures_entry_remainder(
                        keys, exec_symbol, entry_order_id)
                else:
                    cancel_res = executor.cancel_spot_entry_remainder(
                        keys, exec_symbol, entry_order_id)
                cancel_ok = bool(cancel_res.get("confirmed"))
        except Exception as exc:
            print(f"[AGENT_SELECTION_RACE] cancel failed user={user_id} plan={plan_id}: {exc}",
                  flush=True)
        return _abort(
            "Agent đã bị tắt trong lúc đặt lệnh — "
            + ("đã hủy entry vừa tạo." if cancel_ok else "không xác định được entry vừa tạo, kiểm tra GUI."),
            uncertain=not cancel_ok,
        )

    # Final state: spot filled + OCO attached → protected (partial → partially_protected);
    # futures entry accepted by the exchange → entry_accepted (protection comes right with place_plan).
    used_plan = result.get("plan_id") or plan_id
    # entry_unknown: NOTHING is confirmed on the exchange (the read failed), so the full qty must
    # not be recorded as executedQty — the ledger would look like a completed entry.
    exec_qty = (None if result.get("entry_unknown")
                else result.get("executed") or result.get("qty"))
    fee_qty = result.get("fee_qty")
    fee_asset = result.get("fee_asset")
    sellable_qty = result.get("sellable_qty")
    if is_spot:
        if result.get("protected"):
            final_status = "partially_protected" if result.get("tp2_closed") else "protected"
        else:
            # not fully filled / protection cannot be determined → let recovery reconcile it later
            final_status = accepted_status
    elif result.get("entry_unknown"):
        # The executor could not read the entry order NOR the position: the entry is NOT
        # confirmed placed → keep the plan in the LIVE "entry_unknown" state so the
        # protection loop re-checks it and the capital stays committed (never "placed",
        # never freed as if the plan were flat).
        final_status = unknown_status
    else:
        final_status = "entry_accepted" if result.get("protection_pending") else "placed"

    # Executor may bump the plan after a duplicate clientOrderId. Update the
    # ledger arguments to the actual exchange identifiers before the final upsert.
    entry_new_client_order_id = f"{used_plan}-e"
    tp_client_algo_id = f"{used_plan}-tp"
    tp2_client_algo_id = f"{used_plan}-tp2" if tp2_plan is not None else None
    sl_client_algo_id = f"{used_plan}-sl"
    sl2_client_algo_id = None
    list_client_order_id = f"{used_plan}-list" if is_spot else None
    tp2_list_client_order_id = f"{used_plan}-list2" if is_spot and tp2_plan is not None else None
    above_client_order_id = f"{used_plan}-tp" if is_spot else None
    below_client_order_id = f"{used_plan}-sl" if is_spot else None
    tp2_above_client_order_id = f"{used_plan}-tp2" if is_spot and tp2_plan is not None else None
    tp2_below_client_order_id = f"{used_plan}-sl2" if is_spot and tp2_plan is not None else None

    await asyncio.to_thread(
        _upsert_intent,
        user_id=user_id,
        mode=mode,
        agent=agent_name,
        signal_symbol=symbol,
        exchange_symbol=exec_symbol,
        direction=direction,
        plan_id=plan_id,
        entry_new_client_order_id=entry_new_client_order_id,
        tp_client_algo_id=tp_client_algo_id,
        tp2_client_algo_id=tp2_client_algo_id,
        sl_client_algo_id=sl_client_algo_id,
        sl2_client_algo_id=sl2_client_algo_id,
        qty=requested_usdt,
        entry_margin=entry_margin_usdt,
        margin_target=margin_target_usdt,
        # The ENTRY leverage, frozen on the ledger row: the isolated-margin top-up derives a
        # missing `margin_target` from THIS, never from the current agent config.
        leverage=leverage or 0,
        entry_price=entry_price,
        tp1=float(tp1),
        tp2=tp2_plan,
        sl=float(sl),
        sl_original=sl_original,
        intent_status=final_status,
        list_client_order_id=list_client_order_id,
        tp2_list_client_order_id=tp2_list_client_order_id,
        above_client_order_id=above_client_order_id,
        below_client_order_id=below_client_order_id,
        tp2_above_client_order_id=tp2_above_client_order_id,
        tp2_below_client_order_id=tp2_below_client_order_id,
        executed_qty=float(exec_qty) if exec_qty is not None else None,
        fee_qty=float(fee_qty) if fee_qty is not None else None,
        fee_asset=fee_asset,
        sellable_qty=float(sellable_qty) if sellable_qty is not None else None,
    )

    if mode == "futures":
        try:
            from streams.futures_user_stream import ensure_futures_user_stream
            ensure_futures_user_stream(user_id, keys)
        except Exception as exc:
            # REST placement succeeded; stream failure must not turn a successful
            # order into an aborted plan. Reconciliation will retry it later.
            print(f"[FUTURES_STREAM] user={user_id} start failed: {exc}", flush=True)
    elif is_spot:
        try:
            from streams.spot_user_stream import ensure_spot_user_stream
            ensure_spot_user_stream(user_id, keys)
        except Exception as exc:
            # REST placement succeeded; stream failure must not turn a successful
            # order into an aborted plan. Reconciliation will retry it later.
            print(f"[SPOT_STREAM] user={user_id} start failed: {exc}", flush=True)
    # The session config is USDT → store the position value in the ledger too so the P/L report shows
    # exactly what the user entered (not the coin amount after dividing by the price).
    result["notional_usdt"] = requested_usdt
    result["qty_usdt_config"] = qty_usdt_config
    result["agent"] = agent_name
    # The block is deliberately short — the full orderId/algoId live in the DB ledger.
    lines = ["", f"{FILLED} ĐÃ ĐẶT LỆNH TỰ ĐỘNG:"]
    lev_note = f" | đòn bẩy x{leverage}" if mode == "futures" and leverage else ""
    # The session config is USDT, so report the position value first, then the corresponding coin amount.
    lines.append(
        f"{CAPITAL} Plan: {used_plan} | {fmt(requested_usdt)} USDT"
        f"{lev_note} → {fmt(result.get('qty'))} {symbol}"
    )
    if result.get("qty_tp2"):
        # The plan has 2 take-profit levels → state the ratio so the user knows how the order is split.
        lines.append(
            f"{TP1} Chốt lời: {fmt(result.get('qty_tp1'))} @ TP1 {fmt(tp1)} "
            f"+ {fmt(result.get('qty_tp2'))} @ TP2 {fmt(plan.get('tp2'))} | "
            f"SL1 {fmt(sl)} cho {fmt(result.get('sl1_qty', result.get('qty_tp1')))} + "
            f"SL2 {fmt(sl)} cho {fmt(result.get('sl2_qty', result.get('qty_tp2')))}"
        )
    if mode == "spot" and not result.get("filled"):
        status = result.get("status", "?")
        executed = float(result.get("executed") or 0)
        if result.get("protected"):
            lines.append(
                f"{PENDING} Lệnh {status} (đã khớp {fmt(executed)}) — ĐÃ gắn TP/SL cho phần đã khớp; "
                "phần còn lại vẫn chờ như futures."
            )
        else:
            lines.append(
                f"{PENDING} Lệnh mua {status} — lệnh GTC đang treo chờ giá về vùng Entry "
                "(giống futures, KHÔNG bị hủy sau vài giây). TP/SL sẽ gắn NGAY khi khớp."
            )
    if mode == "futures" and result.get("entry_unknown"):
        lines.append(
            f"{UNKNOWN} CHƯA XÁC ĐỊNH được trạng thái entry Futures trên sàn (đọc lệnh lỗi) — "
            "KHÔNG coi là đã khớp và KHÔNG coi là đã hủy. Bot vẫn theo dõi plan này: "
            "khi đọc lại được, TP/SL sẽ gắn ngay nếu đã khớp (hoặc entry sẽ được hủy nếu chưa khớp)."
        )
    elif mode == "futures" and result.get("protection_pending"):
        entry_status = str(result.get("entry_status") or "NEW").upper()
        lines.append(
            f"{PENDING} Entry Futures {entry_status} — TP/SL CHƯA đặt khi entry chưa khớp; "
            "bot đang theo dõi liên tục và sẽ gắn ngay sau khi Binance xác nhận khớp."
        )
    return (
        "\n" + "\n".join(lines),
        {
            "status": "placed",
            "order": result,
            "leverage": leverage,
            "notional_usdt": requested_usdt,
            "qty_usdt_config": qty_usdt_config,
            "agent": agent_name,
        },
    )
