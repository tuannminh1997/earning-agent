"""Order-placement helpers (moved verbatim out of binance_executor).

Futures entry + TP/SL algo placement, spot market/limit entries with OCO attachment,
position-margin top-up and the pending / TTL entry-order cancel helpers.

Everything that stays behind in ``binance_executor`` (``ExecutorError``, the
``FUTURES_API_BASE`` / ``SPOT_API_BASE`` and TTL constants, ``signed_request``,
``_market_filters``, ``_fmt``, ``_floor_to``, ``_detect_hedge``, ``_post_oco``, ...) is
imported lazily inside the function bodies.  That keeps the circular import out of
module load and, more importantly, keeps ``monkeypatch.setattr(binance_executor, ...)``
working: the moved helpers still resolve those names through binance_executor at
call time.
"""
import math
import time


# ─── Protection-failure read retry (money-critical) ───────────────────────────
# When TP/SL placement fails the entry may already have filled (price ran through the
# entry zone), so the executed quantity decides between "close the position" and
# "cancel the unfilled entry". One failed read is usually a transient proxy/network
# hiccup, so BOTH endpoints are re-read before the fill state is declared UNKNOWN:
# 3 attempts × ~1s ≈ <5s of added latency in the worst case.
_PROTECTION_FILL_RETRY_ATTEMPTS = 3
_PROTECTION_FILL_RETRY_SLEEP = 1.0


# ─── Position margin ──────────────────────────────────────────────────────────

def add_isolated_position_margin(keys: tuple[str, str], symbol: str,
                                 position_side: str, amount: float) -> dict:
    """POST /fapi/v1/positionMargin type=1 — fund an ISOLATED position.

    Only increases `isolatedWallet` → the liquidation price moves AWAY (gives room); positionAmt does NOT
    change. positionSide: LONG/SHORT in hedge mode, BOTH in one-way.
    """
    from execution.executor import FUTURES_API_BASE, _fmt, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    amount = float(amount)
    if not math.isfinite(amount) or amount <= 0:
        return {"ok": False, "reason": f"amount không hợp lệ: {amount}"}
    params = {
        "symbol": str(symbol).upper(),
        "positionSide": str(position_side or "BOTH"),
        "type": 1,
        "amount": _fmt(amount),
    }
    data = signed_request(FUTURES_API_BASE, api_key, secret, "POST",
                          "/fapi/v1/positionMargin", params)
    return {"ok": True, "raw": data}


# ─── Order sizing / plan ids / soft cancels ────────────────────────────────────

def split_tp_qty(qty: float, step: float, tp1_share: float | None = None) -> tuple[float, float]:
    """Split qty into (qty_tp1, qty_tp2) by the session's TP1 ratio.

    - The total ALWAYS equals qty (tp2 = qty - tp1) → no position skew, no coin left behind.
    - Both must be stepSize multiples: otherwise the exchange returns -1111 "Precision is over
      the maximum defined for this asset" (seen in practice with 0.0066 at step=0.001).
    - share=0 → 0% TP1 / 100% TP2; share=1 → 100% TP1.
    - qty too small to split (tp1 becomes 0) → return (qty, 0.0) to put everything into TP1.
    """
    from execution.executor import DEFAULT_TP1_SHARE, ExecutorError, _floor_to  # lazy: circular-import guard
    if qty <= 0:
        return qty, 0.0
    # Floor by step ourselves: 0.0075 at step 0.001 is not a multiple → split out 0.0025 (bad precision,
    # the exchange returns -1111). Round to 10 digits to kill floating-point noise (0.023-0.016 = 0.006999999...).
    qty = round(_floor_to(qty, step), 10) if step > 0 else round(qty, 10)
    try:
        share = DEFAULT_TP1_SHARE if tp1_share is None else float(tp1_share)
    except (TypeError, ValueError) as exc:
        raise ExecutorError(-1100, f"tỷ lệ TP1 không hợp lệ: {tp1_share!r}") from exc
    if not math.isfinite(share) or not (0.0 <= share <= 1.0):
        raise ExecutorError(-1100, f"tỷ lệ TP1 không hợp lệ: {share}")
    if share == 0:
        return 0.0, qty
    q1 = round(_floor_to(qty * share, step), 10)
    if q1 <= 0 or (step > 0 and q1 < step):
        return qty, 0.0
    q2 = round(qty - q1, 10)  # qty and q1 are both step multiples → q2 is also a step multiple
    if q2 <= 0:
        return qty, 0.0
    return q1, q2


def _bump_plan_id(plan_id: str) -> str:
    """futu-eth-3 -> futu-eth-4 (avoids clientOrderId collisions with the previous session's pending orders)."""
    head, _, tail = plan_id.rpartition("-")
    try:
        return f"{head}-{int(tail) + 1}"
    except ValueError:
        return f"{plan_id}-2"


def _cancel_entry_soft(base: str, api_key: str, secret: str, symbol: str, plan_id: str) -> None:
    """Best-effort cancel of the entry order by clientOrderId when unsure whether the request reached the exchange.
    All errors are swallowed — this is only an extra cleanup step and must not mask the original error."""
    from execution.executor import signed_request  # lazy: circular-import guard
    try:
        signed_request(base, api_key, secret, "DELETE", "/fapi/v1/order",
                       {"symbol": symbol, "origClientOrderId": f"{plan_id}-e"})
    except Exception:
        pass


def _cancel_entry_soft_spot(base: str, api_key: str, secret: str, symbol: str, plan_id: str) -> None:
    """Spot counterpart of _cancel_entry_soft (endpoint /api/v3/order)."""
    from execution.executor import signed_request  # lazy: circular-import guard
    try:
        signed_request(base, api_key, secret, "DELETE", "/api/v3/order",
                       {"symbol": symbol, "origClientOrderId": f"{plan_id}-e"})
    except Exception:
        pass


# ─── Futures ──────────────────────────────────────────────────────────────────

def _set_leverage(base: str, api_key: str, secret: str, symbol: str, leverage: int) -> None:
    from execution.executor import ExecutorError, signed_request  # lazy: circular-import guard
    try:
        signed_request(base, api_key, secret, "POST", "/fapi/v1/leverage",
                       {"symbol": symbol, "leverage": int(leverage)})
        return
    except ExecutorError as exc:
        # Re-query current leverage: if the exchange already holds the requested leverage, allow;
        # otherwise block (never place an order with mismatched leverage).
        current = None
        try:
            rows = signed_request(base, api_key, secret, "GET", "/fapi/v2/positionRisk",
                                  {"symbol": symbol})
            items = rows.get("data") if isinstance(rows, dict) else rows
            if isinstance(items, dict):
                items = [items]
            for row in items or []:
                if row.get("symbol") == symbol:
                    current = int(float(row.get("leverage") or 0))
                    break
        except Exception:
            pass
        if current == int(leverage):
            return
        raise ExecutorError(
            exc.code,
            f"{exc.msg} — không set được đòn bẩy {leverage}x cho {symbol} "
            f"(sàn đang giữ {current if current is not None else '?'}x)",
        )


