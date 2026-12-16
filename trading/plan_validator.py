import math


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            value = value.replace(",", "").strip()
            if not value:
                return None
        num = float(value)
    except Exception:
        return None
    if not math.isfinite(num):
        return None
    return num


def validate_plan(plan: dict, facts: dict) -> list[str]:
    errors: list[str] = []
    plan = plan or {}

    quyet_dinh = str(plan.get("quyet_dinh") or "").upper().replace(" ", "_").replace("-", "_")
    if quyet_dinh not in {"LONG", "SHORT", "BUY", "NO_TRADE"}:
        return [f"quyet_dinh phải là LONG, SHORT, BUY hoặc NO_TRADE, nhận được {plan.get('quyet_dinh')!r}."]
    if quyet_dinh == "NO_TRADE":
        return errors

    entry_thap = _num(plan.get("entry_thap"))
    entry_cao = _num(plan.get("entry_cao"))
    sl = _num(plan.get("sl"))
    tp1 = _num(plan.get("tp1"))
    tp2 = _num(plan.get("tp2"))
    if entry_thap is None or entry_cao is None or sl is None or tp1 is None:
        missing = [k for k, v in (("entry_thap", entry_thap), ("entry_cao", entry_cao), ("sl", sl), ("tp1", tp1)) if v is None]
        errors.append(f"Thiếu mức giá hợp lệ: {', '.join(missing)}.")
        return errors
    if any(v <= 0 for v in (entry_thap, entry_cao, sl, tp1)) or (tp2 is not None and tp2 <= 0):
        errors.append("Các mức giá Entry/SL/TP phải > 0.")
        return errors
    if entry_thap > entry_cao:
        errors.append(f"entry_thap ({entry_thap}) phải ≤ entry_cao ({entry_cao}).")
        return errors

    if quyet_dinh in {"LONG", "BUY"}:
        if not (sl < entry_thap):
            errors.append(f"LONG: SL ({sl}) phải < Entry thấp ({entry_thap}).")
        if not (entry_cao < tp1):
            errors.append(f"LONG: Entry cao ({entry_cao}) phải < TP1 ({tp1}).")
        if tp2 is not None and not (tp2 > tp1):
            errors.append(f"LONG: TP2 ({tp2}) phải > TP1 ({tp1}).")
    else:
        if not (sl > entry_cao):
            errors.append(f"SHORT: SL ({sl}) phải > Entry cao ({entry_cao}).")
        if not (entry_thap > tp1):
            errors.append(f"SHORT: Entry thấp ({entry_thap}) phải > TP1 ({tp1}).")
        if tp2 is not None and not (tp2 < tp1):
            errors.append(f"SHORT: TP2 ({tp2}) phải < TP1 ({tp1}).")

    # `muc_tieu_chot` chooses which single level takes the WHOLE position. A missing value is
    # accepted (the executor falls back to TP1 via `tp_labels.plan_tp1_share`) so older callers
    # that never set it keep working, but an EXPLICIT wrong value is refused, and "TP2" without a
    # real TP2 can never be honoured.
    muc_tieu_chot = str(plan.get("muc_tieu_chot") or "").strip().upper()
    if muc_tieu_chot and muc_tieu_chot not in {"TP1", "TP2"}:
        errors.append(f"muc_tieu_chot chỉ nhận TP1 hoặc TP2, nhận được {plan.get('muc_tieu_chot')!r}.")
    elif muc_tieu_chot == "TP2" and tp2 is None:
        errors.append("muc_tieu_chot là TP2 nhưng tp2 đang trống.")

    return errors
