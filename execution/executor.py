"""Place real Binance orders from a plan (futures: limit + TP/SL algo; spot: market/limit + OCO).

Uses only requests + HMAC-SHA256. Base URL comes from env:
  FUTURES_API_BASE (default https://fapi.binance.com)
  SPOT_API_BASE    (default https://api.binance.com)
"""
import math
import os
import time
from datetime import datetime, time as dt_time, timedelta, timezone

_VN_TZ = timezone(timedelta(hours=7))


def _sleep_window_hours() -> tuple[int, int]:
    try:
        sleep_h = int(os.getenv("AUTOSCAN_SLEEP_HOUR_VN", "0") or 0)
        wake_h = int(os.getenv("AUTOSCAN_WAKE_HOUR_VN", "7") or 7)
    except ValueError:
        return 0, 7
    return max(0, min(23, sleep_h)), max(0, min(23, wake_h))


def sleep_overlap_ms(start_ms: int, end_ms: int) -> int:
    """Milliseconds inside the VN night window (00:00–07:00 by default)."""
    if end_ms <= start_ms:
        return 0
    sleep_h, wake_h = _sleep_window_hours()
    if sleep_h == wake_h:
        return 0
    start = datetime.fromtimestamp(start_ms / 1000, _VN_TZ)
    end = datetime.fromtimestamp(end_ms / 1000, _VN_TZ)
    total = 0.0
    day = start.date() - timedelta(days=1)
    last = end.date() + timedelta(days=1)
    while day <= last:
        if sleep_h < wake_h:
            window_start = datetime.combine(day, dt_time(sleep_h), _VN_TZ)
            window_end = datetime.combine(day, dt_time(wake_h), _VN_TZ)
        else:
            window_start = datetime.combine(day, dt_time(sleep_h), _VN_TZ)
            window_end = datetime.combine(day + timedelta(days=1), dt_time(wake_h), _VN_TZ)
        overlap_start = max(start, window_start)
        overlap_end = min(end, window_end)
        if overlap_end > overlap_start:
            total += (overlap_end - overlap_start).total_seconds() * 1000
        day += timedelta(days=1)
    return int(total)

def _safe_log(msg: str) -> None:
    """Windows-console-safe log (cp1252) — Vietnamese with diacritics raises UnicodeEncodeError.

    Log at the same level as a bot crash if the bot treats it as an error — use for every log at import time.
    """
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.getenv(name)
    try:
        value = int(str(raw).strip()) if raw not in (None, "") else int(default)
    except (TypeError, ValueError):
        value = int(default)
    return max(minimum, value) if minimum is not None else value


FUTURES_API_BASE = (os.getenv("FUTURES_API_BASE")
                    or "https://fapi.binance.com").rstrip("/")
SPOT_API_BASE = (os.getenv("SPOT_API_BASE")
                 or "https://api.binance.com").rstrip("/")

from execution.market import _FILTER_CACHE, _TIME_OFFSET_MS, _market_filters, _sync_server_time, _time_path, futures_algo_order_history, futures_entry_state, futures_income, futures_user_trades, get_futures_margin_type, has_open_futures_position, min_order_usdt, open_futures_algo_orders, public_get, signed_request, spot_order_state, spot_protection_state, spot_user_trades  # noqa: F401  (re-exported for call sites)
# Cache spot fee rate per host (account-level, rarely changes).
# Max wait for Binance to update executedQty after a MARKET BUY.
SPOT_FILL_TIMEOUT_SECONDS = _env_int("SPOT_FILL_TIMEOUT_SECONDS", 30, minimum=1)
# Market BUY usually fills immediately, but Binance needs a short window to update
# the coin balance before it accepts the OCO sell order.
SPOT_OCO_DELAY_SECONDS = _env_int("SPOT_OCO_DELAY_SECONDS", 3, minimum=0)
# TTL for futures LIMIT entry orders (default 24h = 86400s). When expired:
# - Cancel the still-open GTC entry
# - Cancel the accompanying TP/SL algo (if the entry has not filled)
# - Do not cancel if the entry has partially/fully filled
FUTURES_ENTRY_TTL_SECONDS = _env_int("FUTURES_ENTRY_TTL_SECONDS", 86400, minimum=1)
# TTL for Spot LIMIT entries awaiting a fill (default 72h). Expires unfilled → cancel the entry.
SPOT_ENTRY_TTL_SECONDS = _env_int("SPOT_ENTRY_TTL_SECONDS", 259200, minimum=1)


class ExecutorError(RuntimeError):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code = code
        self.msg = msg


def api_key_permissions(keys: tuple[str, str]) -> dict | None:
    """Actual permission toggles of the API key, or None when unreadable.

    ``/api/v3/account`` and ``/fapi/v2/account`` expose the ACCOUNT-level
    ``canTrade`` flag, which stays true even when the API key itself is
    read-only. ``/sapi/v1/account/apiRestrictions`` is the only endpoint that
    reports the per-key toggles (Enable Reading / Spot & Margin / Futures).
    """
    api_key, secret = keys
    try:
        payload = signed_request(
            SPOT_API_BASE, api_key, secret, "GET",
            "/sapi/v1/account/apiRestrictions", {},
        )
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    # A real response always carries both toggles; anything else (proxy error page
    # or an unexpected payload) is treated as unreadable so callers fall back to
    # the account-level canTrade check instead of reporting a false "trading disabled".
    if not any(flag in payload for flag in ("enableSpotAndMarginTrading", "enableFutures")):
        return None
    return payload