def place_futures_plan(
    symbol: str,
    direction: str,
    entry_price: float,
    tp1: float,
    sl: float,
    qty: float,
    leverage: int | None,
    keys: tuple[str, str],
    plan_id: str,
    tp2: float | None = None,
    tp1_share: float | None = None,
    defer_protection: bool = True,
) -> dict:
    """Place a futures LIMIT entry and optionally defer TP/SL until it fills.

    The live bot passes ``defer_protection=True`` because Binance conditional
    orders are independent from a LIMIT entry and can otherwise act on an
    existing aggregate position before the new entry is filled.

    - No tp2: TP1 = the entire qty.
    - With tp2: TP1/SL1 and TP2/SL2 split by the same ratio; both SL1 and SL2 use the same
      buffered SL.
    - Futures fees are charged in USDT (not deducted from qty) → no effect on the TP/SL quantities.
    """
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, FUTURES_API_BASE, FUTURES_MAX_SL_DISTANCE_PCT, _ceil_to, _detect_hedge,
        _floor_to, _fmt, _market_filters, _safe_log, open_futures_algo_orders, signed_request,
    )
    if entry_price > 0 and sl is not None and float(sl) > 0:
        sl_dist_pct = abs(float(entry_price) - float(sl)) / float(entry_price)
        if sl_dist_pct > FUTURES_MAX_SL_DISTANCE_PCT + 1e-9:
            raise ExecutorError(
                -2021,
                f"khoảng cách SL cách Entry ({sl_dist_pct * 100:.2f}%) vượt ngưỡng tối đa "
                f"{FUTURES_MAX_SL_DISTANCE_PCT * 100:g}% cho Futures — hủy lệnh",
            )
    base, (api_key, secret) = FUTURES_API_BASE, keys
    flt = _market_filters(base, api_key, secret, symbol, spot=False)
    qty = _floor_to(qty, flt["step"])
    price = _floor_to(entry_price, flt["tick"])
    if qty <= 0:
        raise ExecutorError(-4164, f"khối lượng {qty} bị làm tròn về 0 theo step {flt['step']}")
    if flt["min_notional"] and qty * price < flt["min_notional"]:
        raise ExecutorError(
            -4164,
            f"notional {qty * price:.4g} < tối thiểu {flt['min_notional']:g} USDT — tăng khối lượng",
        )
    # Split by the session ratio — round by stepSize here to avoid -1111 when sending the order.
    qty_tp1, qty_tp2 = split_tp_qty(qty, flt["step"], tp1_share=tp1_share)
    has_tp2 = tp2 is not None and qty_tp2 > 0
    if leverage:
        _set_leverage(base, api_key, secret, symbol, int(leverage))
    # If a symbol's margin asset differs from USDT, enable Multi-Assets Mode so the USDT pool
    # counts as collateral; enabling it the first time works, re-enabling reports "no need" (ignored).
    if flt.get("margin_asset") and flt["margin_asset"] != "USDT":
        try:
            signed_request(base, api_key, secret, "POST", "/fapi/v1/multiAssetsMargin",
                           {"multiAssetsMargin": "true"})
        except ExecutorError:
            pass
    hedge = _detect_hedge(base, api_key, secret)

    # One-way mode has only one net position per symbol. A new SHORT
    # plan must not accidentally reduce/reverse the aggregate LONG of other plans (or
    # vice versa). Only Hedge Mode allows LONG and SHORT to coexist.
    if not hedge:
        try:
            positions = signed_request(base, api_key, secret, "GET", "/fapi/v2/positionRisk",
                                       {"symbol": symbol})
            positions = positions.get("data") if isinstance(positions, dict) else positions
            if isinstance(positions, dict):
                positions = [positions]
            net_qty = 0.0
            for pos in positions or []:
                if pos.get("symbol") == symbol and str(pos.get("positionSide") or "BOTH") == "BOTH":
                    net_qty += float(pos.get("positionAmt") or 0)
            if (direction == "LONG" and net_qty < 0) or (direction == "SHORT" and net_qty > 0):
                raise ExecutorError(
                    -4061,
                    f"không đặt {direction}: account đang One-way và {symbol} có vị thế ngược chiều "
                    f"({net_qty:g}); bật Hedge Mode hoặc đóng vị thế trước",
                )
        except ExecutorError:
            raise
        except Exception as exc:
            raise ExecutorError(-1000, f"không xác định được vị thế One-way của {symbol}: {exc}")

    side = "BUY" if direction == "LONG" else "SELL"
    close_side = "SELL" if side == "BUY" else "BUY"
    pos_side = direction if hedge else "BOTH"

    # Entry limit — avoid clientOrderId collisions by bumping the plan's sequence number.
    used_plan = plan_id
    entry_resp = None
    entry_time_ms = int(time.time() * 1000)
    for _ in range(6):
        try:
            entry_resp = signed_request(base, api_key, secret, "POST", "/fapi/v1/order", {
                "symbol": symbol, "side": side, "type": "LIMIT",
                "timeInForce": "GTC", "quantity": _fmt(qty), "price": _fmt(price),
                "positionSide": pos_side,
                "newClientOrderId": f"{used_plan}-e",
            })
            break
        except ExecutorError as exc:
            if exc.code == -2010 and "duplicate" in exc.msg.lower():
                # A LIMIT entry resent with a new coid does not create a position right away (not filled),
                # but can still leave an ORPHAN pending order. Ask the exchange about the old order first: it exists → use
                # it; only change the coid if it does not.
                existing = None
                try:
                    existing = signed_request(base, api_key, secret, "GET", "/fapi/v1/order", {
                        "symbol": symbol, "origClientOrderId": f"{used_plan}-e",
                    })
                except ExecutorError as lookup_exc:
                    if lookup_exc.code == -2011:
                        existing = None
                    else:
                        raise ExecutorError(
                            -1000,
                            f"coid {used_plan}-e bị trùng nhưng không xác minh được lệnh cũ "
                            f"({lookup_exc.code}) — KHÔNG đặt LIMIT mới để tránh lệnh trùng.",
                        ) from lookup_exc
                if existing:
                    _safe_log(f"[FUTURES_LIMIT] {used_plan} coid da ton tai — dung lai lenh cu "
                              f"{existing.get('orderId')} thay vi treo lenh moi")
                    entry_resp = existing
                    break
                used_plan = _bump_plan_id(used_plan)
                continue
            # Other errors (network/permissions/bad params): the request MAY have reached the exchange
            # (e.g. timeout on the send step) → best-effort cancel by clientOrderId, then re-raise,
            # so no orphan entry hangs that we know nothing about.
            if exc.code == -1000:
                _cancel_entry_soft(base, api_key, secret, symbol, used_plan)
            raise
    if entry_resp is None:
        raise ExecutorError(-2010, "không tạo được entry sau 6 lần chống trùng clientOrderId")

    # A futures LIMIT entry is independent from conditional TP/SL orders on
    # Binance.  If we arm them while this entry is still NEW, a reduce-only TP
    # can close an older aggregate position on the same symbol.  The live bot
    # therefore uses this mode: return the entry first, then recovery/watcher
    # attaches protection only after the entry is FILLED.
    if defer_protection:
        return {
            "plan_id": used_plan,
            "entry_order_id": entry_resp.get("orderId"),
            "entry_time_ms": entry_time_ms,
            "tp_algo_id": None,
            "tp2_algo_id": None,
            "sl_algo_id": None,
            "sl2_algo_id": None,
            # Only record tp_client_algo_id when the TP1 leg is actually placed (matches sl_client_algo_id).
            "tp_client_algo_id": (f"{used_plan}-tp" if (not has_tp2 or qty_tp1 > 0) else None),
            "tp2_client_algo_id": (f"{used_plan}-tp2" if has_tp2 else None),
            "sl_client_algo_id": (f"{used_plan}-sl" if (not has_tp2 or qty_tp1 > 0) else None),
            "sl2_client_algo_id": (f"{used_plan}-sl2" if has_tp2 else None),
            "qty": qty,
            "qty_tp1": (qty_tp1 if has_tp2 else qty),
            "qty_tp2": (qty_tp2 if has_tp2 else 0.0),
            "entry_price": price,
            "hedge": hedge,
            "protection_pending": True,
            "entry_status": str(entry_resp.get("status") or "NEW").upper(),
            "executed": float(entry_resp.get("executedQty") or 0),
        }

    def _algo(order_type: str, trigger: float, coid: str, algo_qty: float) -> int:
        # For SHORT, SL sits above Entry: rounding down pulls SL closer to Entry.
        # Round up so tickSize does not shrink the SL distance.
        trigger_price = (
            _ceil_to(trigger, flt["tick"])
            if order_type == "STOP_MARKET" and direction == "SHORT"
            else _floor_to(trigger, flt["tick"])
        )
        params = {
            "symbol": symbol, "side": close_side, "type": order_type,
            "algoType": "CONDITIONAL",
            "triggerPrice": _fmt(trigger_price),
            "quantity": _fmt(algo_qty),
            "positionSide": pos_side,
            "workingType": "CONTRACT_PRICE",
            "clientAlgoId": coid,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        try:
            resp = signed_request(base, api_key, secret, "POST", "/fapi/v1/algoOrder", params)
        except ExecutorError as exc:
            # The POST may have succeeded but its response can be lost. Query
            # by clientAlgoId before treating the attach as failed.
            try:
                refreshed = open_futures_algo_orders(keys, symbol) or []
                for item in refreshed:
                    if str(item.get("clientAlgoId") or "") == coid and item.get("algoId"):
                        return int(item["algoId"])
            except Exception:
                pass
            raise exc
        # A response missing `algoId` (an indeterminate exchange/proxy error) must raise ExecutorError so
        # the orphan-cleanup branch below can still remove the algos that were created. A raw KeyError would exit
        # the function and skip all cleanup → entry orphaned with no TP/SL.
        algo_id = (resp or {}).get("algoId")
        if not algo_id:
            raise ExecutorError(-1000, "algoOrder không trả algoId — không thể đặt TP/SL")
        return int(algo_id)

    tp_algo = None
    tp2_algo = None
    sl_algo = None
    sl2_algo = None
    try:
        # No tp2 → TP1 and SL must cover the ENTIRE qty.
        if not has_tp2 or qty_tp1 > 0:
            tp_algo = _algo("TAKE_PROFIT_MARKET", tp1, f"{used_plan}-tp", qty_tp1 if has_tp2 else qty)
        if has_tp2:
            tp2_algo = _algo("TAKE_PROFIT_MARKET", float(tp2), f"{used_plan}-tp2", qty_tp2)
        # Each tranche is protected by its own SL at the same buffered price.
        sl_algo = (
            _algo("STOP_MARKET", sl, f"{used_plan}-sl",
                  qty_tp1 if has_tp2 else qty)
            if (not has_tp2 or qty_tp1 > 0) else None
        )
        if has_tp2:
            sl2_algo = (
                _algo("STOP_MARKET", sl, f"{used_plan}-sl2", qty_tp2)
                if qty_tp2 > 0 else None
            )
    except ExecutorError as exc:
        # The entry may have filled in the flash window before the TP/SL failed
        # (price ran through the entry zone) → can no longer cancel. Ask the exchange again: how much did the entry
        # fill? If it filled → CLOSE THE POSITION at market immediately — never leave a naked
        # position without TP/SL. If not filled → cancel the entry, no orphan order left.

        # Remove the algos that were created (TP placed but SL failed) — if left, it stays ARMED and will
        # fire later, silently closing the user's future position on the same symbol.
        for orphan_algo in (tp_algo, tp2_algo, sl_algo, sl2_algo):
            if not orphan_algo:
                continue
            try:
                signed_request(base, api_key, secret, "DELETE", "/fapi/v1/algoOrder",
                               {"symbol": symbol, "algoId": orphan_algo})
            except Exception:
                pass

        # RETRY before deciding anything: the wrong conclusion here is a naked position.
        executed = 0.0
        entry_read_ok = False
        entry_read_err = None
        for attempt in range(1, _PROTECTION_FILL_RETRY_ATTEMPTS + 1):
            try:
                info = signed_request(base, api_key, secret, "GET", "/fapi/v1/order",
                                      {"symbol": symbol, "orderId": entry_resp.get("orderId")})
                executed = float(info.get("executedQty") or 0)
                entry_read_ok = True
                break
            except Exception as read_exc:
                entry_read_err = read_exc
                _safe_log(f"[PROTECTION_FILL_RETRY] attempt={attempt} sym={symbol} "
                          f"plan={used_plan} đọc entry lỗi: {read_exc}")
                if attempt < _PROTECTION_FILL_RETRY_ATTEMPTS:
                    time.sleep(_PROTECTION_FILL_RETRY_SLEEP)
        position_read_ok = entry_read_ok
        if not entry_read_ok:
            # FAIL-CLOSED: an unreadable entry status is NOT proof that the entry did not
            # fill. Falling back to 0.0 here would cancel the entry and walk away, leaving
            # a filled position with no TP/SL (naked). /fapi/v2/positionRisk is a separate
            # endpoint, so read the real position quantity from there before deciding.
            executed = 0.0
            position_read_ok = False
            from execution.executor import futures_position_qty  # lazy: circular-import guard
            for attempt in range(1, _PROTECTION_FILL_RETRY_ATTEMPTS + 1):
                try:
                    executed = max(0.0, float(futures_position_qty(keys, symbol, direction) or 0.0))
                    position_read_ok = True
                    break
                except Exception as pos_exc:
                    executed = 0.0
                    _safe_log(f"[PROTECTION_FILL_RETRY] attempt={attempt} sym={symbol} "
                              f"plan={used_plan} đọc positionRisk lỗi: {pos_exc}")
                    if attempt < _PROTECTION_FILL_RETRY_ATTEMPTS:
                        time.sleep(_PROTECTION_FILL_RETRY_SLEEP)
            if position_read_ok:
                _safe_log(f"[PROTECTION_FILL_UNKNOWN] {symbol} {used_plan}: không đọc được trạng thái "
                          f"entry ({entry_read_err}) — positionRisk trả {executed:g}, dùng số của sàn")
        if not position_read_ok:
            # BOTH endpoints are unreadable after every retry. Do NOT cancel the entry (it may
            # be filling right now) and do NOT raise: a raise ends the plan and NOTHING then
            # watches that symbol. Persist an explicit marker instead, so the periodic
            # protection loop re-reads the order + position every cycle until the state is
            # known (and attaches TP/SL / closes as soon as a position shows up).
            entry_coid = f"{used_plan}-e"
            note = (f"PROTECTION_PENDING entry_unknown: không đọc được entry lẫn positionRisk "
                    f"(entry coid {entry_coid}) — protect loop kiểm tra lại mỗi vòng")
            marked = 0
            try:
                from core.analyze_store import (  # lazy: keeps execution free of core imports at load time
                    mark_futures_protection_pending,
                )
                marked = mark_futures_protection_pending(
                    used_plan, note,
                    entry_client_order_ids=(entry_coid, f"{plan_id}-e"),
                )
            except Exception as mark_exc:
                _safe_log(f"[PROTECTION_UNKNOWN] {symbol} {used_plan}: không ghi được marker: {mark_exc}")
            _safe_log(f"[PROTECTION_UNKNOWN] plan={used_plan} sym={symbol} — entry state "
                      "unreadable, queued for the protect loop"
                      + ("" if marked else " (chưa có dòng ledger — caller sẽ ghi)"))
            return {
                "plan_id": used_plan,
                "entry_order_id": entry_resp.get("orderId"),
                "entry_time_ms": entry_time_ms,
                "tp_algo_id": None,
                "tp2_algo_id": None,
                "sl_algo_id": None,
                "sl2_algo_id": None,
                "tp_client_algo_id": f"{used_plan}-tp",
                "tp2_client_algo_id": (f"{used_plan}-tp2" if has_tp2 else None),
                "sl_client_algo_id": (f"{used_plan}-sl" if (not has_tp2 or qty_tp1 > 0) else None),
                "sl2_client_algo_id": (f"{used_plan}-sl2" if has_tp2 else None),
                "qty": qty,
                "qty_tp1": (qty_tp1 if has_tp2 else qty),
                "qty_tp2": (qty_tp2 if has_tp2 else 0.0),
                "entry_price": price,
                "hedge": hedge,
                # Protection is still pending AND the entry state is unknown: the caller must
                # not report "order placed" (nor free the reserved capital as if flat).
                "protection_pending": True,
                "entry_unknown": True,
                "filled": False,
                "executed": 0.0,
                "status": "UNKNOWN",
                "entry_status": "UNKNOWN",
            }
        if executed > 0:
            # Cancel the UNFILLED part of the entry BEFORE closing the filled position — skipping this,
            # the rest of the LIMIT GTC fills later and creates a position with no TP/SL.
            remainder_left = executed + 1e-12 < qty
            if remainder_left:
                try:
                    signed_request(base, api_key, secret, "DELETE", "/fapi/v1/order",
                                   {"symbol": symbol, "orderId": entry_resp.get("orderId")})
                except Exception:
                    remainder_left = False
            # Either way the position MUST be closed — never left naked (account blown).
            close_coid = f"{used_plan}-xclose"[:36]
            close_params = {
                "symbol": symbol, "side": close_side, "type": "MARKET",
                "quantity": _fmt(executed), "positionSide": pos_side,
                "newClientOrderId": close_coid,
                **({} if hedge else {"reduceOnly": "true"}),
            }
            closed = False
            for _ in range(3):
                try:
                    signed_request(base, api_key, secret, "POST", "/fapi/v1/order", close_params)
                    closed = True
                    break
                except Exception:
                    try:
                        info = signed_request(base, api_key, secret, "GET", "/fapi/v1/order", {
                            "symbol": symbol, "origClientOrderId": close_coid,
                        })
                    except ExecutorError as lookup_exc:
                        if lookup_exc.code != -2011:
                            time.sleep(1)
                            continue
                    except Exception:
                        time.sleep(1)
                        continue
                    else:
                        if (str(info.get("status") or "").upper() in ("FILLED", "PARTIALLY_FILLED")
                                or float(info.get("executedQty") or 0) > 0):
                            closed = True
                            break
                    time.sleep(1)
            if closed:
                raise ExecutorError(
                    exc.code,
                    f"{exc.msg} — entry đã khớp {_fmt(executed)} nên ĐÃ ĐÓNG NGAY theo giá "
                    "thị trường (không gắn được TP/SL nên không giữ vị thế trần)"
                    + ("" if remainder_left else " — ⚠️ KHÔNG hủy được phần entry còn lại, "
                                                   "kiểm tra trên GUI")
                )
            raise ExecutorError(
                exc.code,
                f"{exc.msg} — ⚠️⚠️ entry đã khớp {_fmt(executed)} NHƯNG ĐÓNG THẤT BẠI sau 3 lần "
                "thử — VÀO GUI ĐÓNG NGAY, vị thế đang trần!",
            )
        # Not filled → cancel by orderId first, falling back to origClientOrderId.
        for cancel_params in (
            {"symbol": symbol, "orderId": entry_resp.get("orderId")},
            {"symbol": symbol, "origClientOrderId": f"{used_plan}-e"},
        ):
            try:
                signed_request(base, api_key, secret, "DELETE", "/fapi/v1/order", cancel_params)
                break
            except Exception:
                continue
        if not entry_read_ok:
            # The entry ORDER itself stayed unreadable after every retry, but positionRisk WAS
            # readable and says there is no position. The entry was cancelled above; say loudly
            # that the exchange-side order status was never confirmed.
            raise ExecutorError(
                exc.code,
                f"{exc.msg} — ⚠️ KHÔNG ĐỌC ĐƯỢC trạng thái entry ({symbol} {used_plan}): đã hủy "
                "entry (positionRisk xác nhận không có vị thế) nhưng trạng thái lệnh chưa xác "
                "định được — KIỂM TRA GUI ngay",
            )
        raise

    return {
        "plan_id": used_plan,
        "entry_order_id": entry_resp.get("orderId"),
        "entry_time_ms": entry_time_ms,
        "tp_algo_id": tp_algo,
        "tp2_algo_id": tp2_algo,
        "sl_algo_id": sl_algo,
        "sl2_algo_id": sl2_algo,
        "tp_client_algo_id": (f"{used_plan}-tp" if tp_algo else None),
        "tp2_client_algo_id": (f"{used_plan}-tp2" if has_tp2 else None),
        "sl_client_algo_id": (f"{used_plan}-sl" if sl_algo else None),
        "sl2_client_algo_id": (f"{used_plan}-sl2" if sl2_algo else None),
        "sl1_qty": qty_tp1 if has_tp2 else qty,
        "sl2_qty": qty_tp2 if has_tp2 else 0.0,
        "qty": qty,
        "qty_tp1": (qty_tp1 if has_tp2 else qty),
        "qty_tp2": (qty_tp2 if has_tp2 else 0.0),
        "entry_price": price,
        "hedge": hedge,
    }


def place_futures_protection(
    symbol: str, direction: str, tp1: float, sl: float, qty: float,
    keys: tuple[str, str], plan_id: str, tp2: float | None = None,
    tp1_share: float | None = None,
) -> dict:
    """Attach TP/SL for an already-filled futures entry.

    This function deliberately has no entry-placement side effect.  It is used
    by the fast watcher and REST recovery after the entry's executed quantity
    has been confirmed.  If any leg fails, already-created legs are removed and
    the caller can emergency-close the exact executed quantity.
    """
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, FUTURES_API_BASE, _ceil_to, _detect_hedge, _floor_to, _fmt, _market_filters,
        open_futures_algo_orders, signed_request,
    )
    base, (api_key, secret) = FUTURES_API_BASE, keys
    flt = _market_filters(base, api_key, secret, symbol, spot=False)
    qty = _floor_to(float(qty), flt["step"])
    if qty <= 0:
        raise ExecutorError(-4164, "entry đã khớp nhưng executedQty bằng 0")
    qty_tp1, qty_tp2 = split_tp_qty(qty, flt["step"], tp1_share=tp1_share)
    has_tp2 = tp2 is not None and qty_tp2 > 0
    hedge = _detect_hedge(base, api_key, secret)
    close_side = "SELL" if direction == "LONG" else "BUY"
    pos_side = direction if hedge else "BOTH"

    # A request may have reached Binance while the process timed out before it
    # wrote the returned algoId into SQLite.  Reconcile by clientAlgoId before
    # POSTing anything, otherwise recovery can create duplicate protection or
    # emergency-close a position that was already protected.
    existing_by_coid: dict[str, int] = {}
    try:
        open_algos = open_futures_algo_orders(keys, symbol)
        if open_algos is not None:
            existing_by_coid = {
                str(item.get("clientAlgoId")): int(item["algoId"])
                for item in open_algos
                if isinstance(item, dict) and item.get("clientAlgoId") and item.get("algoId")
            }
    except Exception:
        # An unreadable open-algo response is not proof that no algo exists.
        # Keep the legacy POST path for availability; duplicate responses are
        # still handled by the caller/recovery path.
        existing_by_coid = {}

    def _algo(order_type: str, trigger: float, coid: str, algo_qty: float) -> int:
        if coid in existing_by_coid:
            return existing_by_coid[coid]
        trigger_price = (
            _ceil_to(trigger, flt["tick"])
            if order_type == "STOP_MARKET" and direction == "SHORT"
            else _floor_to(trigger, flt["tick"])
        )
        params = {
            "symbol": symbol, "side": close_side, "type": order_type,
            "algoType": "CONDITIONAL", "triggerPrice": _fmt(trigger_price),
            "quantity": _fmt(algo_qty), "positionSide": pos_side,
            "workingType": "CONTRACT_PRICE", "clientAlgoId": coid,
        }
        if not hedge:
            params["reduceOnly"] = "true"
        try:
            resp = signed_request(base, api_key, secret, "POST", "/fapi/v1/algoOrder", params)
        except ExecutorError as exc:
            if exc.code == -4116:
                resolved = _find_open_algo_by_client_id(keys, symbol, coid)
                if resolved is not None:
                    return resolved
            raise
        algo_id = (resp or {}).get("algoId")
        if not algo_id:
            try:
                refreshed = open_futures_algo_orders(keys, symbol) or []
                for item in refreshed:
                    if str(item.get("clientAlgoId") or "") == coid and item.get("algoId"):
                        return int(item["algoId"])
            except Exception:
                pass
            raise ExecutorError(-1000, "algoOrder không trả algoId")
        return int(algo_id)

    created: list[int] = []
    try:
        tp_algo = _algo("TAKE_PROFIT_MARKET", tp1, f"{plan_id}-tp",
                        qty_tp1 if has_tp2 else qty) if (not has_tp2 or qty_tp1 > 0) else None
        if tp_algo:
            created.append(tp_algo)
        tp2_algo = _algo("TAKE_PROFIT_MARKET", float(tp2), f"{plan_id}-tp2", qty_tp2) if has_tp2 else None
        if tp2_algo:
            created.append(tp2_algo)
        # Each TP tranche has a matching SL tranche at the same buffered SL.
        sl_qty1 = qty_tp1 if has_tp2 else qty
        sl_algo = (
            _algo("STOP_MARKET", sl, f"{plan_id}-sl", sl_qty1)
            if (not has_tp2 or qty_tp1 > 0) else None
        )
        if sl_algo:
            created.append(sl_algo)
        sl2_algo = (
            _algo("STOP_MARKET", sl, f"{plan_id}-sl2", qty_tp2)
            if has_tp2 and qty_tp2 > 0 else None
        )
        if sl2_algo:
            created.append(sl2_algo)
    except Exception:
        for algo_id in created:
            try:
                signed_request(base, api_key, secret, "DELETE", "/fapi/v1/algoOrder",
                               {"symbol": symbol, "algoId": algo_id})
            except Exception:
                pass
        raise

    return {
        "tp_algo_id": tp_algo, "tp2_algo_id": tp2_algo,
        "sl_algo_id": sl_algo, "sl2_algo_id": sl2_algo,
        "tp_client_algo_id": f"{plan_id}-tp" if tp_algo else None,
        "tp2_client_algo_id": f"{plan_id}-tp2" if tp2_algo else None,
        "sl_client_algo_id": f"{plan_id}-sl" if sl_algo else None,
        "sl2_client_algo_id": f"{plan_id}-sl2" if sl2_algo else None,
        "sl1_qty": qty_tp1 if has_tp2 else qty,
        "sl2_qty": qty_tp2 if has_tp2 else 0.0,
        "qty": qty, "qty_tp1": qty_tp1 if has_tp2 else qty,
        "qty_tp2": qty_tp2 if has_tp2 else 0.0, "hedge": hedge,
    }


