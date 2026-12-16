"""Binance market-data / account-read helpers (moved verbatim out of binance_executor).

Pure read helpers: transport (signed_request / public_get), exchange filters and
minimum-notional maths, plus the position / order / fill readers.

Everything that stays behind in ``binance_executor`` (``ExecutorError``, the
``*_API_BASE`` constants, ``spot_fill_fees``, ``_safe_log``) is imported lazily
inside the function bodies.  That keeps the circular import out of module load and,
more importantly, keeps ``monkeypatch.setattr(binance_executor, ...)`` working: the
moved helpers still resolve those names through binance_executor at call time.
"""
import hashlib
import hmac
import math
import time
import urllib.parse

import requests


_FILTER_CACHE: dict = {}


# ─── Request infrastructure ─────────────────────────────────────────────────────────

# serverTime - localTime offset (ms), stored per host.
# A few seconds of local clock drift makes Binance return -1021 and BLOCK ALL orders (futures and spot).
_TIME_OFFSET_MS: dict[str, int] = {}


def _time_path(path: str) -> str:
    return "/fapi/v1/time" if path.startswith("/fapi") else "/api/v3/time"


def _sync_server_time(base: str, path: str) -> None:
    """Measure serverTime - localTime (public endpoint, no signature needed)."""
    try:
        r = requests.get(f"{base}{_time_path(path)}", timeout=10)
        _TIME_OFFSET_MS[base] = int(r.json()["serverTime"]) - int(time.time() * 1000)
    except Exception:
        _TIME_OFFSET_MS[base] = 0


def signed_request(base: str, api_key: str, secret: str, method: str, path: str, params: dict) -> dict:
    """Send a signed request; raise ExecutorError when Binance returns an error code (<0 or >=400).

    - Network errors (timeout/reset) are wrapped as ExecutorError(-1000) so every cleanup branch
      (cancel entry, close position) catches them — if they escaped raw, the `except ExecutorError`
      paths would skip cleanup and leave a naked position.
    - Syncs the clock with the server and retries once on -1021 (clock skew).
    """
    from execution.executor import ExecutorError  # lazy: circular-import guard
    params = dict(params)
    params["recvWindow"] = 5000
    url = f"{base}{path}"

    for attempt in range(2):
        if base not in _TIME_OFFSET_MS:
            _sync_server_time(base, path)
        params["timestamp"] = int(time.time() * 1000) + int(_TIME_OFFSET_MS.get(base, 0))
        params.pop("signature", None)
        query = urllib.parse.urlencode(params)
        params["signature"] = hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()

        try:
            # Use requests.request to PRESERVE the method. Previously the branch was
            # "if GET ... else requests.post" → every DELETE was sent as POST
            # (POST /fapi/v1/order = place an order, not cancel) → cancelling pending orders never worked.
            r = requests.request(method, url, params=params if method == "GET" else None,
                                 data=None if method == "GET" else params,
                                 headers={"X-MBX-APIKEY": api_key}, timeout=15)
        except requests.RequestException as exc:
            raise ExecutorError(-1000, f"lỗi mạng khi gọi {path}: {exc.__class__.__name__}")

        try:
            data = r.json()
        except Exception:
            raise ExecutorError(r.status_code, f"response không phải JSON: {r.text[:200]}")

        code: int = r.status_code
        msg = str(data)
        if isinstance(data, dict) and data.get("code") is not None:
            try:
                code = int(data["code"])
            except Exception:
                code = r.status_code
            msg = str(data.get("msg") or data)

        if code == -1021 and attempt == 0:
            # Local clock drifted from server → re-measure the offset and retry exactly once.
            _sync_server_time(base, path)
            continue
        if isinstance(data, dict) and data.get("code") is not None and code != 200:
            raise ExecutorError(code, msg)
        if r.status_code >= 400:
            raise ExecutorError(r.status_code, msg)
        return data if isinstance(data, dict) else {"data": data}

    raise ExecutorError(-1021, "đồng bộ giờ với server thất bại")