def validate_api_credentials(keys: tuple[str, str], markets: tuple[str, ...] | list[str]) -> dict:
    """Validate credentials and trading permission without placing an order.

    Binance's account endpoints are signed USER_DATA reads.  They prove that the
    key/secret pair is valid for the requested market and expose ``canTrade``;
    no order, balance mutation, or fee is generated.  Markets are checked
    independently because one shared key may be enabled for Spot only,
    Futures only, or both.

    The account's ``canTrade`` is not enough: a read-only API key still returns
    ``canTrade=true``. The real per-key toggles come from
    ``/sapi/v1/account/apiRestrictions`` (``enableSpotAndMarginTrading`` and
    ``enableFutures``), so those flags gate ``ok`` whenever they are readable.

    The return value is safe to show to a user: it never contains credentials.
    Each market has ``ok`` plus a short ``error`` when validation fails.
    """
    api_key, secret = keys
    result: dict[str, dict] = {}
    endpoints = {
        "spot": (SPOT_API_BASE, "/api/v3/account"),
        "futures": (FUTURES_API_BASE, "/fapi/v2/account"),
    }
    permission_flags = {
        "spot": "enableSpotAndMarginTrading",
        "futures": "enableFutures",
    }
    requested = list(dict.fromkeys(str(m).lower() for m in (markets or ())))
    restrictions = api_key_permissions(keys) if requested else None
    for market in requested:
        target = endpoints.get(market)
        if target is None:
            result[market] = {"ok": False, "error": "market không hợp lệ"}
            continue
        base, path = target
        try:
            account = signed_request(base, api_key, secret, "GET", path, {})
            can_trade = account.get("canTrade") if isinstance(account, dict) else None
            if can_trade is False:
                result[market] = {
                    "ok": False,
                    "key_valid": True,
                    "error": "API key hợp lệ nhưng tài khoản chưa được phép giao dịch",
                }
            elif can_trade is not True:
                result[market] = {
                    "ok": False,
                    "key_valid": True,
                    "error": "Binance không trả về quyền giao dịch của tài khoản",
                }
            elif restrictions is not None and permission_flags.get(market):
                allowed = restrictions.get(permission_flags[market])
                label = "Spot & Margin" if market == "spot" else "Futures"
                if allowed is False:
                    result[market] = {
                        "ok": False,
                        "key_valid": True,
                        "error": f"API key chưa bật quyền giao dịch {label}",
                    }
                elif allowed is not True:
                    result[market] = {
                        "ok": False,
                        "key_valid": True,
                        "error": f"Binance không trả về quyền giao dịch {label} của API key",
                    }
                else:
                    result[market] = {"ok": True, "key_valid": True, "can_trade": True}
            else:
                result[market] = {"ok": True, "key_valid": True, "can_trade": True}
        except ExecutorError as exc:
            if exc.code in (-2014, -2015, -1022):
                error = "API key/secret sai, thiếu quyền hoặc IP VPS chưa whitelist"
            elif exc.code in (-1003, 418, 429):
                error = "Binance đang giới hạn tần suất, thử lại sau"
            elif exc.code == -1000:
                error = "không kết nối được Binance"
            else:
                error = f"Binance từ chối kiểm tra ({exc.code})"
            result[market] = {"ok": False, "error": error, "code": exc.code}
        except Exception:
            # Do not leak response bodies or secrets to Telegram/logs.
            result[market] = {"ok": False, "error": "lỗi không xác định khi kiểm tra Binance"}
    return result


def futures_max_leverage(base: str, api_key: str, secret: str, symbol: str) -> int:
    """Read Binance's max leverage for the user's exact futures symbol."""
    payload = signed_request(base, api_key, secret, "GET", "/fapi/v1/leverageBracket",
                             {"symbol": symbol})
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(rows, dict):
        rows = [rows]
    row = next((item for item in (rows or []) if str(item.get("symbol") or "") == symbol), None)
    if row is None and rows:
        row = rows[0]
    brackets = (row or {}).get("brackets") or []
    limits = [int(item.get("initialLeverage")) for item in brackets
              if str(item.get("initialLeverage") or "").isdigit()]
    if not limits:
        raise ExecutorError(-1000, f"không đọc được leverage tối đa của {symbol}")
    return max(limits)


def _free_base_qty(base: str, api_key: str, secret: str, flt: dict) -> float:
    """Coins actually free in the spot account.

    The exchange deducts the buy fee straight from the coin (taker ~0.1%) so the coins received
    are always fewer than the filled qty. Selling the theoretical qty gets rejected -2010 "insufficient balance".
    """
    asset = flt.get("base_asset")
    if not asset:
        return 0.0
    acct = signed_request(base, api_key, secret, "GET", "/api/v3/account", {})
    for b in acct.get("balances", []):
        if b.get("asset") == asset:
            return float(b.get("free", 0) or 0)
    return 0.0


# Total required capital per 1 % of adverse price move on Futures: 5 % of notional
# (`required = C × max(1, L × 0.05)`), so at L ≤ 20 `required == C` (e.g. C = 100 @ x20 → 100)
# and at L > 20 `required == notional × 5 %` (e.g. C = 100 @ x30 → 150, effective leverage 20x,
# isolated liquidation ≈ 4.5–4.6 % from entry). Paired with `FUTURES_MAX_SL_DISTANCE_PCT = 0.045`
# (4.5 %): any Futures order whose SL sits > 4.5 % away from Entry is aborted before placement.
#
# This is the ONLY place the ratio lives: every other module (core/analyze_capital,
# trading/protection, the Mini App's preview) derives from this constant, so changing it moves
# the requirement, the "Tổng vốn cần" sum and the margin top-up target together.
FUTURES_BALANCE_RISK_PCT = 0.05
FUTURES_MAX_SL_DISTANCE_PCT = 0.045


def required_balance_usdt(qty_usdt, leverage, market) -> float:
    """Minimum available balance for 1 order — the "Total required capital" formula in the Change popup.

    Futures = C × max(1, L × 5%); Spot = C (no leverage, no liquidation).
    Returns 0 when qty is invalid so the caller can report its own error.
    """
    try:
        amount = float(qty_usdt)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(amount) or amount <= 0:
        return 0.0
    if str(market).lower() != "futures":
        return amount
    lev = max(1, int(leverage or 1))
    return amount * max(1.0, lev * FUTURES_BALANCE_RISK_PCT)