def place_futures_single_protection(
    symbol: str, direction: str, order_type: str, trigger: float, qty: float,
    keys: tuple[str, str], client_id: str,
) -> int:
    """Place/reuse one TP/SL algo for exactly ``qty`` of a futures position."""
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, FUTURES_API_BASE, _ceil_to, _detect_hedge, _floor_to, _fmt, _market_filters,
        open_futures_algo_orders, signed_request,
    )
    if order_type not in {"STOP_MARKET", "TAKE_PROFIT_MARKET"}:
        raise ValueError(f"unsupported futures protection type: {order_type}")
    base, (api_key, secret) = FUTURES_API_BASE, keys
    flt = _market_filters(base, api_key, secret, symbol, spot=False)
    qty = _floor_to(float(qty), flt["step"])
    if qty <= 0:
        raise ExecutorError(-4164, "không còn khối lượng để đặt TP/SL")
    hedge = _detect_hedge(base, api_key, secret)
    close_side = "SELL" if direction == "LONG" else "BUY"
    pos_side = direction if hedge else "BOTH"
    rounded_trigger = (
        _ceil_to(float(trigger), flt["tick"])
        if order_type == "STOP_MARKET" and direction == "SHORT"
        else _floor_to(float(trigger), flt["tick"])
    )
    try:
        open_algos = open_futures_algo_orders(keys, symbol) or []
        for item in open_algos:
            if str(item.get("clientAlgoId")) == client_id and item.get("algoId"):
                return int(item["algoId"])
    except Exception:
        pass
    params = {
        "symbol": symbol, "side": close_side, "type": order_type,
        "algoType": "CONDITIONAL", "triggerPrice": _fmt(rounded_trigger),
        "quantity": _fmt(qty), "positionSide": pos_side,
        "workingType": "CONTRACT_PRICE", "clientAlgoId": client_id,
    }
    if not hedge:
        params["reduceOnly"] = "true"
    try:
        resp = signed_request(base, api_key, secret, "POST", "/fapi/v1/algoOrder", params)
    except Exception:
        # A timeout can hide a successful POST. Resolve the deterministic client
        # ID before retrying so the recovery loop cannot create a duplicate leg.
        try:
            resolved = _find_open_algo_by_client_id(keys, symbol, client_id)
            if resolved is not None:
                return int(resolved)
        except Exception:
            pass
        raise
    algo_id = (resp or {}).get("algoId")
    if not algo_id:
        try:
            open_algos = open_futures_algo_orders(keys, symbol) or []
            for item in open_algos:
                if str(item.get("clientAlgoId")) == client_id and item.get("algoId"):
                    return int(item["algoId"])
        except Exception:
            pass
        raise ExecutorError(-1000, "protection algoOrder không trả algoId")
    return int(algo_id)


