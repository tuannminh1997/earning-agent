"""Which take-profit legs really exist for a plan — the owner's "Không áp dụng" rule.

This is the ONE place the rule lives. It was factored out of the API payload builder
(``api/server.py``, ``_read_agent_plan_live_values``) so the Telegram builders can reuse
the exact same conditions instead of re-deriving them from the TP1 ratio:

    share == 0  → the whole position closes at TP2, so the TP1 leg never fills
    share == 1  → the whole position closes at TP1, so the TP2 leg never fills
    no TP2      → the TP2 leg does not exist at all

``tp1_share`` is the agent's TP1 ratio stored ON THE PLAN (0..1). ``None`` means "not
stored / unknown" → nothing is declared "not applicable" (the price stays visible).

A leg is only "not applicable" — never "Không áp dụng" a leg whose split is unknown, and
never recompute the split here: ``execution/orders.split_tp_qty`` owns the arithmetic.
"""

#: The label the user sees on a leg that receives no part of the position.
NA_LABEL = "Không áp dụng"


def plan_tp1_share(plan: dict | None) -> float:
    """The TP1 ratio a plan must be PLACED with — derived from the model's own exit choice.

    The owner removed the per-user "Tỷ trọng TP1" slider: every plan now closes 100 % of the
    position at ONE level, and the model decides which one through ``muc_tieu_chot``:

      * ``"TP1"`` (or a plan without a usable TP2) → ``1.0`` — everything exits at TP1;
      * ``"TP2"`` with a real TP2 price          → ``0.0`` — everything exits at TP2.

    Reusing the stored ``tp1_share`` column (``1.0`` / ``0.0``) keeps the executor
    (`split_tp_qty`), the ledger, the Telegram builders and the Mini App labels working
    unchanged: ``1.0`` puts the whole quantity on the TP1 leg, ``0.0`` on the TP2 leg.
    An unknown/missing choice falls back to TP1, which is the safe, always-valid leg.
    """
    plan = plan or {}
    try:
        tp2 = plan.get("tp2")
        tp2_value = float(tp2) if tp2 is not None else None
    except (TypeError, ValueError):
        tp2_value = None
    if tp2_value is None or tp2_value <= 0:
        return 1.0
    if str(plan.get("muc_tieu_chot") or "").strip().upper() == "TP2":
        return 0.0
    return 1.0


def chosen_tp_price(tp1, tp2, tp1_share) -> float | None:
    """The SINGLE take-profit the position exits at: `tp2` when the whole position goes there
    (share 0), otherwise `tp1`. User-facing messages show this one level, never both.

    `tp1_share` is the stored ratio (1.0 = all at TP1, 0.0 = all at TP2); a missing/unreadable
    value is treated as TP1, matching `plan_tp1_share`.
    """
    try:
        share = float(tp1_share) if tp1_share is not None else 1.0
    except (TypeError, ValueError):
        share = 1.0
    if tp2 is not None:
        try:
            tp2_val = float(tp2)
            if tp2_val > 0 and share <= 0:
                return tp2_val
        except (TypeError, ValueError):
            pass
    if tp1 is None:
        return None
    try:
        return float(tp1)
    except (TypeError, ValueError):
        return None


def chosen_tp_from_plan(plan: dict | None) -> float | None:
    """`chosen_tp_price` for a plan dict (uses the model's `muc_tieu_chot` via `plan_tp1_share`)."""
    plan = plan or {}
    return chosen_tp_price(plan.get("tp1"), plan.get("tp2"), plan_tp1_share(plan))


def tp_legs_not_applicable(has_tp2: bool,
                           tp1_share: float | None) -> tuple[bool, bool]:
    """``(tp1_not_applicable, tp2_not_applicable)`` for a plan with this ratio.

    ``has_tp2`` is "the plan carries a TP2 price"; ``tp1_share`` is the stored ratio.
    The returned pair is what the API payloads, the frontend and the Telegram messages
    all render as "Không áp dụng".
    """
    share = tp1_share
    has_second = bool(has_tp2)
    tp1_na = has_second and share is not None and share <= 0
    tp2_na = (not has_second) or (share is not None and share >= 1)
    return tp1_na, tp2_na