def public_get(base: str, path: str, params: dict | None = None) -> dict:
    from execution.executor import ExecutorError  # lazy: circular-import guard
    try:
        r = requests.get(f"{base}{path}", params=params or {}, timeout=10)
    except requests.RequestException as exc:
        raise ExecutorError(-1000, f"lỗi mạng khi gọi {path}: {exc.__class__.__name__}")
    data = r.json()
    if r.status_code >= 400:
        raise ExecutorError(r.status_code, str(data))
    return data


def _market_filters(base: str, api_key: str, secret: str, symbol: str, spot: bool) -> dict:
    """tickSize + stepSize + minNotional (cached per process session)."""
    from execution.executor import ExecutorError, public_get  # lazy: circular-import guard
    key = (base, symbol, spot)
    if key in _FILTER_CACHE:
        return _FILTER_CACHE[key]
    path = "/api/v3/exchangeInfo" if spot else "/fapi/v1/exchangeInfo"
    info = public_get(base, path, {"symbol": symbol})
    sym = next((s for s in info.get("symbols", []) if s.get("symbol") == symbol), None)
    if sym is None:
        raise ExecutorError(-1121, f"{symbol} không tồn tại trên {base}")
    out = {"tick": 0.01, "step": 0.001, "min_notional": None, "margin_asset": None,
           "base_asset": None, "min_qty": 0.0, "max_order_lists": None}
    out["base_asset"] = sym.get("baseAsset")
    if not spot:
        out["margin_asset"] = sym.get("marginAsset")
    for f in sym.get("filters", []):
        ft = f.get("filterType")
        if ft == "PRICE_FILTER":
            out["tick"] = float(f["tickSize"])
        elif ft == "LOT_SIZE":
            out["step"] = float(f["stepSize"])
            out["min_qty"] = float(f.get("minQty") or 0)
        elif ft in ("MIN_NOTIONAL", "NOTIONAL"):
            # Both Spot and Futures need it — without this check, orders below the minimum notional
            # are only rejected by the exchange (-1013) after being sent.
            raw = f.get("notional") or f.get("minNotional")
            if raw is not None:
                out["min_notional"] = float(raw)
        elif ft == "MAX_NUM_ORDER_LISTS":
            # Spot caps the number of concurrent OCO lists per symbol. A plan with tp2 needs 2 OCOs
            # so it easily hits the cap — knowing this cap upfront lets us free a slot before.
            raw = f.get("maxNumOrderLists") or f.get("limit")
            if raw is not None:
                out["max_order_lists"] = int(raw)
    _FILTER_CACHE[key] = out
    return out


def min_order_usdt(base: str, symbol: str, spot: bool, leverage: int = 1,
                   price: float | None = None) -> dict:
    """Minimum USDT for an order to pass the exchange's real filters.

    An order is rejected when it violates 1 of 2 filters:
      1. notional < minNotional   → need qty_coin * price >= min_notional
      2. qty_coin < stepSize      → flooring to 0 makes the exchange reject it outright

    Therefore round the QUANTITY UP to a stepSize multiple before computing minimum USDT.
    If you only take minNotional/price and round quantity down when placing, the actual
    value can end up below minNotional and Binance rejects it.

      spot:    usdt_min = required_qty * price
      futures: usdt_min = required_qty * price / leverage

    Returns a dict with both `usdt_min` (the number to enter) and the calculation so the UI can explain it.
    `price` None → fetch the real current price from the ticker for accuracy.
    """
    from execution.executor import _market_filters, public_get  # lazy: circular-import guard
    flt = _market_filters(base, "", "", symbol, spot)
    if price is None:
        path = "/api/v3/ticker/price" if spot else "/fapi/v1/ticker/price"
        price = float(public_get(base, path, {"symbol": symbol}).get("price") or 0)
    price = float(price or 0)
    min_notional = float(flt.get("min_notional") or 0)
    step = float(flt.get("step") or 0)
    min_qty = float(flt.get("min_qty") or 0)

    if price <= 0:
        return {"usdt_min": None, "reason": f"khong doc duoc gia cua {symbol} tren {base}"}

    raw_required_qty = max(min_qty, min_notional / price, step)
    if step > 0:
        # Ceil by step so the quantity actually sent later still meets minQty/minNotional.
        required_qty = math.ceil(raw_required_qty / step - 1e-12) * step
        required_qty = round(required_qty, 10)
    else:
        required_qty = raw_required_qty
    need_notional = required_qty * price
    lev = max(1, int(leverage or 1)) if not spot else 1
    usdt_min = need_notional / lev
    return {
        "usdt_min": usdt_min,
        "symbol": symbol,
        "market": "spot" if spot else "futures",
        "leverage": lev,
        "price": price,
        "min_notional": min_notional,
        "step_size": step,
        "min_qty": min_qty,
        "required_qty": required_qty,
        "required_notional": need_notional,
        "reason": (
            f"notional toi thieu {min_notional:g} USDT"
            + (f" / don bay x{lev}" if not spot else "")
        ),
    }