def place_futures_single_sl(
    symbol: str, direction: str, sl: float, qty: float,
    keys: tuple[str, str], client_id: str,
) -> int:
    """Compatibility wrapper for one buffered STOP_MARKET leg."""
    return place_futures_single_protection(
        symbol, direction, "STOP_MARKET", sl, qty, keys, client_id,
    )


def emergency_close_futures_quantity(
    symbol: str, direction: str, qty: float, keys: tuple[str, str],
    client_order_id: str | None = None,
) -> dict:
    """Close exactly the confirmed entry quantity when protection cannot attach.

    A deterministic client id makes retries idempotent: if a second recovery
    worker tries to emergency-close the same plan, Binance rejects the duplicate
    instead of sending a second MARKET order.
    """
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, FUTURES_API_BASE, _detect_hedge, _floor_to, _fmt, _market_filters,
        signed_request,
    )
    base, (api_key, secret) = FUTURES_API_BASE, keys
    qty = _floor_to(float(qty), _market_filters(base, api_key, secret, symbol, spot=False)["step"])
    if qty <= 0:
        raise ExecutorError(-4164, "không có executedQty để đóng khẩn cấp")
    hedge = _detect_hedge(base, api_key, secret)
    params = {
        "symbol": symbol, "side": "SELL" if direction == "LONG" else "BUY",
        "type": "MARKET", "quantity": _fmt(qty),
        "positionSide": direction if hedge else "BOTH",
    }
    if client_order_id:
        params["newClientOrderId"] = str(client_order_id)[:36]
    if not hedge:
        params["reduceOnly"] = "true"
    return signed_request(base, api_key, secret, "POST", "/fapi/v1/order", params)


