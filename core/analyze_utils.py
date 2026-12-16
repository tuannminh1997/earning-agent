"""Small pure helpers: clocks, timestamp parsing/formatting and text utilities.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import numpy as np
from datetime import (
    datetime,
    timezone,
)
from core.analyze_config import (
    VN_TZ,
)




def _log_market_mode_banner() -> None:
    """Print configured Binance REST endpoints once at import time."""
    try:
        from execution import executor as _exec

        print(
            f"[MARKET_MODE] LIVE - futures={_exec.FUTURES_API_BASE} "
            f"spot={_exec.SPOT_API_BASE}",
            flush=True,
        )
    except Exception:
        pass




_log_market_mode_banner()




# ─── DB ───────────────────────────────────────────────────────────────────────

def utc_now() -> datetime:
    return datetime.now(timezone.utc)




def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()




def parse_utc_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)




def format_vn_datetime(value: str | datetime | None) -> str:
    if not value:
        return "-"
    dt = value if isinstance(value, datetime) else parse_utc_datetime(value)
    if dt is None:
        return "-"
    local = dt.astimezone(VN_TZ)
    return local.strftime("%H:%M ngày %d/%m/%Y")



# ─── Format helpers ───────────────────────────────────────────────────────────

def fmt(v, decimals: int | None = None) -> str:
    if v is None or isinstance(v, bool):
        return "N/A"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "N/A"
    if not np.isfinite(v):
        return "N/A"
    # An explicit decimals request (RSI, CVD, vol_ratio, ADX...) is always honored exactly — these
    # aren't prices, so a fixed decimal count is the actual intent, not the number's magnitude.
    if decimals is not None:
        return f"{v:,.{decimals}f}"
    # No decimals given: adaptive precision for price display, where magnitude is what actually
    # determines meaningful precision — a coin priced at 0.00001234 needs 8 decimals to be
    # meaningful, one priced at 65,000 only needs 2.
    if abs(v) >= 100:
        return f"{v:,.2f}"
    if abs(v) >= 1:
        return f"{v:,.4f}"
    return f"{v:,.8f}"




def macd_momentum_text(macd_hist: float | None, decimals: int = 4) -> str:
    """Describe the MACD histogram in plain wording so the raw `Hist` jargon doesn't leak into the output."""
    if macd_hist is None or (isinstance(macd_hist, float) and np.isnan(macd_hist)):
        return "động lượng MACD N/A"
    value = fmt(macd_hist, decimals)
    if macd_hist > 0:
        return f"động lượng MACD dương {value}"
    if macd_hist < 0:
        return f"động lượng MACD âm {value}"
    return "động lượng MACD trung tính 0"




# ─── Select current AI provider/API key/model (multi-provider config) ───


def _truncate_text(text: str | None, limit: int = 600) -> str | None:
    if not text:
        return None
    text = str(text).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."