def get_futures_margin_type(keys: tuple[str, str], symbol: str) -> str:
    """'cross' | 'isolated' of the symbol that has a position; no position → 'cross'.

    Binance has no endpoint to read margin type when no position is held — the default
    for a new account is CROSS, so 'no position' is treated as cross. The response may
    come as a LIST or WRAPPED {"data": [...]} — getting the form wrong reads it
    as 'cross' and skips the ISOLATED guard (seen in practice).
    """
    from execution.executor import FUTURES_API_BASE, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    data = signed_request(FUTURES_API_BASE, api_key, secret, "GET",
                          "/fapi/v2/positionRisk", {"symbol": str(symbol).upper()})
    if isinstance(data, dict):
        inner = data.get("data")
        if not isinstance(inner, list):
            inner = data.get("positions") if isinstance(data.get("positions"), list) else []
        data = inner
    positions = data if isinstance(data, list) else []
    for pos in positions:
        if str(pos.get("symbol") or "").upper() == str(symbol).upper():
            return str(pos.get("marginType") or "cross").lower()
    return "cross"


def futures_user_trades(keys: tuple[str, str], symbol: str,
                        order_id: str | int | None = None) -> list[dict]:
    """Return the actual Futures fills for one order.

    ``realizedPnl`` is Binance's realized result for that fill and therefore already
    reflects the exchange's position-side average entry.  The caller must group these
    fills by the plan's *actual* triggered order id; never derive plan P/L from
    positionRisk.entryPrice.
    """
    from execution.executor import FUTURES_API_BASE, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    params: dict = {"symbol": str(symbol)}
    if order_id not in (None, ""):
        params["orderId"] = int(order_id) if str(order_id).isdigit() else str(order_id)
    raw = signed_request(FUTURES_API_BASE, api_key, secret, "GET", "/fapi/v1/userTrades", params)
    if isinstance(raw, dict):
        rows = raw.get("data") or raw.get("trades") or []
    else:
        rows = raw or []
    return [row for row in rows if isinstance(row, dict)]


def futures_income(keys: tuple[str, str], symbol: str,
                   income_type: str = "FUNDING_FEE",
                   start_time: int | None = None,
                   end_time: int | None = None) -> list[dict]:
    """Read account income such as funding fees for a Futures symbol."""
    from execution.executor import FUTURES_API_BASE, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    params: dict = {"symbol": str(symbol), "incomeType": income_type, "limit": 1000}
    if start_time is not None:
        params["startTime"] = int(start_time)
    if end_time is not None:
        params["endTime"] = int(end_time)
    raw = signed_request(FUTURES_API_BASE, api_key, secret, "GET", "/fapi/v1/income", params)
    rows = raw.get("data") if isinstance(raw, dict) else raw
    return [row for row in (rows or []) if isinstance(row, dict)]