# ─── Spot ────────────────────────────────────────────────────────────────────

def attach_spot_oco(base: str, keys: tuple[str, str], symbol: str, tp1: float, sl: float,
                    plan_id: str, qty_filled: float, tp2: float | None = None,
                    tp1_share: float | None = None) -> dict:
    """Attach TP+SL (OCO) to the spot coins ALREADY bought; if it cannot attach → SELL AT MARKET immediately.

    - No tp2: 1 OCO (TP = tp1, SL = sl) for the whole sellable amount.
    - With tp2: 2 separate OCOs — OCO-A closes the plan's TP1 part at tp1, OCO-B closes the rest at tp2,
      both with SL. Merging into 1 OCO would push the whole position through a single price and
      lose the 70/30 exit concept.

    The exchange deducts the buy fee from the coins so the truly free coins are always fewer than the
    theoretical qty → always take min(qty, free) then floor to stepSize, otherwise the exchange returns -2010.
    """
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, _ensure_oco_room, _floor_to, _fmt, _free_base_qty, _market_filters,
        _market_sell, _post_oco, _safe_log, spot_find_oco,
    )
    api_key, secret = keys
    flt = _market_filters(base, api_key, secret, symbol, spot=True)
    free = _free_base_qty(base, api_key, secret, flt)
    available = _floor_to(min(qty_filled, free), flt["step"])
    min_qty = max(float(flt.get("min_qty") or 0), flt["step"])
    if available < min_qty:
        # Not enough coins to sell → report clearly and do NOT market-sell, because the market-sell would
        # be rejected for the same reason (avoids a false "sold immediately" message).
        raise ExecutorError(
            -4164,
            f"không đủ coin để gắn TP/SL: free={_fmt(free)} "
            f"{flt.get('base_asset') or '?'} (cần tối thiểu {_fmt(min_qty)})",
        )

    q1, q2 = (split_tp_qty(available, flt["step"], tp1_share=tp1_share)
              if tp2 is not None else (available, 0.0))
    min_notional = flt.get("min_notional") or 0
    # Each OCO must also clear min_notional; if the split is too small, merge back into 1 OCO at tp1.
    if q1 > 0 and q2 > 0 and min_notional and (
        q1 * tp1 < min_notional or q2 * float(tp2) < min_notional
    ):
        q1, q2 = available, 0.0

    # Spot caps concurrent OCO lists per symbol. When nearly full, cancel the bot's OLDEST
    # OCO to make room — avoids orders rejected by the exchange for -2010/limit.
    try:
        _ensure_oco_room(base, api_key, secret, symbol, flt, need=(2 if q2 > 0 else 1),
                         keep_plan_id=plan_id)
    except Exception as exc:
        # If no slot can be freed, still try to create; if the exchange rejects, fall into the
        # protective market-sell branch below.
        _safe_log(f"[SPOT_OCO_ROOM] {plan_id} khong giai phong duoc cho: {exc}")

    first: dict = {}
    if q1 > 0:
        try:
            first = _post_oco(base, api_key, secret, symbol,
                              tp_price=tp1, sl_price=sl,
                              tp_coid=f"{plan_id}-tp", sl_coid=f"{plan_id}-sl",
                              qty_sell=q1, flt=flt, list_coid=f"{plan_id}-list")
        except ExecutorError as oco_exc:
            existing = None
            lookup_failed = False
            try:
                existing = spot_find_oco(base, api_key, secret, symbol, f"{plan_id}-list")
            except Exception:
                lookup_failed = True
            if existing:
                _safe_log(f"[SPOT_OCO] {plan_id} da co OCO tren san sau loi '{oco_exc.msg}' — dung lai, khong ban")
                first = {
                    "oco_list_id": existing.get("orderListId"),
                    "list_client_order_id": existing.get("listClientOrderId") or f"{plan_id}-list",
                    "already_exists": True,
                }
            elif oco_exc.code == -2010 and "duplicate" in oco_exc.msg.lower():
                # Duplicate coid = the exchange already accepted the OCO. Do not sell; if TP2 is needed, create OCO-B below.
                _safe_log(f"[SPOT_OCO] {plan_id} duplicate coid — coi như OCO-A đã tồn tại, không bán")
                first = {
                    "oco_list_id": None,
                    "list_client_order_id": f"{plan_id}-list",
                    "already_exists": True,
                }
            elif lookup_failed:
                raise ExecutorError(
                    oco_exc.code,
                    f"{oco_exc.msg} — KHÔNG xác minh được OCO có tồn tại hay không; KHÔNG bán để tránh "
                    "bán trùng. Vào GUI kiểm tra vị thế/OCO của plan này.",
                )
            else:
                if _market_sell(base, api_key, secret, symbol, available, f"{plan_id}-mc"):
                    raise ExecutorError(
                        oco_exc.code,
                        f"{oco_exc.msg} — đã mua {_fmt(available)} {symbol} nhưng gắn TP/SL thất bại → "
                        "ĐÃ BÁN NGAY theo thị trường (không giữ vị thế trần)",
                    )
                raise ExecutorError(
                    oco_exc.code,
                    f"{oco_exc.msg} — ⚠️⚠️ đã mua {_fmt(available)} {symbol} NHƯNG ĐÓNG THẤT BẠI sau 3 lần "
                    "thử — VÀO GUI ĐÓNG NGAY, vị thế đang trần!",
                )

    result = dict(first)
    result["qty_tp1"] = q1
    result["qty_tp2"] = q2
    result["tp2_oco_list_id"] = None
    result["tp2_list_client_order_id"] = None
    if q2 > 0:
        # OCO-B for the remainder. If it fails, that part MUST be closed immediately, otherwise it lies
        # naked (OCO-A only protects the TP1 part). The TP1 part already has OCO-A → leave it, do not sell both.
        try:
            second = _post_oco(base, api_key, secret, symbol,
                               tp_price=float(tp2), sl_price=sl,
                               tp_coid=f"{plan_id}-tp2", sl_coid=f"{plan_id}-sl2",
                               qty_sell=q2, flt=flt, list_coid=f"{plan_id}-list2")
            result["tp2_oco_list_id"] = second.get("oco_list_id")
            result["tp2_list_client_order_id"] = second.get("list_client_order_id")
            result["tp2_leg_order_id"] = second.get("tp_leg_order_id")
        except ExecutorError as tp2_exc:
            existing_b = None
            lookup_failed = False
            try:
                existing_b = spot_find_oco(base, api_key, secret, symbol, f"{plan_id}-list2")
            except Exception:
                lookup_failed = True
            if existing_b:
                _safe_log(f"[SPOT_OCO] OCO tp2 da ton tai sau loi '{tp2_exc.msg}' — dung lai, khong ban")
                result["tp2_oco_list_id"] = existing_b.get("orderListId")
                result["tp2_list_client_order_id"] = (
                    existing_b.get("listClientOrderId") or f"{plan_id}-list2")
                result["already_exists"] = True
            elif tp2_exc.code == -2010 and "duplicate" in tp2_exc.msg.lower():
                _safe_log(f"[SPOT_OCO] {plan_id}-tp2 duplicate coid — coi như OCO-B đã tồn tại, không bán")
                result["tp2_list_client_order_id"] = f"{plan_id}-list2"
                result["already_exists"] = True
            elif lookup_failed:
                raise ExecutorError(
                    tp2_exc.code,
                    f"{tp2_exc.msg} — KHÔNG xác minh được OCO tp2; KHÔNG bán để tránh bán trùng. "
                    "Vào GUI kiểm tra phần TP2 của plan này.",
                )
            else:
                _safe_log(f"[SPOT_OCO] gan OCO tp2 that bai: {tp2_exc} — ban phan TP2 de khong tran")
                if not _market_sell(base, api_key, secret, symbol, q2, f"{plan_id}-mc2"):
                    raise ExecutorError(
                        tp2_exc.code,
                        f"{tp2_exc.msg} — ⚠️⚠️ đã mua {symbol} NHƯNG không gắn OCO cho tp2 "
                        "VÀ KHÔNG ĐÓNG ĐƯỢC phần TP2 — VÀO GUI ĐÓNG NGAY!",
                    )
                result["tp2_closed"] = True
    return result


