"""Plan parsing / validation helpers extracted from analyze.py (move-only refactor, step 3).

Pure text/number helpers: no network, DB, config, logging or module-level state,
so plan parsing can be imported and tested without pulling in the rest of analyze.py.
Prompts and the prompt .txt files are deliberately untouched.
"""

import json
import re


def _calc_rr(direction: str, entry_price: float | None, sl: float | None, outcome_price: float | None, result: str) -> float | None:
    if entry_price is None or sl is None or outcome_price is None:
        return None
    risk = abs(entry_price - sl)
    if risk <= 0:
        return None
    if result == "LOSS":
        return -1.0
    if direction == "LONG":
        return (outcome_price - entry_price) / risk
    if direction == "SHORT":
        return (entry_price - outcome_price) / risk
    return None


def _range_low_high(a: float | None, b: float | None) -> tuple[float | None, float | None]:
    if a is None or b is None:
        return None, None
    low = min(float(a), float(b))
    high = max(float(a), float(b))
    return low, high


def _entry_touched(direction: str, entry_low: float | None, entry_high: float | None, high: float, low: float) -> bool:
    low_zone, high_zone = _range_low_high(entry_low, entry_high)
    if low_zone is None or high_zone is None:
        return False
    # A candle touches the Entry zone when its [low, high] range intersects the Entry range.
    return low <= high_zone and high >= low_zone


def _price_in_entry_range(price: float | None, entry_low: float | None, entry_high: float | None) -> bool:
    if price is None:
        return False
    low_zone, high_zone = _range_low_high(entry_low, entry_high)
    if low_zone is None or high_zone is None:
        return False
    return low_zone <= float(price) <= high_zone


def _entry_price(direction: str, entry_low: float | None, entry_high: float | None, fill_price: float | None = None) -> float | None:
    if fill_price is not None:
        return float(fill_price)
    low_zone, high_zone = _range_low_high(entry_low, entry_high)
    if low_zone is None or high_zone is None:
        return None
    # Prefer the side that fills first: LONG at the top of the zone, SHORT at
    # the bottom. This keeps the Entry LIMIT from waiting for a pullback that
    # may never come.
    dir_value = str(direction or "").upper()
    if dir_value in ("LONG", "BUY"):
        return high_zone
    if dir_value in ("SHORT", "SELL"):
        return low_zone
    return (low_zone + high_zone) / 2


def _compat_lifecycle_status(result: str | None, action: str | None = None) -> str:
    mapping = {
        "WIN": "TP1_HIT",
        "LOSS": "SL_HIT",
        "AMBIGUOUS": "AMBIGUOUS_TP_SL",
        "NOT_FILLED": "EXPIRED_NOT_FILLED",
        "EXPIRED": "EXPIRED_AFTER_ENTRY",
        "PENDING_ENTRY": "WAITING_TRIGGER",
        "ENTRY_FILLED": "ENTRY_FILLED",
    }
    if action == "fill":
        return "ENTRY_FILLED"
    return mapping.get(str(result or "").upper(), str(result or action or "SETUP_CREATED").upper())