# ─── R3: the wallet demand = requirement + taker fee, rounded UP ─────────────────────────
#
# ``required_balance_usdt`` above sizes the COMMITMENT; it pays for nothing. The money the
# WALLET must hold is that commitment *plus* the taker fee the entry will be charged, and the
# fee comes out of the same balance:
#   * Futures: the fee is deducted from ``availableBalance`` (the same pot that funds margin),
#     so a wallet of exactly ``required`` is rejected with -2019 while the entry fills.
#   * Spot: the fee is deducted from the freed quote, so a wallet of exactly ``required``
#     fails with -2010 "insufficient balance".
# The demand is therefore ``required × (1 + fee_rate)`` rounded UP to the symbol's quote
# quantum, and this is the ONLY place that turns a requirement into a wallet demand: every
# gate (agent enable, config save L1/L2, scan preflight, Mini App card) goes through it.
#
# Order sizing is NOT touched: the buffer never reaches ``place_futures_plan`` /
# ``place_spot_plan`` / ``min_order_usdt``.
DEFAULT_TAKER_FEE_RATE = 0.001   # 0.1 % — Binance's standard taker fee, the fail-safe value
FEE_RATE_TTL_SECONDS = 600       # one read per (market, account) per 10 minutes
DEMAND_QUANTUM_MIN = 1e-8        # no usable filter → round up at the exchange's USDT tick
MAX_USABLE_STEP = 0.01           # a `stepSize` above a cent is a COIN size, not a quote quantum

# (market, base, api_key suffix) → (rate, read_at); an unreadable endpoint caches the fallback
# for the same TTL so a broken read is never hammered once per gate.
_FEE_RATE_CACHE: dict[tuple, tuple[float, float]] = {}
# (SYMBOL, spot) → (quantum, read_at)
_DEMAND_QUANTUM_CACHE: dict[tuple, tuple[float, float]] = {}
_CAPITAL_LOGGED: set[tuple] = set()


def _capital_log_once(key: tuple, message: str) -> None:
    """Print a capital warning exactly once per ``key`` (this process)."""
    if key in _CAPITAL_LOGGED:
        return
    _CAPITAL_LOGGED.add(key)
    _safe_log(message)


def _extract_taker_rate(payload) -> float | None:
    """Taker fee out of every commission payload shape Binance uses.

    Futures ``/fapi/v1/commissionRate`` → ``takerCommissionRate``;
    Spot ``/api/v3/account/commission`` → ``standardCommission.taker``;
    Spot ``/api/v3/account`` → ``commissionRates.taker``. The TAKER rate is the worst case
    (a market entry always fills as a taker), so it is the one that must be funded.
    """
    found: list[float] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for name, value in node.items():
                key = str(name).lower()
                if key in ("takercommissionrate", "taker"):
                    try:
                        found.append(float(value))
                    except (TypeError, ValueError):
                        pass
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    # A rate outside (0, 1 %) is not a taker fee (it is a quantity/percentage field of some
    # other payload shape) — ignore it instead of funding a nonsense buffer.
    usable = [rate for rate in found if math.isfinite(rate) and 0.0 < rate < 0.01]
    return max(usable) if usable else None


def taker_fee_rate(keys, market, symbol: str = "") -> float:
    """The account's TAKER fee rate for ``symbol``, cached 10 min; 0.1 % when unreadable.

    Never fails open: an unreadable endpoint, a missing key or an unexpected payload all
    return ``DEFAULT_TAKER_FEE_RATE`` (and log ``[CAPITAL] fee fallback …`` once), so the
    buffer is always applied — the demand can only be too high, never too low.
    """
    futures = str(market).lower() == "futures"
    base = FUTURES_API_BASE if futures else SPOT_API_BASE
    api_key = str((keys or ("", ""))[0] or "")
    key = (str(market).lower(), base, api_key[-8:])
    now = time.time()
    cached = _FEE_RATE_CACHE.get(key)
    if cached is not None and now - cached[1] < FEE_RATE_TTL_SECONDS:
        return cached[0]

    rate: float | None = None
    secret = str((keys or ("", ""))[1] or "")
    if api_key and secret:
        try:
            if futures:
                payload = signed_request(base, api_key, secret, "GET",
                                         "/fapi/v1/commissionRate",
                                         {"symbol": symbol} if symbol else {})
                rate = _extract_taker_rate(payload)
            else:
                if symbol:
                    # Pair endpoint first: it is the exact symbol's commission.
                    try:
                        pair = signed_request(base, api_key, secret, "GET",
                                              "/api/v3/account/commission",
                                              {"symbol": symbol})
                        rate = _extract_taker_rate(pair)
                    except Exception:  # noqa: BLE001 - older hosts lack the pair endpoint
                        rate = None
                if rate is None:
                    account = signed_request(base, api_key, secret, "GET",
                                             "/api/v3/account", {})
                    rate = _extract_taker_rate(account)
        except Exception as exc:  # noqa: BLE001 - an unreadable fee must not break a gate
            _capital_log_once(
                ("fee_error", key, type(exc).__name__),
                f"[CAPITAL] fee unreadable market={market} symbol={symbol or '-'} "
                f"error={type(exc).__name__}",
            )
            rate = None
    if rate is None:
        rate = DEFAULT_TAKER_FEE_RATE
        _capital_log_once(
            ("fee", key),
            f"[CAPITAL] fee fallback {DEFAULT_TAKER_FEE_RATE:g} "
            f"({(DEFAULT_TAKER_FEE_RATE * 100):g}% taker) market={market} "
            f"symbol={symbol or '-'}: the account's real fee could not be read",
        )
    _FEE_RATE_CACHE[key] = (rate, now)
    return rate