def cancel_spot_entry_remainder(
    keys: tuple[str, str], symbol: str, order_id, *, retries: int = 3,
    retry_delay: float = 0.2,
) -> dict:
    """Cancel the unfilled part of a Spot LIMIT entry and confirm status on the exchange."""
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, SPOT_API_BASE, signed_request, spot_order_state_by_id,
    )
    base, (api_key, secret) = SPOT_API_BASE, keys
    last_error = None
    latest = {"status": "UNKNOWN", "executed": 0.0}
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            response = signed_request(base, api_key, secret, "DELETE", "/api/v3/order",
                                      {"symbol": symbol, "orderId": order_id})
            response = response if isinstance(response, dict) else {}
            status = str(response.get("status") or "").upper()
            executed = float(response.get("executedQty") or 0)
            if status in {"CANCELED", "EXPIRED", "REJECTED", "FILLED"}:
                return {"confirmed": True, "status": status, "executed": executed}
        except Exception as exc:
            last_error = exc

        try:
            latest = spot_order_state_by_id(base, keys, symbol, order_id)
            if str(latest.get("status") or "").upper() in {"CANCELED", "EXPIRED", "REJECTED", "FILLED"}:
                return {"confirmed": True, **latest}
        except ExecutorError as exc:
            if exc.code in (-2011, 404):
                return {"confirmed": True, "status": "GONE", "executed": 0.0}
            last_error = exc
        except Exception as exc:
            last_error = exc

        if attempt + 1 < attempts:
            time.sleep(max(0.0, float(retry_delay)))

    return {"confirmed": False, **latest,
            "error": str(last_error) if last_error else None}


def cancel_futures_entry_remainder(
    keys: tuple[str, str], symbol: str, order_id, *, retries: int = 3,
    retry_delay: float = 0.2,
) -> dict:
    """Cancel the remainder of a partial entry and confirm status on the exchange.

    Do not treat a network-failed DELETE as cancelled. If a race turns the entry
    FILLED, return the new executedQty so the caller protects the actual quantity.
    """
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, FUTURES_API_BASE, futures_entry_state, signed_request,
    )
    base, (api_key, secret) = FUTURES_API_BASE, keys
    last_error = None
    latest = {"status": "UNKNOWN", "executed": 0.0}
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            response = signed_request(base, api_key, secret, "DELETE", "/fapi/v1/order",
                                      {"symbol": symbol, "orderId": order_id})
            response = response if isinstance(response, dict) else {}
            status = str(response.get("status") or "").upper()
            executed = float(response.get("executedQty") or 0)
            if status in {"CANCELED", "EXPIRED", "REJECTED", "FILLED"}:
                return {"confirmed": True, "status": status, "executed": executed}
        except Exception as exc:
            last_error = exc

        try:
            latest = futures_entry_state(base, keys, symbol, order_id)
            if str(latest.get("status") or "").upper() in {
                "CANCELED", "EXPIRED", "REJECTED", "FILLED"
            }:
                return {"confirmed": True, **latest}
        except ExecutorError as exc:
            if exc.code == -2011:
                return {"confirmed": True, "status": "GONE", "executed": 0.0}
            last_error = exc
        except Exception as exc:
            last_error = exc

        if attempt + 1 < attempts:
            time.sleep(max(0.0, float(retry_delay)))

    return {"confirmed": False, **latest,
            "error": str(last_error) if last_error else None}


def _find_open_algo_by_client_id(keys: tuple[str, str], symbol: str,
                                 client_algo_id: str, retries: int = 3) -> int | None:
    """Resolve an accepted/retried algo POST by its client id.

    Binance can acknowledge the first POST while the subsequent open-order read
    is briefly stale. Retry the read before declaring protection attach failed;
    this prevents ``-4116 ClientOrderId is duplicated`` from triggering an
    unnecessary emergency close.
    """
    from execution.executor import open_futures_algo_orders  # lazy: circular-import guard
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        rows = open_futures_algo_orders(keys, symbol)
        if rows is not None:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                status = str(row.get("algoStatus") or row.get("status") or "").upper()
                if (str(row.get("clientAlgoId") or "") == str(client_algo_id)
                        and row.get("algoId") not in (None, "")
                        and status not in {"CANCELED", "EXPIRED", "REJECTED", "FINISHED", "FILLED"}):
                    return int(row["algoId"])
        if attempt + 1 < attempts:
            time.sleep(0.2)
    return None


def place_spot_plan(
    symbol: str,
    entry_price: float,
    tp1: float,
    sl: float,
    qty: float,
    keys: tuple[str, str],
    plan_id: str,
    fill_timeout: int | None = None,
    poll_seconds: int = 2,
    tp2: float | None = None,
    tp1_share: float | None = None,
    limit_entry: bool = False,
) -> dict:
    """Place the Spot entry (MARKET or LIMIT GTC), then attach OCO once coins exist.

    ``limit_entry=True``: returns immediately while the LIMIT awaits a fill; the caller/protection job
    attaches the OCO once executedQty exists. Do not resend the entry when the response is lost.
    """
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, SPOT_API_BASE, SPOT_FILL_TIMEOUT_SECONDS, SPOT_OCO_DELAY_SECONDS, _floor_to,
        _fmt, _market_filters, _safe_log, signed_request, spot_fill_fees,
    )
    base, (api_key, secret) = SPOT_API_BASE, keys
    flt = _market_filters(base, api_key, secret, symbol, spot=True)
    qty = _floor_to(qty, flt["step"])
    price = _floor_to(entry_price, flt["tick"])
    if qty <= 0:
        raise ExecutorError(-4164, f"khối lượng {qty} bị làm tròn về 0 theo step {flt['step']}")
    if flt["min_notional"] and qty * price < flt["min_notional"]:
        raise ExecutorError(-4164, f"notional {qty * price:.4g} < tối thiểu {flt['min_notional']:g} USDT — tăng khối lượng")

    used_plan = plan_id
    entry_resp = None
    for _ in range(6):
        order_params = {
            "symbol": symbol, "side": "BUY",
            "type": "LIMIT" if limit_entry else "MARKET",
            "quantity": _fmt(qty), "newClientOrderId": f"{used_plan}-e",
        }
        if limit_entry:
            order_params["price"] = _fmt(price)
            order_params["timeInForce"] = "GTC"
        try:
            entry_resp = signed_request(base, api_key, secret, "POST", "/api/v3/order", order_params)
            break
        except ExecutorError as exc:
            if exc.code == -2010 and "duplicate" in exc.msg.lower():
                # coid already exists = the PREVIOUS order was accepted by the exchange (usually a lost response).
                # ABSOLUTELY do not resend MARKET BUY with a new coid → it would BUY AGAIN.
                # Ask the exchange about the old order and use it.
                existing = None
                try:
                    existing = signed_request(base, api_key, secret, "GET", "/api/v3/order", {
                        "symbol": symbol, "origClientOrderId": f"{used_plan}-e",
                    })
                except ExecutorError as lookup_exc:
                    # -2011 = definitely NO old order → changing the coid is safe.
                    # Any other error (network, timeout, permissions...) = UNKNOWN. Do not guess:
                    # resending a MARKET BUY while unsure means buying twice.
                    if lookup_exc.code == -2011:
                        existing = None  # no old order → fall through and change the coid
                    else:
                        raise ExecutorError(
                            -1000,
                            f"coid {used_plan}-e bị trùng nhưng không xác minh được lệnh cũ "
                            f"({lookup_exc.code}: {lookup_exc.msg}) — KHÔNG đặt lại MARKET BUY "
                            "để tránh mua trùng. Vào GUI kiểm tra lệnh của plan này."
                        ) from lookup_exc
                if existing:
                    _safe_log(f"[SPOT_ENTRY] {used_plan} coid da ton tai — dung lai lenh cu "
                              f"{existing.get('orderId')} thay vi dat tiep")
                    entry_resp = existing
                    break
                # Definitely no old order (-2011) → change the coid.
                used_plan = _bump_plan_id(used_plan)
                continue
            if exc.code == -1000:
                _cancel_entry_soft_spot(base, api_key, secret, symbol, used_plan)
            raise
    if entry_resp is None:
        raise ExecutorError(-2010, "không tạo được entry sau 6 lần chống trùng")

    entry_id = entry_resp.get("orderId")
    client_id = entry_resp.get("clientOrderId") or f"{used_plan}-e"
    if not entry_id:
        raise ExecutorError(-1000, "entry tạo xong nhưng không đọc được orderId")

    status = entry_resp.get("status") or "NEW"
    executed = float(entry_resp.get("executedQty") or 0)
    order = entry_resp

    if limit_entry:
        if status == "FILLED" and executed <= 0:
            try:
                order = signed_request(base, api_key, secret, "GET", "/api/v3/order",
                                       {"symbol": symbol, "orderId": entry_id})
            except Exception:
                order = entry_resp
            status = order.get("status") or status
            executed = float(order.get("executedQty") or 0)
        if status in ("CANCELED", "EXPIRED", "REJECTED") and executed <= 0:
            raise ExecutorError(-1000, f"LIMIT entry {used_plan} {status} trước khi khớp")
        if status != "FILLED" and executed <= 0:
            # GTC order still pending waiting for price to reach the Entry zone. The caller saves the ledger + watcher/job
            # attaches OCO as soon as executedQty exists.
            return {
                "plan_id": used_plan, "entry_order_id": entry_id, "qty": qty,
                "entry_price": price, "avg_price": None,
                "filled": False, "status": status, "executed": 0,
                "fee_qty": None, "fee_asset": None, "sellable_qty": 0,
                "client_order_id": client_id, "oco_list_id": None,
                "tp2_oco_list_id": None, "otoco": False, "market_entry": False,
                "protection_pending": True,
            }
        if 0 < executed < qty:
            # Partially filled: cancel the still-pending part (with confirmation) so the already-bought part does not grow
            # before an OCO exists.
            cancel_res = cancel_spot_entry_remainder(keys, symbol, entry_id)
            if not cancel_res.get("confirmed"):
                return {
                    "plan_id": used_plan, "entry_order_id": entry_id, "qty": qty,
                    "entry_price": price, "avg_price": None,
                    "filled": False, "status": status, "executed": executed,
                    "fee_qty": None, "fee_asset": None, "sellable_qty": 0,
                    "client_order_id": client_id, "oco_list_id": None,
                    "tp2_oco_list_id": None, "otoco": False, "market_entry": False,
                    "protection_pending": True, "remainder_open": True,
                }
            status = str(cancel_res.get("status") or status).upper()
            executed = float(cancel_res.get("executed") or executed)
            qty = executed
            if executed <= 0:
                raise ExecutorError(-1000, f"LIMIT entry {used_plan} không còn và chưa khớp")
    else:
        if fill_timeout is None:
            fill_timeout = SPOT_FILL_TIMEOUT_SECONDS
        deadline = time.time() + max(0, fill_timeout)
        while executed <= 0 and time.time() < deadline:
            order = signed_request(base, api_key, secret, "GET", "/api/v3/order",
                                   {"symbol": symbol, "orderId": entry_id})
            status = order.get("status", status)
            executed = float(order.get("executedQty") or executed or 0)
            if status == "FILLED" or executed > 0:
                break
            if status in ("CANCELED", "EXPIRED", "REJECTED"):
                break
            time.sleep(poll_seconds)

        if executed <= 0:
            try:
                signed_request(base, api_key, secret, "DELETE", "/api/v3/order",
                               {"symbol": symbol, "orderId": entry_id})
            except Exception:
                pass
            raise ExecutorError(-1000, f"market entry {used_plan} không khớp, không thể gắn OCO")

    if SPOT_OCO_DELAY_SECONDS:
        time.sleep(SPOT_OCO_DELAY_SECONDS)

    avg_price = price
    try:
        quote_qty = float(order.get("cummulativeQuoteQty") or 0)
        if quote_qty > 0:
            avg_price = quote_qty / executed
    except (TypeError, ValueError, ZeroDivisionError):
        pass

    # Fees + coins actually sold: a MARKET BUY can fill less than requested and a fee paid
    # in the base asset is deducted from the coins. If the order response lacks `fills`, re-query by
    # orderId — but accept the new result only when it truly has fills or filled MORE,
    # avoiding the case where an old FILLED response's GET lacks data and loses information.
    executed_qty, fee_qty, fee_asset, sellable_qty = spot_fill_fees(
        order, flt.get("base_asset") or "")
    if not order.get("fills") and executed_qty > 0:
        try:
            full = signed_request(base, api_key, secret, "GET", "/api/v3/order",
                                  {"symbol": symbol, "orderId": entry_id})
            full_executed = float(full.get("executedQty") or 0)
            if full.get("fills") or full_executed > executed_qty:
                new_exec, new_fee, new_asset, new_sell = spot_fill_fees(
                    full, flt.get("base_asset") or "")
                if new_exec > 0 or full.get("fills"):
                    executed_qty, fee_qty, fee_asset, sellable_qty = (
                        new_exec, new_fee, new_asset, new_sell)
                    quote_qty = float(full.get("cummulativeQuoteQty") or 0)
                    if quote_qty > 0 and executed_qty > 0:
                        avg_price = quote_qty / executed_qty
        except Exception:
            pass

    has_tp2 = tp2 is not None and float(tp2) > 0
    result = {
        "plan_id": used_plan, "entry_order_id": entry_id, "qty": qty,
        "entry_price": price, "avg_price": avg_price,
        "filled": status == "FILLED", "status": status, "executed": executed_qty,
        "fee_qty": fee_qty, "fee_asset": fee_asset, "sellable_qty": sellable_qty,
        "client_order_id": client_id, "oco_list_id": None,
        "tp2_oco_list_id": None, "otoco": False, "market_entry": not limit_entry,
    }
    # Use the REAL executedQty after fees; Spot fees make the sellable coins fewer than the qty put in.
    result.update(attach_spot_oco(
        base, keys, symbol, tp1, sl, used_plan, sellable_qty,
        tp2=(float(tp2) if has_tp2 else None),
        tp1_share=tp1_share,
    ))
    result["protected"] = True
    return result


