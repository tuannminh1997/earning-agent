"""PnL recording / refreshing helpers extracted from analyze.py (move-only refactor).

Bodies are copied verbatim from analyze.py; the only additions are the lazy
``from analyze import ...`` lines inside the functions that still read module-level
constants/helpers that stayed behind (analyze.py itself imports this module, so a
top-level import back into analyze would be circular).

Auto Scan P/L ledger: realized P/L + commissions per plan, funding income per
session, and the read-only reconcile loop that rebuilds the ledger from Binance
fills.  Prompts and the prompt .txt files are deliberately untouched.
"""

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone


def _convert_fee_to_quote(fee: float, fee_asset: str, quote_asset: str,
                          market: str, price_cache: dict[str, float | None]) -> float | None:
    """Convert a third-currency trading fee (e.g. BNB) into quote units (USDT)."""
    if not fee:
        return 0.0
    asset = str(fee_asset or "").strip().upper()
    quote = str(quote_asset or "USDT").strip().upper()
    if not asset or asset == quote:
        return fee
    pair = f"{asset}{quote}"
    if pair not in price_cache:
        try:
            from core.analyze import get_current_price_raw
            price_cache[pair] = get_current_price_raw(pair, market=market)
        except Exception:
            price_cache[pair] = None
    rate = price_cache.get(pair)
    if rate is not None and rate > 0:
        return fee * float(rate)
    return None