def demand_quantum(symbol: str, market: str) -> float:
    """Quantum the wallet demand is rounded UP to — the symbol's quote step.

    The demand is a USDT figure, so only a ``stepSize`` that is a fraction of one USDT
    (≤ ``MAX_USABLE_STEP``) can act as its quantum; a coarser step describes the COIN size
    and says nothing about the quote. Unreadable filters → ``DEMAND_QUANTUM_MIN`` (1e-8, the
    exchange's smallest USDT unit) plus one ``[CAPITAL] step fallback …`` log line.
    """
    spot = str(market).lower() != "futures"
    base = SPOT_API_BASE if spot else FUTURES_API_BASE
    name = str(symbol or "").upper()
    key = (name, spot)
    now = time.time()
    cached = _DEMAND_QUANTUM_CACHE.get(key)
    if cached is not None and now - cached[1] < FEE_RATE_TTL_SECONDS:
        return cached[0]
    step = 0.0
    if name:
        try:
            flt = _market_filters(base, "", "", name, spot)
            step = float((flt or {}).get("step") or 0)
        except Exception as exc:  # noqa: BLE001 - filters unreadable → keep the fallback
            _capital_log_once(
                ("step_error", key, type(exc).__name__),
                f"[CAPITAL] step unreadable {name} market={'spot' if spot else 'futures'} "
                f"error={type(exc).__name__}",
            )
            step = 0.0
    if math.isfinite(step) and 0.0 < step <= MAX_USABLE_STEP:
        quantum = step
    else:
        quantum = DEMAND_QUANTUM_MIN
        _capital_log_once(
            ("step", key),
            f"[CAPITAL] step fallback {DEMAND_QUANTUM_MIN:g} for {name or '-'} "
            f"market={'spot' if spot else 'futures'}: filters unreadable "
            f"(step={step:g}) — no extra rounding",
        )
    _DEMAND_QUANTUM_CACHE[key] = (quantum, now)
    return quantum


def _ceil_to_quantum(value: float, quantum: float) -> float:
    """Round ``value`` UP to the next multiple of ``quantum`` (float-noise safe)."""
    if quantum <= 0:
        return value
    return round(math.ceil(round(value / quantum, 9)) * quantum, 10)


def required_with_fee(user, market: str, symbol: str, required, keys=None) -> float:
    """Wallet DEMAND for a requirement: ``required × (1 + taker_fee)``, rounded UP (R3).

    ``required`` is the capital requirement of the commitment (``required_balance_usdt`` of
    the part the exchange does not hold yet). The fee buffer is added here and nowhere else,
    so every gate asks the wallet for the same number. ``0`` stays ``0``: a commitment the
    exchange already holds fully must not be charged a fee twice.
    """
    try:
        amount = float(required)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(amount) or amount <= 0:
        return 0.0
    market = str(market or "futures").lower()
    if keys is None and user is not None:
        try:
            from credentials.key_store import get_api_keys  # lazy: no import cycle
            keys = get_api_keys(user)
        except Exception:  # noqa: BLE001 - no key → the fallback rate applies
            keys = None
    rate = taker_fee_rate(keys, market, symbol)
    return _ceil_to_quantum(amount * (1.0 + rate), demand_quantum(symbol, market))


from execution.orders import (add_isolated_position_margin, split_tp_qty, _bump_plan_id, _cancel_entry_soft, _cancel_entry_soft_spot, _set_leverage, place_futures_plan, place_futures_protection, place_futures_single_protection, place_futures_single_sl, emergency_close_futures_quantity, attach_spot_oco, cancel_spot_entry_remainder, cancel_futures_entry_remainder, _find_open_algo_by_client_id, place_spot_plan, place_plan, cancel_pending_plan_orders, _is_bot_coid, cancel_expired_futures_entry_orders, cancel_expired_spot_entry_orders)  # noqa: F401  (re-exported for call sites)

def verify_order_balance(base: str, keys: tuple[str, str], symbol: str, market: str,
                         required_usdt: float, leverage: int | None = None) -> dict:
    """Verify the balance that can fund a new order before submitting it.

    ``required_usdt`` is the configured order amount: quote notional for Spot and
    initial margin for Futures. Both markets use USDT: Spot reads
    ``balances[].free`` and Futures reads ``availableBalance`` (or the USDT
    entry when the endpoint only returns ``assets``).

    Missing/invalid account data is a hard failure: an order must not be sent when
    the bot cannot prove that the user has enough available balance.
    """
    try:
        required = float(required_usdt)
    except (TypeError, ValueError):
        required = 0.0
    if not math.isfinite(required) or required <= 0:
        raise ExecutorError(-2019, f"khối lượng cần kiểm tra không hợp lệ: {required_usdt}")

    api_key, secret = keys
    if market == "spot":
        account = signed_request(base, api_key, secret, "GET", "/api/v3/account", {})
        balances = account.get("balances") if isinstance(account, dict) else None
        row = next((b for b in (balances or [])
                    if str(b.get("asset") or "").upper() == "USDT"), None)
        if row is None:
            raise ExecutorError(-2010, f"không có số dư khả dụng USDT cho lệnh Spot {symbol}")
        available = float(row.get("free") or 0)
        asset_label = "USDT"
    else:
        account = signed_request(base, api_key, secret, "GET", "/fapi/v2/account", {})
        available_raw = account.get("availableBalance") if isinstance(account, dict) else None
        asset_label = "USDT"
        if available_raw is None and isinstance(account, dict):
            # Some Futures responses expose only per-asset balances.
            assets = account.get("assets") or []
            row = next((a for a in assets
                        if str(a.get("asset") or "").upper() == "USDT"), None)
            available_raw = row.get("availableBalance") if row else None
        if available_raw is None:
            raise ExecutorError(-1000, f"không đọc được số dư Futures khả dụng ({asset_label})")
        available = float(available_raw)

    if not math.isfinite(available) or available < required:
        raise ExecutorError(
            -2019,
            f"không đủ số dư khả dụng {asset_label}: cần ít nhất {_fmt(required)}, "
            f"hiện có {_fmt(max(0.0, available))} cho lệnh {market.upper()} {symbol}",
        )
    return {
        "market": market,
        "symbol": symbol,
        "asset": asset_label,
        "required": required,
        "available": available,
        "leverage": max(1, int(leverage or 1)) if market == "futures" else 1,
    }