def place_plan(market: str, symbol: str, direction: str, entry_price: float,
               tp1: float, sl: float, qty: float, leverage: int | None,
               keys: tuple[str, str], plan_id: str, tp2: float | None = None,
               tp1_share: float | None = None,
               defer_futures_protection: bool = True,
               limit_entry: bool = False) -> dict:
    # qty here is coins; convert to the balance that must be locked before sending the request.
    # This is the last guard, so neither Spot nor Futures can bypass the
    # balance condition by calling the executor directly.
    from execution.executor import (  # lazy: circular-import guard
        FUTURES_API_BASE, SPOT_API_BASE, required_balance_usdt, verify_order_balance,
    )
    if market == "futures":
        margin_usdt = float(qty) * float(entry_price) / max(1, int(leverage or 1))
        verify_order_balance(FUTURES_API_BASE, keys, symbol, market,
                             required_balance_usdt(margin_usdt, leverage, "futures"),
                             leverage=leverage or 1)
        return place_futures_plan(symbol, direction, entry_price, tp1, sl, qty, leverage,
                                  keys, plan_id, tp2=tp2, tp1_share=tp1_share,
                                  defer_protection=defer_futures_protection)
    required_balance = float(qty) * float(entry_price)
    verify_order_balance(SPOT_API_BASE, keys, symbol, market,
                         required_balance, leverage=1)
    return place_spot_plan(symbol, entry_price, tp1, sl, qty, keys, plan_id,
                           tp2=tp2, tp1_share=tp1_share, limit_entry=limit_entry)


# ─── Cancel PENDING orders when autoscan turns off ──────────────────────────

def cancel_pending_plan_orders(keys: tuple[str, str], market: str, rows: list[dict]) -> list[dict]:
    """Cancel every PENDING (unfilled) order of the plans in rows:
    - entry still OPEN (executedQty=0) → cancel entry + accompanying TP/SL (re-check the entry before
      touching TP/SL so protection is never removed from a position that secretly filled midway);
    - entry FULLY FILLED → touch NOTHING (position + TP/SL stay as they are);
    - entry PARTIALLY_FILLED → cancel the UNFILLED part of the entry, KEEP TP/SL because
      the position exists; treating it as "filled" and skipping leaves the remainder pending and fills
      later → doubled position with no protection;
    - entry no longer exists (-2011) → cancel the leftover orphan TP/SL;
    - status undeterminable (network error) → skip the row (safe).
    Returns the list of cancelled orders."""
    from execution.executor import (  # lazy: circular-import guard
        ExecutorError, FUTURES_API_BASE, SPOT_API_BASE, _safe_log, signed_request, spot_find_oco,
    )
    is_futures = market == "futures"
    base = FUTURES_API_BASE if is_futures else SPOT_API_BASE
    api_key, secret = keys
    cancelled: list[dict] = []

    def _entry_state(entry_id) -> str:
        path = "/fapi/v1/order" if is_futures else "/api/v3/order"
        try:
            info = signed_request(base, api_key, secret, "GET", path,
                                  {"symbol": symbol, "orderId": entry_id})
            executed = float(info.get("executedQty") or 0)
            status = info.get("status")
            if status == "FILLED":
                return "filled"
            if executed > 0:
                return "partial"
            return "open"
        except ExecutorError as exc:
            return "gone" if exc.code == -2011 else "unknown"
        except Exception:
            return "unknown"

    for row in rows:
        # Cancel/query using exchange_symbol when present, falling back to symbol.
        symbol = row.get("exchange_symbol") or row.get("symbol")
        entry_id = row.get("entry_order_id")
        if not symbol or not entry_id:
            continue

        state = _entry_state(entry_id)
        if state in ("filled", "unknown"):
            # Fully filled (leave alone) or undeterminable (touch nothing).
            continue

        if state == "partial":
            # Half-filled: cancel the rest so no more fills, but KEEP TP/SL
            # because the position exists.
            if is_futures:
                remainder = cancel_futures_entry_remainder(keys, symbol, entry_id)
                if remainder.get("confirmed") and remainder.get("status") == "FILLED":
                    cancelled.append({"kind": "entry_filled_race", "symbol": symbol,
                                      "order_id": entry_id,
                                      "executed": remainder.get("executed")})
                elif remainder.get("confirmed"):
                    cancelled.append({"kind": "entry_remainder", "symbol": symbol,
                                      "order_id": entry_id})
                elif not remainder.get("confirmed"):
                    _safe_log(f"[CANCEL_PENDING] chua xac nhan huy phan du entry {entry_id} "
                              f"cua {symbol}: {remainder.get('error') or remainder.get('status')}")
            else:
                try:
                    signed_request(base, api_key, secret, "DELETE", "/api/v3/order",
                                   {"symbol": symbol, "orderId": entry_id})
                    cancelled.append({"kind": "entry_remainder", "symbol": symbol, "order_id": entry_id})
                except Exception:
                    pass
            continue

        if state == "open":
            entry_path = "/fapi/v1/order" if is_futures else "/api/v3/order"
            try:
                signed_request(base, api_key, secret, "DELETE", entry_path,
                               {"symbol": symbol, "orderId": entry_id})
                cancelled.append({"kind": "entry", "symbol": symbol, "order_id": entry_id})
            except Exception:
                pass  # may have just filled midway → the re-check step below decides
            # Re-check: did the entry fill before we remove the TP/SL?
            if _entry_state(entry_id) not in ("gone", "open"):
                continue

        # Entry definitely holds no position → its TP/SL are orphaned, cancel them.
        tp_id = row.get("tp_algo_id")
        tp2_id = row.get("tp2_algo_id")
        sl_id = row.get("sl_algo_id")
        sl2_id = row.get("sl2_algo_id")
        if is_futures:
            for algo_id in (tp_id, tp2_id, sl_id, sl2_id):
                if not algo_id:
                    continue
                try:
                    signed_request(base, api_key, secret, "DELETE", "/fapi/v1/algoOrder",
                                   {"symbol": symbol, "algoId": algo_id})
                    cancelled.append({"kind": "algo", "symbol": symbol, "algo_id": algo_id})
                except Exception:
                    continue
        else:
            # spot: tp_algo_id / tp2_algo_id hold the oco_list_id (1 list for TP1, 1 list for TP2).
            # Cancel by orderListId; if the DB lacks orderListId (crashed before writing), look it up
            # by listClientOrderId — do NOT cancel by symbol because that would delete other plans' OCOs.
            list_coids = [row.get("list_client_order_id"), row.get("tp2_list_client_order_id")]
            for list_id, list_coid in ((tp_id, list_coids[0]), (tp2_id, list_coids[1])):
                if not list_id and not list_coid:
                    continue
                if not list_id and list_coid:
                    found = spot_find_oco(base, api_key, secret, symbol, list_coid)
                    list_id = found.get("orderListId") if found else None
                    if not list_id:
                        continue  # OCO no longer exists → nothing to cancel
                try:
                    # `symbol` is MANDATORY per the docs (DELETE /api/v3/orderList) — without it the exchange
                    # rejects it and the OCO stays pending, while the user believes it was cancelled.
                    signed_request(base, api_key, secret, "DELETE", "/api/v3/orderList",
                                   {"symbol": symbol, "orderListId": list_id})
                    cancelled.append({"kind": "oco", "symbol": symbol, "list_id": list_id})
                except ExecutorError as exc:
                    # -2011 = list no longer exists (OTOCO was cancelled with the entry in the step above) → not an error.
                    if exc.code != -2011:
                        _safe_log(f"[CANCEL_PENDING] khong huy duoc OCO {list_id} cua {symbol}: {exc}")
                except Exception as exc:
                    _safe_log(f"[CANCEL_PENDING] khong huy duoc OCO {list_id} cua {symbol}: {exc}")
    return cancelled


