"""Market-data / exchange-symbol helpers extracted from analyze.py (move-only refactor).

Bodies are copied verbatim from analyze.py; the only additions are the lazy
``from analyze import ...`` lines inside the functions that still read module-level
constants/helpers that stayed behind (analyze.py itself imports this module, so a
top-level import back into analyze would be circular).
"""

import asyncio
import math
import re
import time
from datetime import datetime, timedelta

import pandas as pd
import requests

from trading.engine_indicators import add_indicators_futures


def resolve_binance_symbol(raw: str, market: str = "futures") -> str:
    """Normalize a symbol for the selected Binance market (futures or spot)."""
    from core.analyze import BINANCE_FUTURES_SYMBOL_ALIASES, BINANCE_QUOTE_ASSET
    s = (raw or "").strip().lstrip("/").upper()
    if not s:
        return ""
    for quote in ("USDT", "USDC"):
        if s.endswith(quote):
            s = s[:-len(quote)]
            break
    if market == "spot":
        reverse_aliases = {value: key for key, value in BINANCE_FUTURES_SYMBOL_ALIASES.items()}
        s = reverse_aliases.get(s, s)
    else:
        s = BINANCE_FUTURES_SYMBOL_ALIASES.get(s, s)
    return f"{s}{BINANCE_QUOTE_ASSET}"


# ─── Symbol list fetched DIRECTLY from Binance ──────────────────────────────
# The bot used to keep its own whitelist table (allowed_symbols) and the admin had to /addsymbol each
# coin. That had 2 drawbacks: (1) when a coin newly listed on Binance the bot did not know it until the admin
# added it by hand; (2) adding/removing was an admin right, so it stayed manual. Now we fetch the exact exchangeInfo of
# each market — 1 list for Spot, 1 for Futures — so it always stays in sync with the exchange.
_BINANCE_SYMBOLS_CACHE: dict[str, tuple[float, frozenset[str]]] = {}
_BINANCE_SYMBOLS_TTL_SECONDS = 300  # 5 minutes: short enough that a newly listed coin is usable early,
# long enough not to call exchangeInfo every time a user types 1 coin.