def spot_fill_fees(order: dict, base_asset: str) -> tuple[float, float, str | None, float]:
    """Compute (executed_qty, fee_qty, fee_asset, sellable_qty) from the spot order response.

    - Fee paid in the BASE asset → deducted straight from the sellable coins.
    - Fee paid in QUOTE (USDT…) or BNB → coins unchanged (only affects the quote balance).
    - Sum commission across EVERY fill (each fill can have a different fee rate).
    - Do NOT use the requested quantity: a MARKET BUY can fill less than requested.

    `sellable_qty` = executedQty - fee_qty_when_fee_is_base. This is the coins this order truly
    produced, safe to attach an OCO to; clamping to the real free balance happens at the attach_spot_oco
    layer because many plans can share one balance (parts locked by other OCOs cannot be sold).
    """
    executed = float(order.get("executedQty") or 0)
    fills = order.get("fills") or []
    fee_qty = 0.0
    fee_asset: str | None = None
    for fill in fills:
        commission = float(fill.get("commission") or 0)
        asset = str(fill.get("commissionAsset") or "").upper()
        if commission > 0 and asset == (base_asset or "").upper():
            fee_qty += commission
            fee_asset = asset
        elif commission > 0 and asset and fee_asset is None:
            # Record the other fee asset for the ledger, but do NOT deduct it from the base qty.
            fee_asset = asset
    sellable = max(0.0, executed - fee_qty)
    return executed, fee_qty, fee_asset, sellable


def _floor_to(value: float, step: float) -> float:
    if step <= 0:
        return value
    return round(math.floor(value / step + 1e-9) * step, 10)


def _ceil_to(value: float, step: float) -> float:
    if step <= 0:
        return value
    return round(math.ceil(value / step - 1e-9) * step, 10)


def _fmt(value: float) -> str:
    s = f"{value:.8f}".rstrip("0").rstrip(".")
    return s or "0"


# ─── Take-profit ratio + fees per coin ─────────────────────────────────────────

DEFAULT_TP1_SHARE = 0.8


# ─── Futures ──────────────────────────────────────────────────────────────────

def _detect_hedge(base: str, api_key: str, secret: str) -> bool:
    resp = signed_request(base, api_key, secret, "GET", "/fapi/v1/positionSide/dual", {})
    return bool(resp.get("dualSidePosition"))


def futures_position_holdings(keys: tuple[str, str]) -> dict[str, dict]:
    """Amount the exchange is CURRENTLY HOLDING + unrealized P/L for each symbol.

    ``{SYMBOL: {"isolated_wallet": float, "unrealized": float,
    "has_position": bool}}`` — ONE signed call, no symbol filter
    (``/fapi/v2/positionRisk``) so a capital check does not pay one request per
    agent.

    ``isolated_wallet`` is the real amount the exchange holds for that symbol:
    entry margin + the reserve that the top-up already pushed into the position.
    ``unrealized`` is ``unRealizedProfit``: a position at a LOSS has
    equity = isolatedWallet + unRealizedProfit (negative), which is LOWER than
    the wallet, so the wallet has to cover MORE of the plan requirement — the
    wallet alone under-counted the lock. Equity must therefore be computed by the
    caller from BOTH fields (never clamped away here: a loss row keeps its
    negative sign).

    A **pending** entry has no position row at all (``has_position`` False and
    zero wallet) → the caller must fall back (``required / 1.6``) instead of
    counting it as free.

    Hedge mode returns two rows per symbol (LONG + SHORT) → both fields are
    summed; ``has_position`` is True when any row carries a non-zero
    ``positionAmt``.
    """
    base, (api_key, secret) = FUTURES_API_BASE, keys
    payload = signed_request(base, api_key, secret, "GET", "/fapi/v2/positionRisk", {})
    positions = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(positions, dict):
        positions = [positions]

    def _num(raw) -> float:
        try:
            value = float(raw or 0)
        except (TypeError, ValueError):
            return 0.0
        return value if math.isfinite(value) else 0.0

    holdings: dict[str, dict] = {}
    for pos in positions or []:
        if not isinstance(pos, dict):
            continue
        symbol = str(pos.get("symbol") or "").upper()
        if not symbol:
            continue
        row = holdings.setdefault(
            symbol, {"isolated_wallet": 0.0, "unrealized": 0.0, "has_position": False})
        row["isolated_wallet"] += max(0.0, _num(pos.get("isolatedWallet")))
        row["unrealized"] += _num(pos.get("unRealizedProfit"))
        if _num(pos.get("positionAmt")) != 0:
            row["has_position"] = True
    return holdings


def futures_isolated_wallets(keys: tuple[str, str]) -> dict[str, dict]:
    """``{SYMBOL: {"isolated_wallet", "unrealized", "has_position"}}``.

    Kept under the historical name because it is the single entry point every
    capital check (and its test doubles) uses; the values now carry BOTH numbers
    from the same ``/fapi/v2/positionRisk`` call so a losing position can be
    valued at isolatedWallet + unRealizedProfit. See
    ``futures_position_holdings`` for the field semantics.
    """
    return futures_position_holdings(keys)