def _record_futures_realized_pnl(user_id: int, signal_id: int, symbol: str,
                                 actual_order_id: str | int | None,
                                 keys: tuple[str, str]) -> dict:
    """Attach Binance's actual realized P/L for one triggered exit order to its plan.

    The same conditional order can be observed by both websocket and REST reconcile, so
    ``pnl_order_ids`` makes this operation idempotent.  We deliberately do not use the
    aggregate position average: Binance's userTrades ``realizedPnl`` is the exchange's
    result for these exact closing fills, even when several same-side plans are averaged.
    """
    from core.analyze import BINANCE_QUOTE_ASSET, DB_PATH, init_auto_scan_db, iso, utc_now
    if actual_order_id in (None, ""):
        return {"recorded": False, "reason": "missing_actual_order_id"}
    from execution import executor
    order_key = str(actual_order_id)
    try:
        fills = executor.futures_user_trades(keys, symbol, order_key)
    except Exception as exc:
        return {"recorded": False, "reason": f"user_trades_error: {exc}"}
    if not fills:
        return {"recorded": False, "reason": "no_fills_yet"}
    gross = 0.0
    commission = 0.0
    unknown_fee_asset = None
    fee_price_cache: dict[str, float | None] = {}
    quote_upper = BINANCE_QUOTE_ASSET.upper()
    base_asset = str(symbol).upper()
    if base_asset.endswith(quote_upper):
        base_asset = base_asset[:-len(BINANCE_QUOTE_ASSET)]
    for fill in fills:
        try:
            gross += float(fill.get("realizedPnl") or 0)
            fee = float(fill.get("commission") or 0)
            fee_asset = str(fill.get("commissionAsset") or BINANCE_QUOTE_ASSET).upper()
            if fee_asset in {quote_upper, str(fill.get("marginAsset") or "").upper()}:
                commission += fee
            elif fee_asset == base_asset:
                commission += fee * float(fill.get("price") or 0)
            elif fee:
                converted = _convert_fee_to_quote(
                    fee, fee_asset, quote_upper, "futures", fee_price_cache)
                if converted is not None:
                    commission += converted
                else:
                    unknown_fee_asset = fee_asset
        except (TypeError, ValueError):
            continue
    if unknown_fee_asset:
        return {"recorded": False, "reason": f"fee_asset_unconverted:{unknown_fee_asset}",
                "gross": gross}
    net = gross - commission
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT COALESCE(pnl_order_ids, '[]'), COALESCE(realized_pnl, 0), "
            "COALESCE(realized_commission, 0) FROM auto_scan_signals WHERE id=? AND user_id=?",
            (signal_id, user_id)).fetchone()
        if not row:
            return {"recorded": False, "reason": "plan_not_found"}
        try:
            seen = set(json.loads(row[0] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            seen = set()
        if order_key in seen:
            return {"recorded": False, "duplicate": True, "net": net}
        seen.add(order_key)
        conn.execute(
            "UPDATE auto_scan_signals SET realized_pnl=?, realized_commission=?, pnl_order_ids=?, updated_at=? WHERE id=?",
            (float(row[1] or 0) + net, float(row[2] or 0) + commission,
             json.dumps(sorted(seen)), iso(utc_now()), signal_id))
        conn.commit()
    return {"recorded": True, "net": net, "gross": gross, "commission": commission}


def _record_futures_realized_pnl_retry(user_id: int, signal_id: int, symbol: str,
                                       actual_order_id, keys: tuple[str, str],
                                       attempts: int = 5) -> dict:
    """Retry userTrades briefly: the fill can lag the MARKET order response."""
    result: dict = {"recorded": False, "reason": "not_attempted"}
    for index in range(max(1, attempts)):
        result = _record_futures_realized_pnl(
            user_id, signal_id, symbol, actual_order_id, keys)
        if result.get("recorded") or result.get("duplicate"):
            return result
        reason = str(result.get("reason") or "")
        if reason != "no_fills_yet" and not reason.startswith("user_trades_error"):
            return result
        if index + 1 < attempts:
            time.sleep(1.0)
    return result


def resolve_futures_flat_close(user_id: int, signal_id: int, symbol: str,
                               direction: str, keys: tuple[str, str],
                               entry_order_id=None, plan_id: str = "",
                               algo_ids=()) -> dict:
    """Classify HOW a flat Futures plan closed and record its real PnL / exit price.

    Called only when the exchange says the position is already flat (no open qty):

    1. One of the plan's conditional algos (TP/SL) is FINISHED/FILLED with an
       ``actualOrderId`` -> the exit is ``TP1``/``TP2``/``SL``; record those fills.
    2. No plan algo triggered -> another order on the exchange closed the position
       (manual close / external order): find the opposite-side fills AFTER the entry
       fill and record them as ``MANUAL``. This is what happens when the user closes
       on the Binance app — the bot used to label it ``RECOVERY_POSITION_FLAT`` with
       no PnL at all.

    Returns ``{"reason", "close_price", "order_ids", "recorded"}``; ``reason`` is
    ``None`` when nothing could be attributed (caller keeps its fallback label).
    """
    from core.analyze import DB_PATH, init_auto_scan_db
    from execution import executor

    direction_u = str(direction or "").upper()
    if direction_u not in {"LONG", "SHORT"}:
        return {"reason": None, "close_price": None, "order_ids": [], "recorded": False}
    exit_side = "BUY" if direction_u == "SHORT" else "SELL"
    algo_id_set = {str(a) for a in (algo_ids or ()) if a not in (None, "")}
    prefix = f"{plan_id}-" if plan_id else None

    def _record(order_id: str) -> bool:
        result = _record_futures_realized_pnl(user_id, signal_id, symbol, order_id, keys)
        if result.get("recorded") or result.get("duplicate"):
            return True
        if str(result.get("reason") or "") == "no_fills_yet":
            result = _record_futures_realized_pnl_retry(
                user_id, signal_id, symbol, order_id, keys, attempts=3)
            return bool(result.get("recorded") or result.get("duplicate"))
        return False

    def _fills(order_id: str) -> list[dict]:
        try:
            return executor.futures_user_trades(keys, symbol, order_id) or []
        except Exception:
            return []

    def _avg_price(fills: list[dict]) -> float | None:
        qty = notional = 0.0
        for fill in fills:
            try:
                q = float(fill.get("qty") or 0)
                p = float(fill.get("price") or 0)
            except (TypeError, ValueError):
                continue
            qty += q
            notional += q * p
        return (notional / qty) if qty > 0 else None

    def _mark_exit_fields(reason: str | None) -> None:
        if reason not in {"TP1", "TP2", "SL"}:
            return
        assignment = {
            "TP1": "tp1_filled=1",
            "TP2": "tp2_filled=1",
            "SL": "sl_filled=1, sl1_filled=1",
        }[reason]
        try:
            init_auto_scan_db()
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    f"UPDATE auto_scan_signals SET {assignment} WHERE id=?",
                    (signal_id,))
                conn.commit()
        except Exception:
            pass

    # 1) A plan conditional order actually fired (TP/SL).
    try:
        history = executor.futures_algo_order_history(keys, symbol) or []
    except Exception:
        history = []
    # Every FINISHED algo in history → its real market order id (used below to tell an algo
    # of THIS plan from a leftover algo of an OLD/other plan on the same symbol).
    finished_by_order: dict[str, dict] = {}
    for item in history:
        if not isinstance(item, dict):
            continue
        status = str(item.get("algoStatus") or item.get("status") or "").upper()
        actual = item.get("actualOrderId")
        if status in {"FINISHED", "FILLED"} and actual not in (None, ""):
            finished_by_order.setdefault(str(actual), item)

    def _leg_suffix(client_id: str) -> str | None:
        for suffix in ("-tp2", "-sl2", "-tp", "-sl"):
            if client_id.endswith(suffix):
                return suffix
        return None

    reason: str | None = None
    exit_orders: list[str] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        client_id = str(item.get("clientAlgoId") or "")
        algo_id = str(item.get("algoId") or "")
        if not ((prefix and client_id.startswith(prefix)) or algo_id in algo_id_set):
            continue
        status = str(item.get("algoStatus") or item.get("status") or "").upper()
        actual = item.get("actualOrderId")
        if status not in {"FINISHED", "FILLED"} or actual in (None, ""):
            continue
        exit_orders.append(str(actual))
        suffix = _leg_suffix(client_id) or ""
        if "STOP" in str(item.get("orderType") or "").upper() or suffix in {"-sl", "-sl2"}:
            reason = "SL"
        elif "TAKE_PROFIT" in str(item.get("orderType") or "").upper() or suffix in {"-tp", "-tp2"}:
            reason = "TP2" if suffix == "-tp2" else "TP1"
    if exit_orders:
        recorded = False
        price: float | None = None
        for order_id in exit_orders:
            recorded = _record(order_id) or recorded
            if price is None:
                price = _avg_price(_fills(order_id))
        _mark_exit_fields(reason)
        return {"reason": reason or "MANUAL", "close_price": price,
                "order_ids": exit_orders, "recorded": recorded}

    # 2) No algo fired → an external/manual order closed the position.
    entry_ms = 0
    entry_qty = 0.0
    if entry_order_id not in (None, ""):
        for fill in _fills(str(entry_order_id)):
            try:
                entry_ms = max(entry_ms, int(fill.get("time") or 0))
                entry_qty += float(fill.get("qty") or 0)
            except (TypeError, ValueError):
                continue
    try:
        all_trades = executor.futures_user_trades(keys, symbol) or []
    except Exception:
        all_trades = []
    candidates: list[tuple[int, str, dict]] = []
    for fill in all_trades:
        if str(fill.get("side") or "").upper() != exit_side:
            continue
        side = str(fill.get("positionSide") or "BOTH").upper()
        if side not in {direction_u, "BOTH"}:
            continue
        try:
            moment = int(fill.get("time") or 0)
        except (TypeError, ValueError):
            moment = 0
        if entry_ms and moment <= entry_ms:
            continue
        order_id = str(fill.get("orderId") or "")
        if not order_id or order_id == str(entry_order_id or ""):
            continue
        candidates.append((moment, order_id, fill))
    candidates.sort(key=lambda item: item[0])

    selected: list[str] = []
    close_qty = 0.0
    close_notional = 0.0
    for _moment, order_id, fill in candidates:
        if order_id not in selected:
            selected.append(order_id)
        try:
            q = float(fill.get("qty") or 0)
            p = float(fill.get("price") or 0)
        except (TypeError, ValueError):
            q = p = 0.0
        close_qty += q
        close_notional += q * p
        if entry_qty > 0 and close_qty >= entry_qty * 0.999:
            break
    if not selected:
        return {"reason": None, "close_price": None, "order_ids": [], "recorded": False}

    recorded = False
    for order_id in selected:
        recorded = _record(order_id) or recorded
    price = (close_notional / close_qty) if close_qty > 0 else None
    # Who owned the order that closed this position?
    #  - a FINISHED algo of THIS plan (history step missed it) → TP/SL of this plan;
    #  - a FINISHED algo of ANOTHER/OLD plan (e.g. a leftover `...-49-tp2` still armed on the
    #    symbol) → ORPHAN_TP / ORPHAN_SL — it must never be misreported as a manual close;
    #  - no conditional algo at all → MANUAL (a real manual/external order on the exchange).
    reason = "MANUAL"
    for order_id in selected:
        item = finished_by_order.get(order_id)
        if not item:
            continue
        client_id = str(item.get("clientAlgoId") or "")
        suffix = _leg_suffix(client_id) or ""
        if prefix and client_id.startswith(prefix):
            if suffix in {"-tp", "-tp2"}:
                reason = "TP2" if suffix == "-tp2" else "TP1"
            elif suffix in {"-sl", "-sl2"}:
                reason = "SL"
            break
        if suffix in {"-tp", "-tp2"}:
            reason = "ORPHAN_TP"
            break
        if suffix in {"-sl", "-sl2"}:
            reason = "ORPHAN_SL"
            break
    if reason in {"TP1", "TP2", "SL"}:
        _mark_exit_fields(reason)
    return {"reason": reason, "close_price": price,
            "order_ids": selected, "recorded": recorded}


def _record_futures_entry_commission(user_id: int, signal_id: int, symbol: str,
                                     entry_order_id: str | int | None,
                                     keys: tuple[str, str]) -> dict:
    """Persist entry trading fees for a futures plan, exactly once.

    Binance's ``realizedPnl`` only appears on closing fills.  Entry commission
    is therefore tracked separately and subtracted by the session aggregator;
    this prevents the Auto Scan log from overstating a session by silently
    omitting every entry fee.  ``fee_order_ids`` makes websocket/recovery
    retries idempotent.
    """
    from core.analyze import BINANCE_QUOTE_ASSET, DB_PATH, init_auto_scan_db, iso, utc_now
    if entry_order_id in (None, ""):
        return {"recorded": False, "reason": "missing_entry_order_id"}
    from execution import executor
    order_key = str(entry_order_id)
    try:
        fills = executor.futures_user_trades(keys, symbol, order_key)
    except Exception as exc:
        return {"recorded": False, "reason": f"user_trades_error: {exc}"}
    if not fills:
        return {"recorded": False, "reason": "no_fills_yet"}
    quote_upper = BINANCE_QUOTE_ASSET.upper()
    base_asset = str(symbol).upper()
    if base_asset.endswith(quote_upper):
        base_asset = base_asset[:-len(BINANCE_QUOTE_ASSET)]
    commission = 0.0
    unknown_fee_asset = None
    fee_price_cache: dict[str, float | None] = {}
    for fill in fills:
        try:
            fee = float(fill.get("commission") or 0)
            fee_asset = str(fill.get("commissionAsset") or BINANCE_QUOTE_ASSET).upper()
            if fee_asset in {quote_upper, str(fill.get("marginAsset") or "").upper()}:
                commission += fee
            elif fee_asset == base_asset:
                commission += fee * float(fill.get("price") or 0)
            elif fee:
                converted = _convert_fee_to_quote(
                    fee, fee_asset, quote_upper, "futures", fee_price_cache)
                if converted is not None:
                    commission += converted
                else:
                    unknown_fee_asset = fee_asset
        except (TypeError, ValueError):
            continue
    if unknown_fee_asset:
        return {"recorded": False, "reason": f"fee_asset_unconverted:{unknown_fee_asset}"}
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT COALESCE(fee_order_ids, '[]'), COALESCE(entry_commission, 0) "
            "FROM auto_scan_signals WHERE id=? AND user_id=?",
            (signal_id, user_id)).fetchone()
        if not row:
            return {"recorded": False, "reason": "plan_not_found"}
        try:
            seen = set(json.loads(row[0] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            seen = set()
        if order_key in seen:
            return {"recorded": False, "duplicate": True, "commission": commission}
        seen.add(order_key)
        conn.execute(
            "UPDATE auto_scan_signals SET entry_commission=?, fee_order_ids=?, updated_at=? WHERE id=?",
            (float(row[1] or 0) + commission, json.dumps(sorted(seen)), iso(utc_now()), signal_id))
        conn.commit()
    return {"recorded": True, "commission": commission}


_AUTO_SCAN_PNL_REFRESH_LOCK = threading.Lock()


def refresh_auto_scan_futures_pnl(user_id: int | None = None) -> dict:
    """Rebuild Auto Scan Futures P/L from Binance fills, safely and idempotently.

    Binance user streams are the fast path, but missed/duplicate events can leave
    only part of a plan's exit fills in SQLite. This periodic read-only repair
    joins FINISHED algo orders by their plan client-id prefix, then recomputes
    entry/exit fees and realized P/L from the exchange's exact fills.
    """
    from core.analyze import BINANCE_QUOTE_ASSET, DB_PATH, init_auto_scan_db, iso, utc_now
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    if not _AUTO_SCAN_PNL_REFRESH_LOCK.acquire(blocking=False):
        return {"skipped": "refresh already running", "plans": 0, "updated": 0}
    try:
        init_auto_scan_db()
        sql = (
            "SELECT id,user_id,plan_id,symbol,exchange_symbol,direction,entry_order_id,"
            "order_status,close_reason,closed_at,close_price,entry_commission,"
            "realized_pnl,realized_commission,pnl_order_ids,fee_order_ids "
            "FROM auto_scan_signals WHERE mode='futures' AND entry_order_id IS NOT NULL "
            "AND COALESCE(entry_filled,0)=1 "
            "AND COALESCE(order_status,'') NOT IN "
            "('canceled','expired','failed','manual_canceled','user_controlled')"
        )
        params: tuple = ()
        if user_id is not None:
            sql += " AND user_id=?"
            params = (user_id,)
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

        by_user: dict[int, list[dict]] = {}
        for row in rows:
            by_user.setdefault(int(row["user_id"]), []).append(row)
        updated = unresolved = 0

        def _commission_total(fills: list[dict], symbol: str) -> tuple[float, str | None]:
            quote = BINANCE_QUOTE_ASSET.upper()
            base = str(symbol).upper()
            if base.endswith(quote):
                base = base[:-len(quote)]
            total = 0.0
            for fill in fills:
                try:
                    fee = float(fill.get("commission") or 0)
                    asset = str(fill.get("commissionAsset") or quote).upper()
                    if asset in {quote, str(fill.get("marginAsset") or "").upper()}:
                        total += fee
                    elif asset == base:
                        total += fee * float(fill.get("price") or 0)
                    elif fee:
                        return total, asset
                except (TypeError, ValueError):
                    continue
            return total, None

        for uid, user_rows in by_user.items():
            try:
                keys = get_api_keys(uid)
            except KeyError_:
                unresolved += len(user_rows)
                continue
            if not keys:
                unresolved += len(user_rows)
                continue
            by_symbol: dict[str, list[dict]] = {}
            for row in user_rows:
                symbol = str(row.get("exchange_symbol") or row.get("symbol") or "").upper()
                if symbol:
                    by_symbol.setdefault(symbol, []).append(row)

            for symbol, plans in by_symbol.items():
                history = executor.futures_algo_order_history(keys, symbol)
                open_orders = executor.open_futures_algo_orders(keys, symbol)
                if history is None:
                    unresolved += len(plans)
                    continue
                for row in plans:
                    plan_id = str(row.get("plan_id") or "")
                    direction = str(row.get("direction") or "").upper()
                    entry_side = "SELL" if direction == "SHORT" else "BUY"
                    exit_side = "BUY" if direction == "SHORT" else "SELL"
                    if not plan_id or direction not in {"LONG", "SHORT"}:
                        unresolved += 1
                        continue
                    try:
                        entry_fills = executor.futures_user_trades(
                            keys, symbol, row.get("entry_order_id"))
                        if not entry_fills or any(
                                str(fill.get("side") or "").upper() != entry_side
                                for fill in entry_fills):
                            unresolved += 1
                            continue
                        entry_fee, unknown_fee = _commission_total(entry_fills, symbol)
                        if unknown_fee:
                            unresolved += 1
                            continue

                        try:
                            seen_ids = set(json.loads(row.get("pnl_order_ids") or "[]"))
                        except (TypeError, ValueError, json.JSONDecodeError):
                            seen_ids = set()
                        algo_ids = {
                            str(value) for value in (
                                row.get("tp_algo_id"), row.get("tp2_algo_id"),
                                row.get("sl_algo_id"), row.get("sl2_algo_id"))
                            if value not in (None, "")
                        }
                        prefix = f"{plan_id}-"
                        exit_ids = {str(value) for value in seen_ids if value not in (None, "")}
                        for item in history:
                            if not isinstance(item, dict):
                                continue
                            client_id = str(item.get("clientAlgoId") or "")
                            algo_id = str(item.get("algoId") or "")
                            if not (client_id.startswith(prefix) or algo_id in algo_ids):
                                continue
                            status = str(item.get("algoStatus") or item.get("status") or "").upper()
                            actual_order_id = item.get("actualOrderId")
                            if status in {"FINISHED", "FILLED"} and actual_order_id not in (None, ""):
                                exit_ids.add(str(actual_order_id))
                        if not exit_ids:
                            # No exchange-confirmed exit yet. Preserve the ledger;
                            # the separate protection/recovery loop owns position state.
                            continue

                        gross = exit_commission = close_qty = close_notional = 0.0
                        max_exit_ms = 0
                        complete = True
                        for order_id in sorted(exit_ids):
                            fills = executor.futures_user_trades(keys, symbol, order_id)
                            if not fills:
                                complete = False
                                break
                            if any(str(fill.get("side") or "").upper() != exit_side
                                   for fill in fills):
                                complete = False
                                break
                            fee, unknown_fee = _commission_total(fills, symbol)
                            if unknown_fee:
                                complete = False
                                break
                            exit_commission += fee
                            for fill in fills:
                                gross += float(fill.get("realizedPnl") or 0)
                                qty = float(fill.get("qty") or 0)
                                price = float(fill.get("price") or 0)
                                close_qty += qty
                                close_notional += qty * price
                                max_exit_ms = max(max_exit_ms, int(fill.get("time") or 0))
                        if not complete:
                            unresolved += 1
                            continue

                        # Fix stale/missing PNL atomically from the complete exchange
                        # fill set. realized_pnl stores net of exit fees; entry fee
                        # remains separate and is subtracted by the UI aggregators.
                        new_realized = gross - exit_commission
                        new_closed_at = row.get("closed_at")
                        new_close_price = row.get("close_price")
                        plan_open = open_orders is None or any(
                            isinstance(item, dict)
                            and str(item.get("clientAlgoId") or "").startswith(prefix)
                            for item in (open_orders or []))
                        if (str(row.get("order_status") or "").lower() == "closed"
                                and max_exit_ms and not plan_open):
                            new_closed_at = datetime.fromtimestamp(
                                max_exit_ms / 1000, timezone.utc).isoformat()
                            if close_qty > 0:
                                new_close_price = close_notional / close_qty

                        old_ids = sorted(str(x) for x in seen_ids if x not in (None, ""))
                        new_ids = sorted(exit_ids)
                        try:
                            fee_ids = {
                                str(value) for value in
                                json.loads(row.get("fee_order_ids") or "[]")
                                if value not in (None, "")
                            }
                        except (TypeError, ValueError, json.JSONDecodeError):
                            fee_ids = set()
                        fee_ids.add(str(row["entry_order_id"]))
                        changed = (
                            abs(float(row.get("realized_pnl") or 0) - new_realized) > 1e-9
                            or abs(float(row.get("realized_commission") or 0) - exit_commission) > 1e-9
                            or abs(float(row.get("entry_commission") or 0) - entry_fee) > 1e-9
                            or old_ids != new_ids
                            or new_closed_at != row.get("closed_at")
                            or (new_close_price is not None and
                                (row.get("close_price") is None or
                                 abs(float(row["close_price"]) - new_close_price) > 1e-8))
                        )
                        if changed:
                            with sqlite3.connect(DB_PATH) as conn:
                                conn.execute(
                                    "UPDATE auto_scan_signals SET realized_pnl=?,realized_commission=?,"
                                    "entry_commission=?,pnl_order_ids=?,fee_order_ids=?,closed_at=?,"
                                    "close_price=?,updated_at=? WHERE id=? AND user_id=?",
                                    (new_realized, exit_commission, entry_fee,
                                     json.dumps(new_ids), json.dumps(sorted(fee_ids)),
                                     new_closed_at, new_close_price, iso(utc_now()),
                                     row["id"], uid),
                                )
                                conn.commit()
                            updated += 1
                    except Exception as exc:
                        unresolved += 1
                        print(f"[PNL_RECONCILE] user={uid} plan={plan_id} failed: {exc}",
                              flush=True)
        return {"plans": len(rows), "updated": updated, "unresolved": unresolved}
    finally:
        _AUTO_SCAN_PNL_REFRESH_LOCK.release()


def _record_futures_funding_for_session(user_id: int, signal_id: int,
                                        symbol: str, keys: tuple[str, str]) -> dict:
    """Persist Binance funding income into the owning Auto Scan session.

    Binance exposes funding as signed account income, independently from the
    closing order's realized P/L.  The income record has no order/plan id, so
    it is assigned to the session (symbol + session window), never to a plan.
    The unique transaction key makes websocket/REST retries idempotent.
    """
    from core.analyze import DB_PATH, init_auto_scan_db
    from execution import executor
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """SELECT s.id, s.started_at
               FROM auto_scan_signals a
               JOIN auto_scan_sessions s ON s.id=a.session_id
               WHERE a.id=? AND a.user_id=? AND a.mode='futures'""",
            (signal_id, user_id),
        ).fetchone()
    if not row:
        return {"recorded": False, "reason": "session_not_found"}
    session_id, started_at = int(row[0]), row[1]
    start_ms = None
    if started_at:
        try:
            start_ms = int(datetime.fromisoformat(str(started_at)).timestamp() * 1000)
        except (TypeError, ValueError):
            pass
    try:
        income_rows = executor.futures_income(
            keys, symbol, income_type="FUNDING_FEE", start_time=start_ms,
        )
    except Exception as exc:
        return {"recorded": False, "reason": f"income_error: {exc}"}
    inserted = 0
    total = 0.0
    with sqlite3.connect(DB_PATH) as conn:
        for item in income_rows or []:
            try:
                amount = float(item.get("income") or 0)
            except (TypeError, ValueError):
                continue
            if not amount:
                continue
            income_type = str(item.get("incomeType") or "FUNDING_FEE")
            tran_id = str(item.get("tranId") or "")
            if not tran_id:
                # The official endpoint normally supplies tranId. Do not drop
                # a valid event if a connector omits it, but keep retries safe.
                tran_id = f"{item.get('time')}:{income_type}:{amount}:{item.get('asset', '')}"
            cursor = conn.execute(
                """INSERT OR IGNORE INTO auto_scan_session_income
                   (session_id, user_id, symbol, income_type, tran_id, income, asset, income_time)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (session_id, user_id, str(symbol), income_type, tran_id, amount,
                 str(item.get("asset") or ""), item.get("time")),
            )
            if cursor.rowcount:
                inserted += 1
                total += amount
        conn.commit()
    return {"recorded": bool(inserted), "inserted": inserted, "funding": total,
            "session_id": session_id}


def _record_spot_realized_pnl(user_id: int, signal_id: int, symbol: str,
                              entry_order_id: str | int | None,
                              exit_order_id: str | int | None,
                              keys: tuple[str, str]) -> dict:
    """Calculate Spot P/L by replaying the account inventory to the exit fill.

    Spot has no exchange-provided ``realizedPnl``.  A plan's entry order alone is
    therefore not sufficient: earlier/manual buys of the same asset change the
    weighted-average inventory cost.  We replay all account ``myTrades`` from the
    plan start and assign only the target exit order's cash result to this plan.
    """
    from core.analyze import BINANCE_QUOTE_ASSET, DB_PATH
    if exit_order_id in (None, ""):
        return {"recorded": False, "reason": "missing_order_id"}
    from execution import executor
    try:
        with sqlite3.connect(DB_PATH) as conn:
            start_value = conn.execute(
                "SELECT sent_at FROM auto_scan_signals WHERE id=? AND user_id=?",
                (signal_id, user_id)).fetchone()
        start_ms = None
        if start_value and start_value[0]:
            try:
                start_ms = int(datetime.fromisoformat(str(start_value[0])).timestamp() * 1000)
            except (TypeError, ValueError):
                pass
        trades = executor.spot_user_trades(keys, symbol, start_time=start_ms)
    except Exception as exc:
        return {"recorded": False, "reason": f"my_trades_error: {exc}"}
    if not trades:
        return {"recorded": False, "reason": "no_fills_yet"}
    quote = BINANCE_QUOTE_ASSET.upper()
    base = str(symbol).upper()
    if base.endswith(quote):
        base = base[:-len(quote)]
    fee_price_cache: dict[str, float | None] = {}

    def _replay(trade_rows: list[dict]) -> dict:
        qty_held = 0.0
        cost_held = 0.0
        target_net = 0.0
        target_seen = False
        unknown_fee_asset = None
        for trade in sorted(trade_rows, key=lambda x: (int(x.get("time") or 0), str(x.get("id") or ""))):
            qty = float(trade.get("qty") or 0)
            price = float(trade.get("price") or 0)
            quote_qty = float(trade.get("quoteQty") or price * qty)
            fee = float(trade.get("commission") or 0)
            fee_asset = str(trade.get("commissionAsset") or "").upper()
            order_key = str(trade.get("orderId") or "")
            if qty <= 0 or price <= 0:
                continue
            if bool(trade.get("isBuyer")):
                net_qty = qty - fee if fee_asset == base else qty
                buy_cost = quote_qty + (fee if fee_asset == quote else 0.0)
                if fee_asset not in {"", base, quote} and fee:
                    converted = _convert_fee_to_quote(
                        fee, fee_asset, quote, "spot", fee_price_cache)
                    if converted is not None:
                        buy_cost += converted
                    else:
                        unknown_fee_asset = fee_asset
                qty_held += max(0.0, net_qty)
                cost_held += buy_cost
                continue
            consumed = qty + (fee if fee_asset == base else 0.0)
            if qty_held <= 0 or consumed > qty_held + 1e-9:
                return {"ok": False, "reason": "incomplete_spot_inventory"}
            avg_cost = cost_held / qty_held
            proceeds = quote_qty - (fee if fee_asset == quote else 0.0)
            if fee_asset == base:
                proceeds -= fee * price
            elif fee_asset not in {"", quote} and fee:
                converted = _convert_fee_to_quote(
                    fee, fee_asset, quote, "spot", fee_price_cache)
                if converted is not None:
                    proceeds -= converted
                else:
                    unknown_fee_asset = fee_asset
            if order_key == str(exit_order_id):
                target_seen = True
                target_net += proceeds - avg_cost * consumed
            qty_held -= consumed
            cost_held = max(0.0, cost_held - avg_cost * consumed)
        if not target_seen:
            return {"ok": False, "reason": "exit_fill_not_found"}
        if unknown_fee_asset:
            return {"ok": False, "reason": f"fee_asset_unconverted:{unknown_fee_asset}"}
        return {"ok": True, "net": target_net}

    replayed = _replay(trades)
    if not replayed.get("ok") and replayed.get("reason") == "incomplete_spot_inventory" and start_ms is not None:
        try:
            full_trades = executor.spot_user_trades(keys, symbol, start_time=None)
            if full_trades:
                replayed = _replay(full_trades)
        except Exception:
            pass
    if not replayed.get("ok"):
        return {"recorded": False, "reason": str(replayed.get("reason") or "replay_failed")}
    return _record_plan_pnl_value(user_id, signal_id, str(exit_order_id), float(replayed["net"]), 0.0)


def _record_spot_realized_pnl_retry(user_id: int, signal_id: int, symbol: str,
                                    entry_order_id, exit_order_id: str,
                                    keys: tuple[str, str], attempts: int = 5) -> dict:
    """Retry spot trade replay briefly; fills can lag the MARKET sell response."""
    result: dict = {"recorded": False, "reason": "not_attempted"}
    for index in range(max(1, attempts)):
        result = _record_spot_realized_pnl(
            user_id, signal_id, symbol, entry_order_id, exit_order_id, keys)
        if result.get("recorded") or result.get("duplicate"):
            return result
        reason = str(result.get("reason") or "")
        if reason not in {"no_fills_yet", "exit_fill_not_found"} \
                and not reason.startswith("user_trades_error"):
            return result
        if index + 1 < attempts:
            time.sleep(1.0)
    return result


def _record_plan_pnl_value(user_id: int, signal_id: int, order_id: str,
                           net: float, commission: float) -> dict:
    from core.analyze import DB_PATH, init_auto_scan_db, iso, utc_now
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT COALESCE(pnl_order_ids, '[]'), COALESCE(realized_pnl, 0), COALESCE(realized_commission, 0) FROM auto_scan_signals WHERE id=? AND user_id=?", (signal_id, user_id)).fetchone()
        if not row:
            return {"recorded": False, "reason": "plan_not_found"}
        try:
            seen = set(json.loads(row[0] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            seen = set()
        if order_id in seen:
            return {"recorded": False, "duplicate": True, "net": net}
        seen.add(order_id)
        conn.execute("UPDATE auto_scan_signals SET realized_pnl=?, realized_commission=?, pnl_order_ids=?, updated_at=? WHERE id=?", (float(row[1] or 0) + net, float(row[2] or 0) + commission, json.dumps(sorted(seen)), iso(utc_now()), signal_id))
        conn.commit()
    return {"recorded": True, "net": net, "commission": commission}


def resolve_spot_flat_close(user_id: int, signal_id: int, symbol: str,
                            keys: tuple[str, str], entry_order_id=None,
                            plan_id: str = "", qty: float | None = None) -> dict:
    """Classify HOW a Spot plan closed when its coins are already sold and record PnL.

    Spot has no conditional algo history to inspect, so the closing order comes from
    ``myTrades`` SELL fills after the entry fill. Each closing order's ``clientOrderId``
    tells us who sold:
      - this plan's own OCO leg (``-tp``/``-tp2``/``-sl``/``-sl2``) → TP1/TP2/SL;
      - another bot plan's OCO leg → ORPHAN_TP / ORPHAN_SL (a leftover order from an
        old/deleted plan sold these coins);
      - any other sell order → MANUAL (sold outside the bot, e.g. Binance app).
    Returns ``{"reason", "close_price", "order_ids", "recorded"}``.
    """
    from core.analyze import DB_PATH, init_auto_scan_db
    from execution import executor

    prefix = f"{plan_id}-" if plan_id else ""

    def _fills(order_id=None, start_time=None) -> list[dict]:
        try:
            if order_id not in (None, ""):
                return executor.spot_user_trades(keys, symbol, order_id=order_id) or []
            return executor.spot_user_trades(keys, symbol, start_time=start_time) or []
        except Exception:
            return []

    def _leg_suffix(client_id: str) -> str | None:
        for suffix in ("-tp2", "-sl2", "-tp", "-sl"):
            if client_id.endswith(suffix):
                return suffix
        return None

    entry_ms = 0
    entry_qty = 0.0
    for fill in _fills(order_id=entry_order_id):
        try:
            entry_ms = max(entry_ms, int(fill.get("time") or 0))
            entry_qty += float(fill.get("qty") or 0)
        except (TypeError, ValueError):
            continue
    target_qty = float(qty or entry_qty or 0)
    trades = _fills(start_time=entry_ms or None)
    if not trades and entry_ms:
        trades = _fills()
    candidates: list[tuple[int, str, dict]] = []
    for fill in trades:
        if bool(fill.get("isBuyer")):
            continue
        try:
            moment = int(fill.get("time") or 0)
        except (TypeError, ValueError):
            moment = 0
        if entry_ms and moment < entry_ms:
            continue
        order_id = str(fill.get("orderId") or "")
        if not order_id or order_id == str(entry_order_id or ""):
            continue
        candidates.append((moment, order_id, fill))
    candidates.sort(key=lambda item: item[0])

    selected: list[str] = []
    close_qty = 0.0
    close_notional = 0.0
    for _moment, order_id, fill in candidates:
        if order_id not in selected:
            selected.append(order_id)
        try:
            q = float(fill.get("qty") or 0)
            p = float(fill.get("price") or 0)
        except (TypeError, ValueError):
            q = p = 0.0
        close_qty += q
        close_notional += q * p
        if target_qty > 0 and close_qty >= target_qty * 0.99:
            break
    if not selected:
        return {"reason": None, "close_price": None, "order_ids": [], "recorded": False}

    reason = "MANUAL"
    base = executor.SPOT_API_BASE
    for order_id in selected:
        client_id = ""
        try:
            info = executor.spot_order_state_by_id(base, keys, symbol, order_id)
            client_id = str(info.get("client_order_id") or "")
        except Exception:
            client_id = ""
        suffix = _leg_suffix(client_id) if client_id else None
        if not suffix:
            continue
        owner = client_id[: -len(suffix)]
        if prefix and owner == plan_id:
            if suffix in {"-tp", "-tp2"}:
                reason = "TP2" if suffix == "-tp2" else "TP1"
            else:
                reason = "SL"
            break
        if owner.startswith("spot-"):
            reason = "ORPHAN_TP" if suffix in {"-tp", "-tp2"} else "ORPHAN_SL"
            break

    recorded = False
    for order_id in selected:
        result = _record_spot_realized_pnl_retry(
            user_id, signal_id, symbol, entry_order_id, order_id, keys)
        if result.get("recorded") or result.get("duplicate"):
            recorded = True

    if reason in {"TP1", "TP2", "SL"}:
        assignment = {
            "TP1": "tp1_filled=1",
            "TP2": "tp2_filled=1",
            "SL": "sl_filled=1, sl1_filled=1",
        }[reason]
        try:
            init_auto_scan_db()
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    f"UPDATE auto_scan_signals SET {assignment} WHERE id=?",
                    (signal_id,))
                conn.commit()
        except Exception:
            pass

    return {"reason": reason,
            "close_price": (close_notional / close_qty) if close_qty > 0 else None,
            "order_ids": selected, "recorded": recorded}
