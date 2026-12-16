"""Environment parsing helpers and every module-level constant for core.analyze.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import os
from datetime import (
    timedelta,
    timezone,
)
from dotenv import load_dotenv
from trading.market_data import resolve_binance_symbol



load_dotenv()



# Futures mode uses Binance USDⓈ-M endpoints; Spot mode uses Binance Spot endpoints.
BINANCE_FUTURES_API_BASE = "https://fapi.binance.com"


BINANCE_FUTURES_KLINES_URL = f"{BINANCE_FUTURES_API_BASE}/fapi/v1/klines"


BINANCE_FUTURES_DEPTH_URL = f"{BINANCE_FUTURES_API_BASE}/fapi/v1/depth"


BINANCE_SPOT_API_BASE = "https://api.binance.com"


BINANCE_SPOT_KLINES_URL = f"{BINANCE_SPOT_API_BASE}/api/v3/klines"


BINANCE_SPOT_DEPTH_URL = f"{BINANCE_SPOT_API_BASE}/api/v3/depth"



# Auto Scan and order execution are explicitly USDT-based. Do not let an env typo
# silently resolve ETH to a different collateral market while the Mini App panel
# says Futures/Spot. Both symbol normalization and exchangeInfo filtering use USDT.
BINANCE_QUOTE_ASSET = "USDT"



# Some tokens were rebased 1000x when Binance listed their perpetual futures contract — the Futures
# symbol differs from the Spot/common name (e.g. spot SHIBUSDT vs futures 1000SHIBUSDT). Verified live
# against /fapi/v1/ticker/price: the bare name returns HTTP 400 "Invalid symbol" on futures, only the
# 1000x-prefixed name resolves. Without this map, admins typing the common name could never analyze
# these coins even though they're genuinely listed.
BINANCE_FUTURES_SYMBOL_ALIASES = {
    "SHIB": "1000SHIB", "PEPE": "1000PEPE", "BONK": "1000BONK", "FLOKI": "1000FLOKI",
    "LUNC": "1000LUNC", "RATS": "1000RATS", "XEC": "1000XEC", "SATS": "1000SATS",
}




# Reasoning effort for the Planner call (now routed through OpenRouter; see PLANNER_MODEL).
# Default "high": reasoning tokens share the PLANNER_MAX_OUTPUT_TOKENS budget with the answer.
PLANNER_REASONING_EFFORT = os.getenv("PLANNER_REASONING_EFFORT", "high").strip()


PLANNER_RETRY_REASONING_EFFORT = os.getenv(
    "PLANNER_RETRY_REASONING_EFFORT", PLANNER_REASONING_EFFORT or "max"
).strip()



def _safe_log(msg: str) -> None:
    """Safe logging for the Windows console (cp1252) — accented Vietnamese would raise UnicodeEncodeError.

    Used for log messages emitted at import time: unwrapped, the bot would crash during startup.
    """
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def _env_int(name: str, default: int, lo: int | None = None,
             hi: int | None = None) -> int:
    """Read an int env variable so a config mistake cannot KILL the bot.

    A bare `int(os.getenv(...))` throws ValueError at import → every Polling and
    Routing handler dies with no log explaining why. Now we log clearly, then use the default.
    """
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        _safe_log(f"[CONFIG] {name}={raw!r} khong phai so nguyen — dung mac dinh {default}")
        return default
    if lo is not None and value < lo:
        _safe_log(f"[CONFIG] {name}={value} nho hon toi thieu {lo} — dung {lo}")
        return lo
    if hi is not None and value > hi:
        _safe_log(f"[CONFIG] {name}={value} lon hon toi da {hi} — dung {hi}")
        return hi
    return value


# Max reasoning shares the same completion token budget as the final answer.
# The cap must be large enough that after reasoning, the model still has room to output a parseable format.
PLANNER_MAX_OUTPUT_TOKENS = _env_int("PLANNER_MAX_OUTPUT_TOKENS", 12000, lo=800)


PLANNER_OUTPUT_TOKEN_CAP = _env_int("PLANNER_OUTPUT_TOKEN_CAP", 12000, lo=800)


# Main analysis has no continuation: output is short, and continuation would just turn one request into multiple rounds that can hang.
PLANNER_MAX_CONTINUATIONS = _env_int("PLANNER_MAX_CONTINUATIONS", 0, lo=0)




def _env_float(name: str, default: float, lo: float | None = None,
               hi: float | None = None) -> float:
    """Like _env_int but for float (hours, seconds, ratios...)."""
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        _safe_log(f"[CONFIG] {name}={raw!r} khong phai so — dung mac dinh {default}")
        return default
    if lo is not None and value < lo:
        _safe_log(f"[CONFIG] {name}={value} nho hon toi thieu {lo} — dung {lo}")
        return lo
    if hi is not None and value > hi:
        _safe_log(f"[CONFIG] {name}={value} lon hon toi da {hi} — dung {hi}")
        return hi
    return value




PLANNER_TIMEOUT_SECONDS = _env_int("PLANNER_TIMEOUT_SECONDS", 500, lo=1)


PLANNER_RETRY_TIMEOUT_SECONDS = _env_int("PLANNER_RETRY_TIMEOUT_SECONDS", 200, lo=1)


PLANNER_API_RETRIES = _env_int("PLANNER_API_RETRIES", 1, lo=0)


PLANNER_RETRY_LIMIT = _env_int("PLANNER_RETRY_LIMIT", 1, lo=0)


PLANNER_RETRY_SLEEP_SECONDS = _env_float("PLANNER_RETRY_SLEEP_SECONDS", 2.0, lo=0.0)



# ─── OpenRouter supplier failover ─────────────────────────────────────────────
# PLANNER_SUPPLIER = list of providers (OpenRouter provider slugs) the model is ALLOWED to run on,
# comma-separated. Order = priority order: if the first provider times out / has a network error the bot
# automatically moves to the next provider in the list (never a provider outside the list).
# Leave EMPTY → keep the old behaviour: OpenRouter picks the provider itself, no restriction.
# Example: PLANNER_SUPPLIER="inference.net,Modal,Baseten"
def _normalize_provider_slug(slug: str) -> str:
    """Normalise a slug into the form OpenRouter accepts.

    Users often type website DOMAIN names ("inference.net", "modal.com")
    while OpenRouter uses dashed slugs ("inference-net", "modal"). Sending
    it as-is -> provider.only matches no provider -> 404 blocks the whole request.
    Hardly any OpenRouter provider has a dot, so turning dots into dashes is safe.
    """
    slug = (slug or "").strip().lower()
    slug = slug.replace(".", "-")
    # Do NOT chop off the TLD (.com/.net/.ai). "inference-net" is a valid slug and chopping would
    # make it "inference" — wrong. Turning dots into dashes is enough since no provider has a dot.
    return slug




def _parse_supplier_list(raw: str) -> list[str]:
    """Split the supplier string into a list with empties/duplicates removed, keeping priority order."""
    seen: list[str] = []
    for part in (raw or "").replace(";", ",").split(","):
        slug = _normalize_provider_slug(part)
        if slug and slug not in seen:
            seen.append(slug)
    return seen




PLANNER_SUPPLIER = _parse_supplier_list(
    os.getenv("PLANNER_SUPPLIER", os.getenv("OPENROUTER_PLANNER_SUPPLIER", ""))
)



# ─── Auto Scan mode config ──────────────────────────────────────────────────
# Auto Scan calls Planner directly on a fixed schedule (hourly, aligned to the 1H candle close).
# There is no separate filter/review stage: a NO_TRADE label is discarded, anything else is sent as-is.
#
# ORDER/STATE variables are PER MARKET, futures vs spot kept apart, read in this order:
#   AUTOSCAN_FUTURES_<NAME> / AUTOSCAN_SPOT_<NAME>  →  AUTOSCAN_<NAME> (old name)  →  default
# fallback to the old name so the Railway config already set keeps working exactly as before the new name.
_AUTO_MARKET = ("futures", "spot")




def _market_env(market: str, name: str, default: str) -> str:
    specific = os.getenv(f"AUTOSCAN_{market.upper()}_{name}", "").strip()
    if specific:
        return specific
    legacy = os.getenv(f"AUTOSCAN_{name}", "").strip()
    return legacy or default




def _market_int(market: str, name: str, default: str, low: int | None = None) -> int:
    raw = _market_env(market, name, default)
    try:
        value = int(float(raw))
    except ValueError:
        value = int(default)
    return max(low, value) if low is not None else value




def _market_bool(market: str, name: str, default: str) -> bool:
    return _market_env(market, name, default).lower() in {"1", "true", "yes", "on"}




def _per_market(fn) -> dict[str, object]:
    return {m: fn(m) for m in _AUTO_MARKET}




# Scan interval (seconds) — Futures triggers on 15m; Spot triggers on 1H.
AUTOSCAN_INTERVAL_SECONDS: dict[str, int] = _per_market(
    lambda m: _market_int(m, "INTERVAL_SECONDS", "3600", low=60))


# Wait N more seconds after the candle closes before scanning (avoid a candle whose numbers aren't final).
AUTOSCAN_CANDLE_CLOSE_DELAY_SECONDS: dict[str, int] = _per_market(
    lambda m: _market_int(m, "CANDLE_CLOSE_DELAY_SECONDS", "5", low=0))


# Watchdog for EACH symbol in one cycle (spot has a poll-until-filled step so it differs from futures).
AUTOSCAN_SYMBOL_TIMEOUT_SECONDS: dict[str, int] = _per_market(
    lambda m: _market_int(m, "SYMBOL_TIMEOUT_SECONDS", "800", low=60))


# Whether to send the NO TRADE message to the user (usually off to avoid spam).
AUTOSCAN_SEND_NO_TRADE: dict[str, bool] = _per_market(lambda m: _market_bool(m, "SEND_NO_TRADE", "0"))



AUTOSCAN_MODES = [m.strip().lower() for m in os.getenv("AUTOSCAN_MODES", "futures").split(",") if m.strip()]


# Job scheduler only wakes up to check whether a candle-close slot is due.
# It does NOT call Binance/LLM unless should_run_auto_scan_now() returns true.
AUTOSCAN_SCHEDULER_TICK_SECONDS = _env_int("AUTOSCAN_SCHEDULER_TICK_SECONDS", 60, lo=30)


# Fast REST safety net for entry→protection handoff after a restart or a lost
# user-stream event.  The per-plan watcher is faster still; this covers plans
# created before restart and keeps protection latency bounded.
FUTURES_PROTECTION_POLL_SECONDS = _env_int("FUTURES_PROTECTION_POLL_SECONDS", 10, lo=5)


# Log retention comes from evaluation_store — it used to be defined twice with 2 different env
# fallbacks, so retention depended on which code path ran last.
AUTOSCAN_DEBUG = os.getenv("AUTOSCAN_DEBUG", "0").strip().lower() in {"1", "true", "yes", "on"}


AGENT_GUARD_ENABLED = os.getenv("AGENT_GUARD_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}


AGENT_GUARD_INTERVAL_SECONDS = _env_int("AGENT_GUARD_INTERVAL_SECONDS", 60, lo=30)


# Each user can call Planner at most N times per Auto Scan day (07:00 VN to 06:59 the next day).
# AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY is the name to set; the older names still work as fallbacks so
# an existing Railway config keeps behaving the same after this rename.
AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY = max(
    1,
    _env_int(
        "AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY",
        _env_int("AUTO_SCAN_MAX_FINAL_AI_CALLS_PER_DAY",
                 _env_int("AUTO_SCAN_MAX_GLM_CALLS_PER_DAY", 5, lo=1), lo=1),
        lo=1,
    ),
)


# Quota is per agent, not per user. 4 agents × 100 = 400 calls/user/day.
AUTOSCAN_AGENT_QUOTA_PER_DAY = _env_int(
    "AUTOSCAN_AGENT_QUOTA_PER_DAY",
    AUTOSCAN_MAX_PLANNER_CALLS_PER_DAY,
    lo=1,
)



# OpenRouter — single provider for Planner, the only AI stage left in the pipeline.
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")


OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")


PLANNER_MODEL = os.getenv("PLANNER_MODEL", os.getenv("OPENROUTER_PLANNER_MODEL", "deepseek/deepseek-v4-flash-0731"))


PLANNER_TEMPERATURE = _env_float("PLANNER_TEMPERATURE", 0.2, lo=0.0, hi=2.0)


PLAN_REVIEWER_ENABLED = os.getenv("PLAN_REVIEWER", "0").strip().lower() in {"1", "true", "yes", "on"}


PLAN_REVIEWER_MODEL = "openai/gpt-6-luna-decisions"


PLAN_REVIEWER_TIMEOUT_SECONDS = _env_int("PLAN_REVIEWER_TIMEOUT_SECONDS", 45)


PLAN_REVIEWER_MIN_TOTAL = _env_int("PLAN_REVIEWER_MIN_TOTAL", 20, lo=1)



_REVIEW_SCORE_CRITERIA = [
    "1: trái ngược rõ với dữ liệu hoặc hoàn toàn không đạt tiêu chí.",
    "2: hầu như không có căn cứ; lỗi nghiêm trọng.",
    "3: căn cứ rất yếu, nhiều điểm mâu thuẫn.",
    "4: yếu; phần lớn nhận định chưa được packet hỗ trợ.",
    "5: dưới mức chấp nhận; thiếu căn cứ quan trọng.",
    "6: trung tính/không đủ dữ liệu để kết luận chắc; chỉ đạt một phần.",
    "7: chấp nhận được; có căn cứ chính nhưng còn điểm yếu.",
    "8: khá vững; dữ liệu hỗ trợ rõ, chỉ còn hạn chế nhỏ.",
    "9: vững; lập luận nhất quán và được packet hỗ trợ tốt.",
    "10: hoàn toàn nhất quán, được dữ liệu trực tiếp hỗ trợ và không có thiếu sót đáng kể.",
]



_PLAN_REVIEW_QUESTIONS = {
    "direction_supported": "Chấm mức độ hướng LONG/SHORT (Spot: BUY) được hỗ trợ bởi thứ bậc khung thời gian {context} → {structure} nêu trong state.timeframe_roles. Chấp nhận bình đẳng cả lệnh thuận xu hướng, lệnh giao dịch khi {context} đã chững đà rơi/tăng và {structure} đã đảo chiều cấu trúc (tạo đáy cao dần/phá đỉnh gần cho LONG, hoặc tạo đỉnh thấp dần/phá đáy gần cho SHORT), lẫn lệnh đảo chiều tại vùng cản lớn có xác nhận nến đóng; tuyệt đối không máy móc bắt giá phải nằm trên/dưới EMA200 của {context} và không thiên vị SHORT hơn LONG. Không chấm dựa trên kết quả giá tương lai.",
    "trigger_confirmed": "Chấm mức độ trigger cùng hướng được xác nhận bằng nến đã đóng trên khung trigger {trigger} nêu trong state.timeframe_roles. Nếu setup chưa có trigger đã đóng, chấm thấp.",
    "entry_retested": "Chấm mức độ vùng Entry của setup này đã thực sự được giá kiểm tra VÀ có phản ứng xác nhận trên nến đã đóng. Chạm/đi xuyên mà không có phản ứng xác nhận không đủ. Không dùng khoảng cách cố định; không coi một lần retest tương lai là đã xảy ra.",
    "claims_match_packet": "Chấm mức độ các khẳng định thực tế trong kich_hoat và toàn bộ bang_chung (entry, sl, tp1, tp2) khớp với packet, bao gồm khối CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ và MỨC THAM CHIẾU. Chấp nhận làm tròn hợp lý hoặc suy luận OHLC có thể tái lập; chấm thấp nếu bịa mức cản không có thật, hoặc để tp2 là null vô căn cứ trong khi packet vẫn còn mốc cản khung lớn rõ ràng phía sau tp1 mà không nêu được vật cản nào chặn đường.",
    "sl_tp_match_structure": "Chấm đồng thời 4 ý: (a) SL gốc do Planner đề xuất (trước mọi điều chỉnh sau đó) đặt hẳn ra ngoài đỉnh/đáy swing bảo vệ thực sự của khung cấu trúc kèm khoảng thở ngoài nhiễu biên độ trung bình 1 nến khung cấu trúc, chấm thấp nếu đặt SL bó sát Entry theo râu khung trigger hoặc theo nếp nghỉ nhỏ ngay sát giá; (b) TP1 đón trước vùng cản cấu trúc đa giờ thực sự có ý nghĩa (cản [{context}], cản swing [{structure}] lớn chưa phá, biên range rộng hoặc mốc ngày/tuần; không bắt lỗi nếu TP1 vượt qua một nếp gấp phụ [{structure}] nằm quá sát Entry trong nhịp phá vỡ/tiếp diễn hợp lệ, và chấm thấp nếu đặt TP1 kiểu lướt sóng ngắn sát Entry trên đỉnh/đáy cục bộ vài giờ gần nhất hoặc phóng xuyên tường cản lớn [{context}]); (c) tp2 phản ánh trung thực bản đồ cản khung lớn, không bỏ null lười biếng và không phóng xuyên tường cản dày; (d) lựa chọn muc_tieu_chot (TP1 hay TP2) hợp lý với bối cảnh xu hướng/biên độ. Không tự áp tỷ lệ R:R hay khoảng giá cố định.",
}



DB_PATH           = os.getenv("DB_PATH", "bot.db")



# The fetch windows below are each frame's raw-candle count for indicator warm-up
# (see SPOT_TIMEFRAMES; Futures mode uses FUTURES_TIMEFRAMES above).


# ─── Futures (mode "futures") config ───────────────────────────────────────────
# Mode "futures" is shown to the user as FUTURES and uses 3 frames 4H/1H/15m.
# The internal name "futures" stays as is (DB schema, lifecycle, quota unchanged).
FUTURES_TIMEFRAMES = {
    "4H":  ("4h",  _env_int("FUTURES_FETCH_4H", 300)),
    "1H":  ("1h",  _env_int("FUTURES_FETCH_1H", 300)),
    "15m": ("15m", _env_int("FUTURES_FETCH_15M", 300)),
}




def _parse_futures_display() -> dict[str, int]:
    # Raw packet budget follows the decision roles: 18 context (4H = 3d), 30 structure (1H = 30h),
    # 48 trigger (15m = 12h: 24 full-column recent rows + 24 compact older rows so the model sees a
    # multi-hour swing horizon rather than anchoring TP/SL on a cramped 6h box).
    # Indicator warm-up still uses FUTURES_TIMEFRAMES (300).
    defaults = {"4H": 18, "1H": 30, "15m": 48}
    raw = (os.getenv("FUTURES_DISPLAY", "") or "").strip()
    if not raw:
        return defaults
    try:
        for chunk in raw.replace(";", ",").split(","):
            if ":" not in chunk:
                continue
            key, value = chunk.split(":", 1)
            key = key.strip()
            if key in defaults:
                defaults[key] = max(1, int(float(value.strip())))
    except Exception:
        pass
    return defaults




FUTURES_DISPLAY = _parse_futures_display()


# Only the last N closed candles per frame print all columns vr/tb%/rng/cl%; older candles print abbreviated.
FUTURES_FULL_COLS_N = _env_int("FUTURES_FULL_COLS_N", 24)



# The Futures SL buffer is no longer configured here: it is DERIVED from the market
# (`3 × ATR14(4H)%`, floor 3 %, skip at 5 %) inside `trading/plan_gates.py` — see
# `specifications/UD/tp_sl_guard.md`.
# Spot runs the SAME ATR maths (`3 × ATR14(4H)%`, floor 3 %) but 20 % is only its CEILING:
# the plan is SKIPPED when the buffer reaches it (there is no liquidation on spot, so the
# futures 5 % skip / 7 % SL_total rules do not apply). See `plan_gates.evaluate_spot_plan`.
SPOT_SL_BUFFER_CEILING_PCT = 0.20
# Deprecated alias — the old name meant "the fixed 20 % buffer"; it is the ceiling now.
SPOT_SL_BUFFER_PCT = SPOT_SL_BUFFER_CEILING_PCT



_ORDERBOOK_DEPTH_ALLOWED = (5, 10, 20, 50, 100, 500, 1000)


_orderbook_depth_requested = _env_int("ORDERBOOK_DEPTH_LIMIT", 100)


ORDERBOOK_DEPTH_LIMIT = _orderbook_depth_requested if _orderbook_depth_requested in _ORDERBOOK_DEPTH_ALLOWED else 100


ORDERBOOK_BANDS_PCT = (0.10, 0.25, 0.50)


ORDERBOOK_ZONE_BIN_PCT = 0.05



SPOT_TIMEFRAMES = {
    # Daily context, 4H structure, 1H trigger. Fetch enough history for EMA/ADX/volume
    # warm-up; only a compact recent window is sent to the planner (see _v50_raw_limit).
    "1D": ("1d", _env_int("SPOT_FETCH_1D", 300)),
    "4H": ("4h", _env_int("SPOT_FETCH_4H", 300)),
    "1H": ("1h", _env_int("SPOT_FETCH_1H", 300)),
}



# Frame set for LONG-TERM analysis (Predictions tab): trigger1D, structure1W, context1M.
# Same roles as short-term SPOT (trigger/structure/context), only the frames differ.
SPOT_LONG_ROLES = ("1D", "1W", "1M")


PREDICT_LONG_TIMEFRAMES = {
    "1D": ("1d", _env_int("PREDICT_LONG_FETCH_1D", 300)),
    "1W": ("1w", _env_int("PREDICT_LONG_FETCH_1W", 300)),
    "1M": ("1M", _env_int("PREDICT_LONG_FETCH_1M", 300)),
}




def _parse_spot_display() -> dict[str, int]:
    # Keep the same display allocation by role: 48 trigger, 30 structure, 18 context.
    defaults = {"1H": 48, "4H": 30, "1D": 18}
    raw = (os.getenv("SPOT_DISPLAY", "") or "").strip()
    if not raw:
        return defaults
    try:
        supplied: dict[str, int] = {}
        for chunk in raw.replace(";", ",").split(","):
            if ":" not in chunk:
                continue
            key, value = chunk.split(":", 1)
            key = key.strip()
            if key in {"1H", "4H", "1D", "1W"}:
                supplied[key] = max(1, int(float(value.strip())))
        # Remap an old 1W/1D/4H configuration by its former roles so an existing
        # SPOT_DISPLAY keeps the same context/structure/trigger row counts.
        if "1W" in supplied:
            for old, new in (("1W", "1D"), ("1D", "4H"), ("4H", "1H")):
                if old in supplied:
                    defaults[new] = supplied[old]
            if "1H" in supplied:
                defaults["1H"] = supplied["1H"]
        else:
            for key in defaults:
                if key in supplied:
                    defaults[key] = supplied[key]
    except Exception:
        pass
    return defaults




SPOT_DISPLAY = _parse_spot_display()


SPOT_FULL_COLS_N = max(1, _env_int("SPOT_FULL_COLS_N", 24))



# Lifecycle is stored per mode: futures or spot
# (ENTRY_WAIT_HOURS / TRADE_MAX_HOLD_HOURS are imported from evaluation_store.py above -
# the single source of truth, to avoid the hour mismatch between the two modules that happened before.)

CHECK_INTERVAL_HOURS = {
    "futures": 0.5,     # Futures: check every 30min, matching job_check_predictions' own 30min interval
    "spot": 12,       # Spot: check every 12h
}



RESULT_CHECK_INTERVAL = {
    "futures": "5m",    # Futures: check SL/TP touches on 5m candles
    "spot": "1h",     # Spot: score the outcome using 1-hour candles
}



VISIBLE_PREDICTION_RETENTION_LIMIT = 10


HIDDEN_LEARNING_RETENTION_LIMIT = 5


# Predictions still being tracked (waiting for entry / already filled, waiting for the SL-TP check). Never
# pruned: deleting them means the auto-check job no longer sees the position → it never resolves to WIN/LOSS,
# and auto_scan_signals.prediction_id becomes a dangling reference.
OPEN_PREDICTION_RESULTS = ("PENDING_ENTRY", "ENTRY_FILLED")


# REJECTED_PLAN/NO_TRADE are no longer saved into predictions after every analysis.
# This variable is kept only to filter legacy data from older DB versions.
HIDDEN_LEARNING_RESULTS = ("REJECTED_PLAN", "NO_TRADE")


VN_TZ = timezone(timedelta(hours=7))




MINIAPP_AGENT_COUNT_MAX = 5




# Check switch when ENABLING an agent (key → trading permission → Futures cross).
# Tests switch it off to avoid calling the real Binance; tests/test_enable_checks.py turns it back on.
_ENABLE_CHECKS = True




def _normalize_auto_scan_modes() -> list[str]:
    result = []
    for m in AUTOSCAN_MODES or ["futures"]:
        mm = str(m).strip().lower()
        if mm in {"scalp", "short", "intraday", "futures", "15m"}:
            result.append("futures")
        elif mm in {"swing", "long", "spot", "4h"}:
            result.append("spot")
    return result or ["futures"]




# Autoscan quet toi da 5 coin moi (user, market) — khop voi 5 agent moi tab cua Mini App.
# Moi symbol co watchdog timeout rieng nen giu gioi han ro rang, khong quet vo han.
AUTOSCAN_MAX_SYMBOLS_PER_SESSION = 5




def _parse_auto_scan_symbols_text(symbols_text: str | None, market: str = "spot") -> list[str]:
    """Tach chuoi "eth,btc,xrp" thanh list symbol, TOI DA 3, giu duy nhat coin dau tien? khong.

    Nhinieu hon 3 thi cat bo phan du (khong bao loi o day) — cho phep caller quyet dinh
    bao loi hay im lang cat.
    """
    raw = (symbols_text or "").strip()
    if not raw:
        return []
    parts = []
    for chunk in raw.replace(";", ",").split(","):
        for item in chunk.split():
            if item.strip():
                parts.append(item.strip())
    clean = []
    seen = set()
    for item in parts:
        sym = normalize_auto_scan_symbol(item, market)
        if sym and sym not in seen:
            clean.append(sym)
            seen.add(sym)
    return clean[:AUTOSCAN_MAX_SYMBOLS_PER_SESSION]




def normalize_auto_scan_symbol(symbol: str, market: str = "spot") -> str:
    """Normalise the analysis symbol for the right market.

    Futures must keep aliases like 1000SHIBUSDT; Spot converts that alias back to SHIBUSDT.
    The function used to always use Spot, so enabling Futures for shib could store SHIBUSDT and make
    Futures analyse the wrong symbol / fetch no candles.
    """
    return resolve_binance_symbol(symbol, market)