def futures_position_qty(keys: tuple[str, str], symbol: str, direction: str) -> float:
    """Absolute position quantity for the plan's direction (hedge-aware)."""
    base, (api_key, secret) = FUTURES_API_BASE, keys
    hedge = _detect_hedge(base, api_key, secret)
    pos_side = direction if hedge else "BOTH"
    payload = signed_request(base, api_key, secret, "GET", "/fapi/v2/positionRisk",
                             {"symbol": symbol})
    positions = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(positions, dict):
        positions = [positions]
    total = 0.0
    for pos in positions or []:
        if pos.get("symbol") == symbol and str(pos.get("positionSide") or "BOTH") == pos_side:
            total += float(pos.get("positionAmt") or 0)
    return abs(total)


# ─── Spot ────────────────────────────────────────────────────────────────────

def _oco_leg_id(oco: dict, client_order_id: str) -> int | None:
    """Get the orderId of one OCO leg by clientOrderId (exact, not guessed by position)."""
    for order in oco.get("orders") or []:
        if str(order.get("clientOrderId") or "") == client_order_id:
            return order.get("orderId")
    for report in oco.get("orderReports") or []:
        if str(report.get("clientOrderId") or "") == client_order_id:
            return report.get("orderId")
    return None


def _post_oco(base: str, api_key: str, secret: str, symbol: str, *, tp_price: float,
              sl_price: float, tp_coid: str, sl_coid: str, qty_sell: float, flt: dict,
              list_coid: str | None = None) -> dict:
    """Place the OCO via the NEW endpoint POST /api/v3/orderList/oco (since 2024-04-02).

    The old POST /api/v3/order/oco is deprecated; only reused as a fallback on
    HTTP 404/405 (endpoint missing → certainly no duplicate OCO was created).

    `list_coid` (listClientOrderId) also lets you look up the ORDER LIST by client id —
    restart recovery uses it to find an existing OCO without knowing the orderListId.
    """
    qty_text = _fmt(qty_sell)
    tp_text = _fmt(_floor_to(tp_price, flt["tick"]))
    sl_text = _fmt(_floor_to(sl_price, flt["tick"]))
    try:
        params = {
            "symbol": symbol, "side": "SELL", "quantity": qty_text,
            # LIMIT_MAKER for TP (limit price above) + STOP_LOSS for SL (market when triggered).
            "aboveType": "LIMIT_MAKER",
            "abovePrice": tp_text,
            "aboveClientOrderId": tp_coid,
            "belowType": "STOP_LOSS",
            "belowStopPrice": sl_text,
            "belowClientOrderId": sl_coid,
        }
        if list_coid:
            params["listClientOrderId"] = list_coid
        oco = signed_request(base, api_key, secret, "POST", "/api/v3/orderList/oco", params)
    except ExecutorError as oco_exc:
        if oco_exc.code not in (404, 405):
            raise
        _safe_log(
            f"[SPOT_OCO] endpoint mới /api/v3/orderList/oco không tồn tại ({oco_exc.code}) "
            "→ thử endpoint cũ /api/v3/order/oco"
        )
        oco = signed_request(base, api_key, secret, "POST", "/api/v3/order/oco", {
            "symbol": symbol, "side": "SELL", "quantity": qty_text,
            "price": tp_text,
            "stopPrice": sl_text,
            "limitClientOrderId": tp_coid,
            "stopClientOrderId": sl_coid,
        })
    # Keep the key name "oco_list_id" — analyze.py reads this key to write tp_algo_id into the ledger.
    return {
        "oco_list_id": oco.get("orderListId"),
        "list_client_order_id": oco.get("listClientOrderId") or list_coid,
        "tp_leg_order_id": _oco_leg_id(oco, tp_coid),
        "sl_leg_order_id": _oco_leg_id(oco, sl_coid),
    }


def _market_sell(base: str, api_key: str, secret: str, symbol: str, qty: float,
                 coid: str) -> bool:
    """Sell at market immediately; only retry when certain the previous order does not exist."""
    for _ in range(3):
        try:
            signed_request(base, api_key, secret, "POST", "/api/v3/order", {
                "symbol": symbol, "side": "SELL", "type": "MARKET",
                "quantity": _fmt(qty), "newClientOrderId": coid,
            })
            return True
        except ExecutorError as exc:
            try:
                info = signed_request(base, api_key, secret, "GET", "/api/v3/order", {
                    "symbol": symbol, "origClientOrderId": coid,
                })
            except ExecutorError as lookup_exc:
                if lookup_exc.code in (-2011, 404):
                    info = None
                else:
                    time.sleep(1)
                    continue
            except Exception:
                time.sleep(1)
                continue
            if info:
                status = str(info.get("status") or "").upper()
                if status in {"FILLED", "PARTIALLY_FILLED"} or float(info.get("executedQty") or 0) > 0:
                    return True
                if status in {"NEW", "PENDING_NEW"}:
                    return False  # still open; do not send another MARKET SELL
            if exc.code not in (-1000, -1001, -1006, -1007, 408, 429, 500, 502, 503, 504):
                return False
        except Exception:
            pass
        time.sleep(1)
    return False