def get_binance_symbols(market: str, refresh: bool = False) -> frozenset[str] | None:
    """Symbol list of the market (futures/spot) that is currently TRADING, None on network error."""
    from core.analyze import BINANCE_FUTURES_API_BASE, BINANCE_QUOTE_ASSET, BINANCE_SPOT_API_BASE, _safe_log
    market = "spot" if str(market).lower() == "spot" else "futures"
    now = time.time()
    cached = _BINANCE_SYMBOLS_CACHE.get(market)
    if cached and not refresh and (now - cached[0]) < _BINANCE_SYMBOLS_TTL_SECONDS:
        return cached[1]

    try:
        from execution import executor as _exec

        base = _exec.SPOT_API_BASE if market == "spot" else _exec.FUTURES_API_BASE
    except Exception:
        base = BINANCE_SPOT_API_BASE if market == "spot" else BINANCE_FUTURES_API_BASE
    path = "/api/v3/exchangeInfo" if market == "spot" else "/fapi/v1/exchangeInfo"

    try:
        resp = requests.get(base + path, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        _safe_log(f"[BINANCE_SYMBOLS] khong doc duoc {market} exchangeInfo: "
                  f"{type(exc).__name__}: {str(exc)[:150]}")
        return cached[1] if cached else None

    symbols = set()
    for item in (payload or {}).get("symbols") or []:
        status = str(item.get("status") or "").upper()
        quote_asset = str(item.get("quoteAsset") or "").upper()
        # Binance exchangeInfo contains USDC, FDUSD and other quote markets too.
        # Auto Scan must never accept those when resolving a bare coin to USDT.
        if status == "TRADING" and quote_asset == BINANCE_QUOTE_ASSET:
            name = str(item.get("symbol") or "").upper()
            if name:
                symbols.add(name)
    if not symbols:
        _safe_log(f"[BINANCE_SYMBOLS] {market} exchangeInfo khong co symbol nao")
        return cached[1] if cached else None

    result = frozenset(symbols)
    _BINANCE_SYMBOLS_CACHE[market] = (now, result)
    return result


def check_binance_symbol(raw: str, market: str) -> tuple[bool, str]:
    """Kiem tra 1 co co thuc su liet ky tren market khong.

    Tra ve (ok, symbol_da_chuan_hoa). ok=True -> symbol dang TRADING tren market do.
    Loi mang duy tri cache cu; khong co cache thi tra ve chuoi rong de caller bao
    "khong kiem tra duoc" thay vi bao sai "coin khong ton tai".
    """
    from core.analyze import get_binance_symbols
    symbol = resolve_binance_symbol(raw, market)
    if not symbol:
        return False, ""
    known = get_binance_symbols(market)
    if not known:
        return False, symbol  # unknown -> let the caller handle it as a temporary error
    return symbol in known, symbol


def _binance_get_with_retry(
    url: str, params: dict, max_retries: int = 2, timeout: int = 15
) -> "requests.Response | None":
    """GET with retry+backoff; a transient network blip must not silently drop a timeframe.

    429/418 (rate limit / IP ban) get a longer backoff since Binance explicitly asks callers to
    slow down; other errors (timeout, DNS, 5xx) get a shorter linear backoff. 4xx other than
    429/418 (e.g. 400 invalid symbol) is a permanent client error, not transient — retrying just
    wastes time and requests, so it fails fast instead.
    """
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            r = requests.get(url, params=params, timeout=timeout)
            r.raise_for_status()
            return r
        except requests.exceptions.HTTPError as exc:
            last_exc = exc
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and 400 <= status < 500 and status not in (429, 418):
                break
            if attempt < max_retries:
                time.sleep((3.0 if status in (429, 418) else 1.5) * (attempt + 1))
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
    # Only print key/URL, do NOT print the params values — in case someone later calls a signed endpoint through here
    # (every parameter is public today, but printing the whole dict is a loaded gun).
    safe_params = {k: ("<truncated>" if str(k).lower() in {"apikey", "api_key", "signature",
                                                           "secret", "token"} else v)
                   for k, v in (params or {}).items()}
    print(f"Binance API lỗi: {url} params={safe_params} error={last_exc}", flush=True)
    return None


def get_current_price_raw(symbol: str, market: str = "futures") -> float | None:
    from core.analyze import BINANCE_FUTURES_API_BASE, BINANCE_SPOT_API_BASE
    base = BINANCE_SPOT_API_BASE if market == "spot" else BINANCE_FUTURES_API_BASE
    path = "/api/v3/ticker/price" if market == "spot" else "/fapi/v1/ticker/price"
    r = _binance_get_with_retry(
        f"{base}{path}", {"symbol": symbol}, max_retries=1, timeout=10
    )
    if r is None:
        return None
    try:
        return float(r.json()["price"])
    except Exception:
        return None


def fetch_orderbook_snapshot(symbol: str, market: str = "futures") -> dict | None:
    """Fetch the public visible order book from the same market used by this analysis."""
    from core.analyze import BINANCE_FUTURES_DEPTH_URL, BINANCE_SPOT_DEPTH_URL, ORDERBOOK_DEPTH_LIMIT, utc_now
    is_spot = market == "spot"
    url = BINANCE_SPOT_DEPTH_URL if is_spot else BINANCE_FUTURES_DEPTH_URL
    response = _binance_get_with_retry(
        url, {"symbol": symbol, "limit": ORDERBOOK_DEPTH_LIMIT}, max_retries=1, timeout=10
    )
    if response is None:
        return None
    try:
        payload = response.json()
        bids = [(float(level[0]), float(level[1])) for level in payload.get("bids", [])]
        asks = [(float(level[0]), float(level[1])) for level in payload.get("asks", [])]
        bids = [(price, qty) for price, qty in bids if price > 0 and qty > 0]
        asks = [(price, qty) for price, qty in asks if price > 0 and qty > 0]
        if not bids or not asks:
            return None
        return {
            "market": "SPOT" if is_spot else "FUTURES",
            "sampled_at": utc_now(),
            "bids": bids,
            "asks": asks,
            "requested_levels": ORDERBOOK_DEPTH_LIMIT,
        }
    except Exception as exc:
        print(f"Binance order book parse error {symbol} market={market}: {exc}", flush=True)
        return None


def summarize_orderbook(snapshot: dict | None, ticker_price: float | None = None) -> str | None:
    """Compress a book snapshot into quote-notional depth bands; this is not a stop map."""
    from core.analyze import BINANCE_QUOTE_ASSET, ORDERBOOK_BANDS_PCT, ORDERBOOK_ZONE_BIN_PCT, fmt, format_vn_datetime
    if not snapshot:
        return None
    bids, asks = snapshot.get("bids") or [], snapshot.get("asks") or []
    if not bids or not asks:
        return None
    best_bid = max(price for price, _ in bids)
    best_ask = min(price for price, _ in asks)
    midpoint = (best_bid + best_ask) / 2.0
    if midpoint <= 0:
        return None
    spread_pct = (best_ask - best_bid) / midpoint * 100.0
    lines = [
        f"== SỔ LỆNH CÔNG KHAI {snapshot.get('market', '')} (snapshot) ==",
        f"sampled_at_vn={format_vn_datetime(snapshot.get('sampled_at'))} | levels_per_side≤{snapshot.get('requested_levels')} | mid={fmt(midpoint)} {BINANCE_QUOTE_ASSET} | spread={spread_pct:.4f}%",
    ]
    if ticker_price and ticker_price > 0:
        lines.append(f"ticker_vs_mid={(ticker_price - midpoint) / midpoint * 100:+.4f}%")

    def top_visible_zones(levels: list[tuple[float, float]], side: str) -> list[tuple[float, float, float, float, float]]:
        buckets: dict[int, dict] = {}
        for price, qty in levels:
            distance_pct = ((midpoint - price) if side == "bid" else (price - midpoint)) / midpoint * 100.0
            if distance_pct < 0 or distance_pct > ORDERBOOK_BANDS_PCT[-1]:
                continue
            bucket_id = int(math.floor((distance_pct + 1e-12) / ORDERBOOK_ZONE_BIN_PCT))
            bucket = buckets.setdefault(bucket_id, {"notional": 0.0, "prices": []})
            bucket["notional"] += price * qty
            bucket["prices"].append(price)
        result = []
        for bucket_id, bucket in buckets.items():
            result.append((
                bucket["notional"], bucket_id * ORDERBOOK_ZONE_BIN_PCT,
                (bucket_id + 1) * ORDERBOOK_ZONE_BIN_PCT,
                min(bucket["prices"]), max(bucket["prices"]),
            ))
        return sorted(result, reverse=True)[:3]

    for side, levels in (("bid", bids), ("ask", asks)):
        zones = top_visible_zones(levels, side)
        if zones:
            parts = [
                f"dist={lo:.2f}–{hi:.2f}% price={pmin:g}–{pmax:g} notional={notional:.0f} {BINANCE_QUOTE_ASSET}"
                for notional, lo, hi, pmin, pmax in zones
            ]
            lines.append(f"top_visible_{side}_bands (0–{ORDERBOOK_BANDS_PCT[-1]:.2f}%, bin {ORDERBOOK_ZONE_BIN_PCT:.2f}%): " + " | ".join(parts))
    for band_pct in ORDERBOOK_BANDS_PCT:
        band = band_pct / 100.0
        bid_levels = [(price, qty) for price, qty in bids if midpoint * (1.0 - band) <= price <= midpoint]
        ask_levels = [(price, qty) for price, qty in asks if midpoint <= price <= midpoint * (1.0 + band)]
        bid_notional = sum(price * qty for price, qty in bid_levels)
        ask_notional = sum(price * qty for price, qty in ask_levels)
        total = bid_notional + ask_notional
        imbalance_pct = ((bid_notional - ask_notional) / total * 100.0) if total > 0 else None
        imbalance_text = f"{imbalance_pct:+.1f}%" if imbalance_pct is not None else "N/A"
        lines.append(
            f"depth_±{band_pct:.2f}%_{BINANCE_QUOTE_ASSET}: bid={bid_notional:.0f} ({len(bid_levels)} levels) "
            f"ask={ask_notional:.0f} ({len(ask_levels)} levels) bid_imbalance={imbalance_text}"
        )
    lines.append(
        "Top bands là nơi tập trung notional lệnh giới hạn hiển thị trong từng dải giá; các lệnh có thể bị sửa/hủy. "
        "Đây không phải vị thế, stop-loss hay bản đồ thanh lý. Độ sâu chỉ bao gồm các mức trong snapshot được trả về."
    )
    return "\n".join(lines)


def get_binance_klines_since(
    symbol: str,
    interval: str,
    start: datetime,
    limit: int = 1000,
    market: str = "futures",
) -> pd.DataFrame | None:
    from core.analyze import BINANCE_FUTURES_KLINES_URL, BINANCE_SPOT_KLINES_URL
    r = _binance_get_with_retry(
        BINANCE_SPOT_KLINES_URL if market == "spot" else BINANCE_FUTURES_KLINES_URL,
        {
            "symbol": symbol,
            "interval": interval,
            "startTime": int(start.timestamp() * 1000),
            "limit": limit,
        },
        timeout=20,
    )
    if r is None:
        return None
    try:
        data = r.json()
        if not data:
            return None
        df = pd.DataFrame(data, columns=[
            "timestamp", "open", "high", "low", "close", "volume",
            "close_time", "quote_volume", "count",
            "taker_buy_volume", "taker_buy_quote_volume", "ignore",
        ])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = df[col].astype(float)
        return df
    except Exception as exc:
        print(f"Historical Binance error {symbol} {interval}: {exc}", flush=True)
        return None


def get_long_short_ratio_context(symbol: str) -> dict | None:
    """Fetch top-trader position ratio vs global account long/short ratio as optional market context.

    Uses `topLongShortPositionRatio` (actual position notional share of top traders rather than raw
    account headcount) alongside `globalLongShortAccountRatio`. Returns None if unavailable.
    """
    from core.analyze import BINANCE_FUTURES_API_BASE
    top = _binance_get_with_retry(
        f"{BINANCE_FUTURES_API_BASE}/futures/data/topLongShortPositionRatio",
        {"symbol": symbol, "period": "1h", "limit": 1}, max_retries=1, timeout=10,
    )
    glob = _binance_get_with_retry(
        f"{BINANCE_FUTURES_API_BASE}/futures/data/globalLongShortAccountRatio",
        {"symbol": symbol, "period": "1h", "limit": 1}, max_retries=1, timeout=10,
    )
    if top is None or glob is None:
        return None
    try:
        top_data = top.json()
        glob_data = glob.json()
        if not top_data or not glob_data:
            return None
        top_ratio = float(top_data[-1]["longShortRatio"])
        global_ratio = float(glob_data[-1]["longShortRatio"])
        return {"top_ratio": top_ratio, "global_ratio": global_ratio}
    except Exception:
        return None


def _interval_to_timedelta(interval: str) -> timedelta:
    """Duration of a Binance candle, used to fetch one extra candle back so overlapping candles aren't missed when creating a signal."""
    m = re.fullmatch(r"(\d+)([mhdw])", interval.strip().lower())
    if not m:
        return timedelta(minutes=15)
    n = int(m.group(1))
    unit = m.group(2)
    if unit == "m":
        return timedelta(minutes=n)
    if unit == "h":
        return timedelta(hours=n)
    if unit == "d":
        return timedelta(days=n)
    if unit == "w":
        return timedelta(weeks=n)
    return timedelta(minutes=15)


def get_binance_klines(symbol: str, interval: str, limit: int, market: str = "futures") -> pd.DataFrame | None:
    from core.analyze import BINANCE_FUTURES_KLINES_URL, BINANCE_SPOT_KLINES_URL
    r = _binance_get_with_retry(
        BINANCE_SPOT_KLINES_URL if market == "spot" else BINANCE_FUTURES_KLINES_URL,
        {"symbol": symbol, "interval": interval, "limit": limit}, timeout=20
    )
    if r is None:
        return None
    try:
        data = r.json()
        if not data:
            return None
        df = pd.DataFrame(data, columns=[
            "timestamp", "open", "high", "low", "close", "volume",
            "close_time", "quote_volume", "count",
            "taker_buy_volume", "taker_buy_quote_volume", "ignore",
        ])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
        for col in ["open", "high", "low", "close", "volume",
                    "quote_volume", "taker_buy_volume", "taker_buy_quote_volume"]:
            df[col] = df[col].astype(float)
        return df
    except Exception as exc:
        print(f"Lỗi Binance {symbol} {interval}: {exc}")
        return None


def get_current_price_str(symbol: str, market: str = "futures") -> tuple[str, float | None]:
    from core.analyze import BINANCE_QUOTE_ASSET, fmt, get_current_price_raw
    price = get_current_price_raw(symbol, market=market)
    if price is None:
        return "Giá hiện tại: không có dữ liệu", None
    return f"Giá hiện tại: {fmt(price)} {BINANCE_QUOTE_ASSET}", price


def load_timeframe_data_futures(
    binance_symbol: str, interval: str, limit: int, market: str = "futures"
) -> pd.DataFrame | None:
    return add_indicators_futures(get_binance_klines(binance_symbol, interval, limit, market=market))


async def collect_timeframe_data(
    binance_symbol: str, mode: str, roles: tuple[str, str, str] | None = None,
    frames: dict | None = None,
) -> dict[str, pd.DataFrame | None]:
    """
    Fetch multiple timeframes in parallel worker threads.

    Goal: keep requests.get() from blocking the Telegram bot's event loop and
    reduce wait time — FUTURES (4H/1H/15m) or SPOT (1D/4H/1H, or the long-term set
    1D/1W/1M when roles are passed) load in parallel.

    ``frames`` pins an explicit frame set (label → (interval, limit)): the Spot "Chế độ"
    ``short`` mode passes ``FUTURES_TIMEFRAMES`` so a Spot scan analyses exactly the frames
    Futures scans. Spot candles/prices are still read from the Spot API.

    Spot shares the indicator loader with Futures (EMA20/50/200, RSI14, ADX, ATR,
    vol_ratio, rng, cl%, vwap) — the same indicator set for both markets.
    """
    from core.analyze import FUTURES_TIMEFRAMES, PREDICT_LONG_TIMEFRAMES, SPOT_LONG_ROLES, SPOT_TIMEFRAMES
    if frames is not None:
        configs = frames
    elif roles == SPOT_LONG_ROLES:
        configs = PREDICT_LONG_TIMEFRAMES
    elif mode == "futures":
        configs = FUTURES_TIMEFRAMES
    else:
        configs = SPOT_TIMEFRAMES
    loader = load_timeframe_data_futures
    tasks = {
        label: asyncio.to_thread(loader, binance_symbol, interval, limit, "futures" if mode == "futures" else "spot")
        for label, (interval, limit) in configs.items()
    }
    results = await asyncio.gather(*tasks.values())
    return dict(zip(tasks.keys(), results))