def _extract_json_object(text: str) -> dict | None:
    """Extract a JSON object from the model output, even if the model wrapped it in ```json."""
    if not text:
        return None
    raw = text.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE).strip()
    raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass

    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(raw[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _num_or_none(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, str):
            value = value.replace(",", "").strip()
        return float(value)
    except Exception:
        return None


def _extract_legacy_confidence(output: str | None) -> float | None:
    """Compatibility parser: accepts old confidence labels as well as the new Signal Score."""
    text = output or ""
    patterns = [
        r"(?:Điểm\s+tín\s+hiệu|Diem\s+tin\s+hieu|Signal\s+score|Độ\s+chắc\s+chắn|Điểm\s+chắc\s+chắn|Điểm\s+tin\s+cậy\s+AI)\s*:\s*([0-9]+(?:\.[0-9]+)?)(?:\s*(?:%|/\s*100))?",
        r"QUYẾT\s+ĐỊNH[:\s]+(?:LONG|SHORT|NO[_\s-]?TRADE|KHÔNG\s+VÀO\s+LỆNH|KHONG\s+VAO\s+LENH)\s*[—\-]\s*([0-9]+(?:\.[0-9]+)?)\s*%",
        r"(?:📈|📉)?\s*(?:LONG|SHORT|NO[_\s-]?TRADE)\s*[—\-]\s*([0-9]+(?:\.[0-9]+)?)\s*%",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, flags=re.IGNORECASE)
        if m:
            try:
                return min(max(float(m.group(1)), 0.0), 100.0)
            except Exception:
                pass
    return None


# ─── Parse prediction from output ───

def parse_prediction_from_output(output: str) -> dict:
    def find_price(patterns: list[str], text: str | None = None) -> float | None:
        haystack = output if text is None else text
        for pat in patterns:
            m = re.search(pat, haystack, re.IGNORECASE)
            if m:
                try:
                    return float(m.group(1).replace(",", ""))
                except Exception:
                    pass
        return None

    # Direction: prefers the QUYET DINH (DECISION) line, falls back to emoji
    direction = "WAIT"
    # [*_]* tolerates the model wrapping the decision in markdown emphasis, e.g. "QUYẾT ĐỊNH: **SHORT**" —
    # without it the value never matches at all and direction silently falls through to "WAIT".
    m = re.search(r"QUYẾT ĐỊNH[:\s]+[*_]*(LONG|SHORT|BUY|MUA|NO[_\s-]?TRADE|KHÔNG\s+VÀO\s+LỆNH|KHONG\s+VAO\s+LENH)", output, re.IGNORECASE)
    if m:
        raw_direction = m.group(1).upper().replace("-", "_").replace(" ", "_")
        direction = "NO_TRADE" if raw_direction in ("NO_TRADE", "NO__TRADE", "KHÔNG_VÀO_LỆNH", "KHONG_VAO_LENH") else ("LONG" if raw_direction in ("BUY", "MUA") else raw_direction)
    elif re.search(r"📈\s*LONG", output):
        direction = "LONG"
    elif re.search(r"📉\s*SHORT", output):
        direction = "SHORT"

    selected_output = output
    if direction in ("LONG", "SHORT"):
        section_match = re.search(
            rf"(?m)^\s*(?:📈|📉)?\s*{direction}\s*[—\-]",
            output,
            re.IGNORECASE,
        )
        if section_match:
            selected_output = output[section_match.start():]
            other_direction = "SHORT" if direction == "LONG" else "LONG"
            next_match = re.search(
                rf"(?m)^\s*(?:📈|📉)?\s*{other_direction}\s*[—\-]",
                selected_output[1:],
                re.IGNORECASE,
            )
            risk_match = re.search(r"\n\s*(?:⚠️|📊|Lưu ý|Rủi ro)", selected_output[1:], re.IGNORECASE)
            cut_points = [
                match.start() + 1
                for match in [next_match, risk_match]
                if match is not None
            ]
            if cut_points:
                selected_output = selected_output[:min(cut_points)]

    # Entry - can be a range like "95,000-95,500" or a single value like "95,000"
    entry_low = entry_high = None
    # Accept every separator a model realistically puts between the two Entry bounds. Matching only
    # matching just "-" and "–" meant a dash or the word "to" silently dropped the upper bound, collapsing the
    # Entry zone to a single price that the tracker then almost never sees touched.
    em = re.search(
        r"Entry[:\s]+[*_]*\s*([0-9,\.]+)(?:\s*(?:[-–—‒−~]|đến|tới|to)\s*[*_]*\s*([0-9,\.]+))?",
        selected_output,
        re.IGNORECASE,
    )
    if em:
        try:
            entry_low  = float(em.group(1).replace(",", ""))
            entry_high = float(em.group(2).replace(",", "")) if em.group(2) else entry_low
        except Exception:
            pass

    # [*_]* here too — same markdown-emphasis gap as Entry/direction/status; a bolded "SL: **64,050**"
    # would otherwise silently parse as no SL at all and get the whole plan rejected for a missing field.
    sl  = find_price([r"SL[:\s]+[*_]*\s*([0-9,\.]+)"], selected_output)
    # The user-facing render shows a SINGLE "TP:" line (one exit level); keep accepting the old
    # "TP1:" form too so any legacy text still parses.
    tp1 = find_price([r"TP1?[:\s]+[*_]*\s*([0-9,\.]+)"], selected_output)
    tp2 = find_price([r"TP2[:\s]+[*_]*\s*([0-9,\.]+)"], selected_output)

    setup_strength = None
    setup_match = re.search(
        r"(?:Độ\s+mạnh\s+setup|Chất\s+lượng\s+kế\s+hoạch)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/\s*100)?",
        output,
        flags=re.IGNORECASE,
    )
    if setup_match:
        try:
            setup_strength = min(max(float(setup_match.group(1)), 0.0), 100.0)
        except Exception:
            setup_strength = None

    signal_score = _extract_legacy_confidence(output)
    confidence = signal_score

    return {
        "direction":  direction,
        "signal_score": signal_score,
        "confidence": confidence,
        "setup_strength": setup_strength,
        "entry_low":  entry_low,
        "entry_high": entry_high,
        "sl":         sl,
        "tp1":        tp1,
        "tp2":        tp2,
    }


def parse_predict_horizon(text: str) -> str | None:
    """'short' / 'long' / None — accepts every spelling the Predictions chat can send.

    The UI sends the canonical value the Spot "Chế độ" selector uses ("short"/"long", the
    ``SPOT_MODE_LABEL`` keys), so those are accepted verbatim; the typed Vietnamese answers keep
    working in every variant: with/without accents, with/without spaces, upper/lower case:
    "ngắn", "ngan", "ngan han", "nganhan", "dài", "dai", "dai han", "daihan" (including a trailing
    ?/.,!).
    """
    t = "".join(str(text or "").lower().split()).rstrip("?.,!…")
    if not t:
        return None
    try:
        import unicodedata
        folded = "".join(ch for ch in unicodedata.normalize("NFD", t)
                         if not unicodedata.combining(ch))
    except Exception:
        folded = t
    # Canonical names first: "short"/"long" are what /api/predict/start receives from the UI.
    if folded in {"short", "ngan", "nganhan"}:
        return "short"
    if folded in {"long", "dai", "daihan"}:
        return "long"
    return None


def validate_chat_plan(plan: dict) -> str | None:
    """Minimal geometry verification for the Predictions tab — NO reviewer, NO scoring, NO SL buffer.

    Whatever the LLM returns is passed straight to the user as long as Entry/SL/TP satisfy
    Spot BUY geometry (`0 < sl < entry_thap <= entry_cao < tp1`, and `tp2 > tp1` when present,
    plus a consistent `muc_tieu_chot` if set). Returns the failure reason, None when valid.
    """
    if not isinstance(plan, dict):
        return "Không đọc được kế hoạch từ model."
    entry_low = _num_or_none(plan.get("entry_thap"))
    entry_high = _num_or_none(plan.get("entry_cao"))
    sl = _num_or_none(plan.get("sl"))
    tp1 = _num_or_none(plan.get("tp1"))
    tp2 = _num_or_none(plan.get("tp2"))
    missing = []
    if entry_low is None or entry_high is None:
        missing.append("Entry")
    if sl is None:
        missing.append("SL")
    if tp1 is None:
        missing.append("TP1")
    if missing:
        return "Kế hoạch thiếu " + ", ".join(missing) + "."
    if entry_low <= 0 or entry_high <= 0 or sl <= 0 or tp1 <= 0 or (tp2 is not None and tp2 <= 0):
        return "Các mức giá Entry/SL/TP phải lớn hơn 0."
    if entry_high < entry_low:
        return "Vùng Entry không hợp lệ (cạnh trên nhỏ hơn cạnh dưới)."
    if sl >= entry_low:
        return "SL phải nhỏ hơn vùng Entry."
    if tp1 <= entry_high:
        return "TP1 phải lớn hơn vùng Entry."
    if tp2 is not None and tp2 <= tp1:
        return "TP2 phải lớn hơn TP1."
    raw_choice = plan.get("muc_tieu_chot")
    if raw_choice is not None and str(raw_choice).strip() != "":
        choice = str(raw_choice).strip().upper()
        if choice not in {"TP1", "TP2"}:
            return f"muc_tieu_chot chỉ nhận TP1 hoặc TP2, nhận được {raw_choice!r}."
        if choice == "TP2" and tp2 is None:
            return "muc_tieu_chot là TP2 nhưng tp2 đang trống."
    return None