def _ensure_oco_room(base: str, api_key: str, secret: str, symbol: str, flt: dict,
                     need: int, keep_plan_id: str | None = None) -> list[dict]:
    """Free an OCO slot when about to exceed the symbol's MAX_NUM_ORDER_LISTS.

    Spot caps the number of concurrent OCO lists per symbol (MAX_NUM_ORDER_LISTS). A plan with tp2 needs
    2 OCOs. When full, instead of letting the new order get rejected by the exchange, the bot
    cancels its own OLDEST OCO (identified via listClientOrderId) to make room.

    Only cancel bot-created OCOs — user-placed OCOs on the GUI are never touched.
    Returns the list of cancelled OCOs (so the log shows the action).
    """
    limit = flt.get("max_order_lists")
    if not limit:
        return []  # no published limit → cannot safely infer, skip
    try:
        open_lists = signed_request(base, api_key, secret, "GET", "/api/v3/openOrderList",
                                    {"symbol": symbol})
    except Exception as exc:
        _safe_log(f"[SPOT_OCO_ROOM] khong doc duoc openOrderList {symbol}: {exc}")
        return []
    if not isinstance(open_lists, list):
        return []

    # Only consider the bot's own OCOs: listClientOrderId generated by `next_session_plan_id`.
    ours = [o for o in open_lists
            if _is_bot_oco(o.get("listClientOrderId"), keep_plan_id)]
    others = len(open_lists) - len(ours)
    if len(ours) + others + need <= limit:
        return []  # room still available

    # Never cancel an ARMED OCO (`listOrderStatus == "EXECUTING"`): it is protecting the
    # real position; cancelling leaves coins naked. Only clean up OCOs that are done/expired (`ALL_DONE`,
    # `REJECT`, missing status) — those no longer protect anything.
    def _is_armed(oco: dict) -> bool:
        return str(oco.get("listOrderStatus") or "").upper() == "EXECUTING"

    dead = [o for o in ours if not _is_armed(o)]
    live = [o for o in ours if _is_armed(o)]

    # Need to free slots: sort finished OCOs by time, OLDEST first.
    def _age(o: dict) -> float:
        for k in ("transactionTime", "workingTime", "transactTime"):
            raw = o.get(k)
            if raw:
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    pass
        # No timestamp → treat as OLDEST (cancel first), but log it clearly.
        return 0.0

    dead.sort(key=_age)
    to_free = (len(ours) + others + need) - limit
    canceled: list[dict] = []
    for oco in dead[:max(0, to_free)]:
        list_id = oco.get("orderListId")
        coid = oco.get("listClientOrderId")
        if not list_id and not coid:
            continue
        try:
            spot_cancel_oco(base, api_key, secret, symbol, order_list_id=list_id,
                            list_client_order_id=coid)
            canceled.append({"kind": "evicted_oco", "symbol": symbol,
                             "list_id": list_id, "list_client_order_id": coid,
                             "age_ms": _age(oco)})
            _safe_log(f"[SPOT_OCO_ROOM] het cho OCO tren {symbol} (trần {limit}) → "
                      f"huy OCO cu {coid} de nhuong cho moi")
        except Exception as exc:
            _safe_log(f"[SPOT_OCO_ROOM] khong huy duoc OCO cu {coid}: {exc}")

    # Still short of slots with only ARMED OCOs left → do NOT cancel (would leave coins naked).
    # Raise a clear error so the user can clean up in the Mini App/GUI — much safer.
    remaining = (len(ours) + others + need) - len(canceled)
    if remaining > limit and live:
        base_asset = (symbol[:-4] if symbol.endswith("USDT") else symbol).upper()
        raise ExecutorError(
            -2010,
            f"symbol {symbol} đã đạt trần {limit} OCO đồng thời "
            f"(hiện có {len(live)} OCO đang bảo vệ vị thế thật) và không có OCO nào đã xong "
            f"để thu dọn. Bỏ tick agent {base_asset} trong Mini App (hoặc hủy OCO cũ trên GUI) "
            "trước khi bật plan mới."
        )
    return canceled


def _is_bot_oco(list_client_order_id, keep_plan_id: str | None) -> bool:
    """Whether the OCO was created by the bot (not a user-placed OCO on the GUI)."""
    if not list_client_order_id:
        return False
    coid = str(list_client_order_id)
    # Never cancel any OCO of the plan currently being attached.
    if keep_plan_id and coid in {f"{keep_plan_id}-list", f"{keep_plan_id}-list2"}:
        return False
    # Every bot OCO ends with "-list" or "-list2".
    return coid.endswith("-list") or coid.endswith("-list2")


def spot_pending_state(base: str, api_key: str, secret: str, symbol: str, plan_id: str) -> dict:
    """Pending TP/SL status (of OCO/OTOCO) on the exchange: {"alive", "list_id"}.

    Do not trust the tp_algo_id column in the DB: an OTOCO can be dropped by the exchange when
    filling (due to fees), or the watcher can die on restart → DB says "protected" while nothing
    is on the exchange. This question answers the truth on the exchange.
    """
    unknown = False
    completed = False
    filled_leg = None
    filled_order_id = None
    filled_price = None
    for leg, client_id in (("tp1", f"{plan_id}-tp"), ("tp2", f"{plan_id}-tp2")):
        try:
            info = signed_request(base, api_key, secret, "GET", "/api/v3/order",
                                  {"symbol": symbol, "origClientOrderId": client_id})
        except ExecutorError as exc:
            if exc.code == -2011:
                continue
            # Other errors (network...) → cannot conclude; report as still open so no duplicate OCO is attached.
            unknown = True
            continue
        except Exception:
            unknown = True
            continue

        status = str(info.get("status") or "").upper()
        if status in {"NEW", "PARTIALLY_FILLED", "PENDING_NEW"}:
            return {"alive": True, "list_id": info.get("orderListId"), "leg": leg,
                    "completed": completed}
        if status == "FILLED":
            completed = True
            filled_leg = leg
            filled_order_id = info.get("orderId")
            try:
                filled_qty = float(info.get("executedQty") or 0)
                filled_quote = float(info.get("cummulativeQuoteQty") or 0)
            except (TypeError, ValueError):
                filled_qty = filled_quote = 0.0
            if filled_qty > 0 and filled_quote > 0:
                filled_price = filled_quote / filled_qty
            else:
                try:
                    filled_price = float(info.get("price") or 0) or None
                except (TypeError, ValueError):
                    filled_price = None
        elif status in {"CANCELED", "EXPIRED", "REJECTED"}:
            completed = True

    if unknown:
        return {"alive": True, "list_id": None, "leg": None, "completed": completed}
    return {"alive": False, "list_id": None, "leg": None, "completed": completed,
            "filled_leg": filled_leg, "filled_order_id": filled_order_id,
            "filled_price": filled_price}