def spot_user_trades(keys: tuple[str, str], symbol: str,
                     order_id: str | int | None = None,
                     start_time: int | None = None) -> list[dict]:
    """Return Spot fills for one order, used for plan-level realized P/L."""
    from execution.executor import SPOT_API_BASE, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    params: dict = {"symbol": str(symbol)}
    if order_id not in (None, ""):
        params["orderId"] = int(order_id) if str(order_id).isdigit() else str(order_id)
    if start_time is not None:
        params["startTime"] = int(start_time)
    params["limit"] = 1000
    raw = signed_request(SPOT_API_BASE, api_key, secret, "GET", "/api/v3/myTrades", params)
    rows = raw.get("data") if isinstance(raw, dict) else raw
    return [row for row in (rows or []) if isinstance(row, dict)]


def spot_protection_state(base: str, keys: tuple[str, str], symbol: str,
                          plan_id: str, *, expect_tp1: bool = True,
                          expect_tp2: bool = True) -> dict:
    """Check every protection leg of one Spot plan on the exchange.

    `spot_pending_state` only asks for TP1/TP2, so a user can cancel SL without
    the bot noticing. This companion checks all expected legs and reports which
    ones are missing/canceled so protection can be rebuilt instead of silently
    closing the ledger or leaving the position naked.
    """
    from execution.executor import ExecutorError, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    expected = []
    if expect_tp1:
        expected.extend((("tp1", f"{plan_id}-tp"), ("sl1", f"{plan_id}-sl")))
    if expect_tp2:
        expected.extend((("tp2", f"{plan_id}-tp2"), ("sl2", f"{plan_id}-sl2")))
    statuses: dict[str, str] = {}
    filled_details: dict[str, dict] = {}
    unknown = False
    for leg, client_id in expected:
        try:
            info = signed_request(base, api_key, secret, "GET", "/api/v3/order",
                                  {"symbol": symbol, "origClientOrderId": client_id})
        except ExecutorError as exc:
            if exc.code in (-2011, 404):
                statuses[leg] = "MISSING"
                continue
            unknown = True
            statuses[leg] = "UNKNOWN"
            continue
        except Exception:
            unknown = True
            statuses[leg] = "UNKNOWN"
            continue
        status_upper = str(info.get("status") or "UNKNOWN").upper()
        statuses[leg] = status_upper
        if status_upper == "FILLED":
            try:
                filled_qty = float(info.get("executedQty") or 0)
                filled_quote = float(info.get("cummulativeQuoteQty") or 0)
            except (TypeError, ValueError):
                filled_qty = filled_quote = 0.0
            if filled_qty > 0 and filled_quote > 0:
                price_val = filled_quote / filled_qty
            else:
                try:
                    price_val = float(info.get("price") or info.get("stopPrice") or 0) or None
                except (TypeError, ValueError):
                    price_val = None
            filled_details[leg] = {
                "order_id": info.get("orderId"),
                "price": price_val,
            }
    alive = any(status in {"NEW", "PARTIALLY_FILLED", "PENDING_NEW"}
                for status in statuses.values())
    filled = [leg for leg, status in statuses.items() if status == "FILLED"]
    missing = [leg for leg, status in statuses.items()
               if status in {"MISSING", "CANCELED", "EXPIRED", "REJECTED"}]
    primary_leg = next((leg for leg in ("sl2", "sl1", "tp2", "tp1") if leg in filled_details), None)
    primary_detail = filled_details.get(primary_leg or "") or {}
    return {
        "alive": alive,
        "filled": filled,
        "missing": missing,
        "unknown": unknown,
        "statuses": statuses,
        "complete": bool(expected) and not unknown and not missing and not filled,
        "filled_leg": primary_leg,
        "filled_order_id": primary_detail.get("order_id"),
        "filled_price": primary_detail.get("price"),
        "filled_details": filled_details,
    }