def _is_bot_coid(client_order_id) -> bool:
    """Whether the clientOrderId was bot-generated (`{plan_id}-e` of a futures limit entry).

    Every bot-placed order ends with `-e` (entry). User-placed orders on the GUI usually lack
    this suffix. Used so TTL cleanup cancels ONLY bot orders, never user orders.
    """
    coid = str(client_order_id or "")
    return bool(coid) and coid.endswith("-e")


def cancel_expired_futures_entry_orders(
    keys: tuple[str, str], *, exclude_client_order_ids=None,
) -> list[dict]:
    """Cancel futures LIMIT entries open longer than FUTURES_ENTRY_TTL_SECONDS.

    Only cancel while the entry is still OPEN (executedQty=0) AND the TTL has not been exceeded.
    If the entry has partially/fully filled → do NOT cancel (the position exists, TP/SL must be kept).

    Returns the list of cancelled orders: entry + accompanying TP/SL algo.
    """
    from execution.executor import (  # lazy: circular-import guard
        FUTURES_API_BASE, FUTURES_ENTRY_TTL_SECONDS, _safe_log, open_futures_algo_orders,
        signed_request, sleep_overlap_ms,
    )
    base, (api_key, secret) = FUTURES_API_BASE, keys
    ttl_ms = FUTURES_ENTRY_TTL_SECONDS * 1000
    now_ms = int(time.time() * 1000)
    excluded = {str(coid) for coid in (exclude_client_order_ids or []) if coid}
    cancelled: list[dict] = []

    # Read all futures open orders
    try:
        open_orders = signed_request(base, api_key, secret, "GET", "/fapi/v1/openOrders", {})
    except Exception as exc:
        _safe_log(f"[CANCEL_EXPIRED] khong doc duoc open orders: {exc}")
        return cancelled

    if not isinstance(open_orders, list):
        return cancelled

    for order in open_orders:
        if order.get("type") != "LIMIT" or order.get("timeInForce") != "GTC":
            continue
        symbol = order.get("symbol")
        order_id = order.get("orderId")
        client_order_id = order.get("clientOrderId")
        executed_qty = float(order.get("executedQty") or 0)
        update_time = order.get("updateTime") or order.get("time") or 0

        if not symbol or not order_id or not update_time:
            continue

        # ONLY touch entries created by the BOT (`{plan_id}-e`). User-placed GTC LIMIT on the GUI
        # must never be cancelled — cancelling by mistake destroys the user's own risk management.
        if not _is_bot_coid(client_order_id):
            continue
        if str(client_order_id) in excluded:
            continue

        # Partially/fully filled → skip (the position exists)
        if executed_qty > 0:
            continue

        # TTL counts only WAKE time: sleeping hours 00:00–07:00 VN are not counted,
        # so an order placed in the evening survives the whole night.
        real_age_ms = now_ms - int(update_time)
        age_ms = max(0, real_age_ms - sleep_overlap_ms(int(update_time), now_ms))
        if age_ms < ttl_ms:
            continue

        # Cancel the entry
        try:
            signed_request(base, api_key, secret, "DELETE", "/fapi/v1/order",
                           {"symbol": symbol, "orderId": order_id})
            cancelled.append({"kind": "expired_entry", "symbol": symbol, "order_id": order_id,
                              "client_order_id": client_order_id, "age_seconds": age_ms // 1000})
        except Exception as exc:
            _safe_log(f"[CANCEL_EXPIRED] khong huy duoc entry {order_id} cua {symbol}: {exc}")
            continue

        # Cancel the accompanying TP/SL algo (found by clientAlgoId pattern plan_id-*)
        plan_prefix = client_order_id.rsplit("-", 1)[0] if client_order_id else None
        allowed_algo_coids = (
            {f"{plan_prefix}-tp", f"{plan_prefix}-tp2",
             f"{plan_prefix}-sl", f"{plan_prefix}-sl2"}
            if plan_prefix else set()
        )
        if allowed_algo_coids:
            try:
                algos = open_futures_algo_orders(keys, symbol)
            except Exception:
                algos = None
            if algos:
                for algo in algos:
                    algo_coid = algo.get("clientAlgoId")
                    if algo_coid and algo_coid in allowed_algo_coids:
                        try:
                            signed_request(base, api_key, secret, "DELETE", "/fapi/v1/algoOrder",
                                           {"symbol": symbol, "algoId": algo.get("algoId")})
                            cancelled.append({"kind": "expired_algo", "symbol": symbol,
                                              "algo_id": algo.get("algoId"), "client_algo_id": algo_coid})
                        except Exception:
                            pass
    return cancelled


def cancel_expired_spot_entry_orders(
    keys: tuple[str, str], *, exclude_client_order_ids=None,
) -> list[dict]:
    """Cancel Spot GTC LIMIT entries open longer than SPOT_ENTRY_TTL_SECONDS.

    Only cancel bot-created entries (`{plan_id}-e`) that still have executedQty=0. A partially/fully
    filled entry is kept because coins now need protection.
    """
    from execution.executor import (  # lazy: circular-import guard
        SPOT_API_BASE, SPOT_ENTRY_TTL_SECONDS, _safe_log, signed_request, sleep_overlap_ms,
    )
    base, (api_key, secret) = SPOT_API_BASE, keys
    ttl_ms = SPOT_ENTRY_TTL_SECONDS * 1000
    now_ms = int(time.time() * 1000)
    excluded = {str(coid) for coid in (exclude_client_order_ids or []) if coid}
    cancelled: list[dict] = []
    try:
        open_orders = signed_request(base, api_key, secret, "GET", "/api/v3/openOrders", {})
    except Exception as exc:
        _safe_log(f"[CANCEL_EXPIRED_SPOT] khong doc duoc open orders: {exc}")
        return cancelled
    if not isinstance(open_orders, list):
        return cancelled
    for order in open_orders:
        if order.get("type") != "LIMIT" or order.get("timeInForce") != "GTC":
            continue
        if order.get("side") != "BUY":
            continue
        symbol = order.get("symbol")
        order_id = order.get("orderId")
        client_order_id = order.get("clientOrderId")
        executed_qty = float(order.get("executedQty") or 0)
        update_time = order.get("updateTime") or order.get("time") or 0
        if not symbol or not order_id or not update_time:
            continue
        if not _is_bot_coid(client_order_id):
            continue
        if str(client_order_id) in excluded:
            continue
        if executed_qty > 0:
            continue
        real_age_ms = now_ms - int(update_time)
        age_ms = max(0, real_age_ms - sleep_overlap_ms(int(update_time), now_ms))
        if age_ms < ttl_ms:
            continue
        try:
            signed_request(base, api_key, secret, "DELETE", "/api/v3/order",
                           {"symbol": symbol, "orderId": order_id})
            cancelled.append({"kind": "expired_entry", "symbol": symbol, "order_id": order_id,
                              "client_order_id": client_order_id, "age_seconds": age_ms // 1000})
        except Exception as exc:
            _safe_log(f"[CANCEL_EXPIRED_SPOT] khong huy duoc entry {order_id} cua {symbol}: {exc}")
    return cancelled