def spot_find_oco(base: str, api_key: str, secret: str, symbol: str,
                  list_client_order_id: str) -> dict | None:
    """Find an OCO by listClientOrderId (GET /api/v3/orderList + origClientOrderId).

    Used by restart recovery: DB has listClientOrderId but no orderListId (the process died
    right after the OCO was created but before it was written) → look up the orderListId again, do NOT create a duplicate OCO.
    Returns the OCO dict or None if it does not exist.
    """
    try:
        info = signed_request(base, api_key, secret, "GET", "/api/v3/orderList",
                              {"symbol": symbol, "origClientOrderId": list_client_order_id})
    except ExecutorError as exc:
        if exc.code in (-2011, 404):  # does not exist
            return None
        # A network/timeout error is NOT proof that the OCO is absent; returning
        # None here lets recovery create a duplicate protection order.
        raise
    return info if isinstance(info, dict) and info.get("orderListId") else None


def spot_cancel_oco(base: str, api_key: str, secret: str, symbol: str,
                    order_list_id=None, list_client_order_id: str | None = None) -> dict:
    """Cancel exactly 1 OCO by orderListId PREFERRED, listClientOrderId as fallback.

    Do NOT cancel by overall symbol — that would also wipe other plans' OCOs on the same symbol
    that are protecting the user's real position.
    """
    params = {"symbol": symbol}
    if order_list_id:
        params["orderListId"] = order_list_id
    elif list_client_order_id:
        params["listClientOrderId"] = list_client_order_id
    else:
        raise ExecutorError(-1100, "spot_cancel_oco cần orderListId hoặc listClientOrderId")
    try:
        return signed_request(base, api_key, secret, "DELETE", "/api/v3/orderList", params)
    except ExecutorError as exc:
        if exc.code in (-2011, 404):
            return {"status": "GONE"}
        raise


def spot_order_state_by_id(base: str, keys: tuple[str, str], symbol: str,
                           order_id) -> dict:
    """Spot status by orderId — fallback for old ledgers missing clientOrderId."""
    api_key, secret = keys
    info = signed_request(base, api_key, secret, "GET", "/api/v3/order",
                          {"symbol": symbol, "orderId": order_id})
    executed, fee_qty, fee_asset, sellable = spot_fill_fees(
        info, _market_filters(base, api_key, secret, symbol, spot=True).get("base_asset") or "")
    return {"status": info.get("status") or "UNKNOWN", "executed": executed,
            "fee_qty": fee_qty, "fee_asset": fee_asset, "sellable_qty": sellable,
            "order_id": info.get("orderId"), "fills": info.get("fills"),
            "client_order_id": info.get("clientOrderId")}


def open_spot_oco_lists(keys: tuple[str, str], symbol: str) -> list[dict] | None:
    """Open Spot OCO lists for one symbol; ``None`` when the exchange could not be read."""
    api_key, secret = keys
    try:
        data = signed_request(SPOT_API_BASE, api_key, secret, "GET",
                              "/api/v3/openOrderList", {"symbol": symbol})
    except Exception as exc:
        _safe_log(f"[SPOT_OCO_LIST] khong doc duoc openOrderList {symbol}: {exc}")
        return None
    if not isinstance(data, list):
        return None
    return [item for item in data if isinstance(item, dict)]


def spot_base_availability(keys: tuple[str, str], symbol: str) -> dict | None:
    """Free base-asset balance vs. the symbol's minimum sellable quantity.

    Used to tell "protection was canceled but the coins are still held" (rebuild)
    apart from "the coins are gone" (the plan was sold outside the bot).
    """
    api_key, secret = keys
    base = SPOT_API_BASE
    try:
        flt = _market_filters(base, api_key, secret, symbol, spot=True)
        free = float(_free_base_qty(base, api_key, secret, flt))
        min_qty = max(float(flt.get("min_qty") or 0), float(flt.get("step") or 0))
    except Exception as exc:
        _safe_log(f"[SPOT_BALANCE] khong doc duoc so du {symbol}: {exc}")
        return None
    return {"free": free, "min_qty": min_qty,
            "base_asset": flt.get("base_asset") or ""}


def cancel_futures_algo_orders(keys: tuple[str, str], symbol: str, algo_ids) -> list[dict]:
    """Cancel the futures algo (TP/SL) orders still pending.

    Binance does NOT auto-cancel TP/SL when a position closes (an exchange-side limitation —
    many threads have confirmed). If left alone, a hanging SL will close any NEW position the user
    later opens on the same symbol, right at the old order's SL level.
    """
    base, (api_key, secret) = FUTURES_API_BASE, keys
    cancelled: list[dict] = []
    for algo_id in algo_ids:
        if not algo_id:
            continue
        try:
            signed_request(base, api_key, secret, "DELETE", "/fapi/v1/algoOrder",
                           {"symbol": symbol, "algoId": algo_id})
            cancelled.append({"kind": "algo", "symbol": symbol, "algo_id": algo_id})
        except ExecutorError as exc:
            if exc.code not in (-2011, 404):  # -2011 = already gone → not an error
                _safe_log(f"[CANCEL_ALGO] khong huy duoc {algo_id} cua {symbol}: {exc}")
            else:
                # DELETE is idempotent for cleanup purposes: an order that triggered/cancelled
                # between the read and the DELETE also counts as cleaned up.
                cancelled.append({"kind": "algo", "symbol": symbol,
                                  "algo_id": algo_id, "already_gone": True})
        except Exception as exc:
            _safe_log(f"[CANCEL_ALGO] khong huy duoc {algo_id} cua {symbol}: {exc}")
    return cancelled