def spot_order_state(base: str, keys: tuple[str, str], symbol: str,
                     client_order_id: str) -> dict:
    """Spot order status by clientOrderId.

    Used by recovery and the fill-wait loop: re-query the old MARKET BUY by newClientOrderId
    before daring to do anything else — avoids double-buying when unsure the order reached the exchange.
    Returns executed_qty/fee/sellable_qty too so protection can be restored for the right coins.
    """
    from execution.executor import _market_filters, signed_request, spot_fill_fees  # lazy: circular-import guard
    api_key, secret = keys
    info = signed_request(base, api_key, secret, "GET", "/api/v3/order",
                          {"symbol": symbol, "origClientOrderId": client_order_id})
    executed, fee_qty, fee_asset, sellable = spot_fill_fees(
        info, _market_filters(base, api_key, secret, symbol, spot=True).get("base_asset") or "")
    return {"status": info.get("status") or "UNKNOWN", "executed": executed,
            "fee_qty": fee_qty, "fee_asset": fee_asset, "sellable_qty": sellable,
            "order_id": info.get("orderId"), "fills": info.get("fills")}


def futures_entry_state(base: str, keys: tuple[str, str], symbol: str, order_id) -> dict:
    """Futures entry order status by orderId: {"status", "executed"}."""
    from execution.executor import signed_request  # lazy: circular-import guard
    api_key, secret = keys
    info = signed_request(base, api_key, secret, "GET", "/fapi/v1/order",
                          {"symbol": symbol, "orderId": order_id})
    return {"status": info.get("status") or "UNKNOWN",
            "executed": float(info.get("executedQty") or 0)}


def has_open_futures_position(keys: tuple[str, str], symbol: str) -> bool | None:
    """Whether the symbol has a futures position. None if it cannot be read (no guessing)."""
    from execution.executor import FUTURES_API_BASE, signed_request  # lazy: circular-import guard
    base, (api_key, secret) = FUTURES_API_BASE, keys
    try:
        rows = signed_request(base, api_key, secret, "GET", "/fapi/v2/positionRisk",
                              {"symbol": symbol})
    except Exception:
        return None
    items = rows.get("data") if isinstance(rows, dict) else rows
    if isinstance(items, dict):
        items = [items]
    for row in items or []:
        if row.get("symbol") != symbol:
            continue
        try:
            if abs(float(row.get("positionAmt") or 0)) > 0:
                return True
        except Exception:
            return None
    return False


def open_futures_algo_orders(keys: tuple[str, str], symbol: str) -> list[dict] | None:
    """Read the open conditional algos of the exact symbol.

    ``None`` means the status could not be determined (network error/odd response), different
    from ``[]`` which means read successfully with no open algos. Callers must not treat
    ``None`` as an empty list, to avoid cancelling protection by mistake.
    """
    from execution.executor import FUTURES_API_BASE, _safe_log, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    try:
        raw = signed_request(FUTURES_API_BASE, api_key, secret,
                             "GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol})
    except Exception as exc:
        _safe_log(f"[FUTURES_ALGO_READ] khong doc duoc algo mo {symbol}: {exc}")
        return None
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("data"), list):
        return raw["data"]
    # A dict response without data is not enough evidence to conclude there are no orders.
    return None


def futures_algo_order_history(keys: tuple[str, str], symbol: str) -> list[dict] | None:
    """Read recent conditional-order history for reconciliation.

    ``openAlgoOrders`` only tells us what is still open.  After a STOP/TP algo
    triggers, it disappears from that endpoint, so cleanup must be able to
    distinguish a triggered algo from one that was manually canceled or whose
    event was missed by the websocket.
    """
    from execution.executor import FUTURES_API_BASE, _safe_log, signed_request  # lazy: circular-import guard
    api_key, secret = keys
    try:
        raw = signed_request(FUTURES_API_BASE, api_key, secret,
                             "GET", "/fapi/v1/allAlgoOrders", {"symbol": symbol})
    except Exception as exc:
        _safe_log(f"[FUTURES_ALGO_HISTORY] khong doc duoc lich su {symbol}: {exc}")
        return None
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("data"), list):
        return raw["data"]
    return None
