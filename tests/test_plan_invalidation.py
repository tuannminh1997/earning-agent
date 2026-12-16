"""E1 — a plan whose own invalidation level is already crossed must not be placed.

Measured incident (plan futu-btc-5920124635-41): the scan sampled `current_price` BEFORE the
planner call and kept using it afterwards. The planner took 19 minutes; it returned a SHORT whose
model SL was 44,000 while the market was already 44,542. The plan was dead on arrival — the
planner's own prompt forbids placing it ("Không đặt lệnh nếu giá đã vượt qua mức vô hiệu, TP1
hoặc SL") — but nothing enforced that in Python. The 6 % buffer then moved the stop to 46,640 and
the trade lost 94.12 USDT (−52 % of its margin).

`_plan_invalidated_at_placement(direction, plan, live_price)` is that missing check. It reads
`sl_original` (the MODEL's structural level), never the buffered `sl`: using the buffered stop
would let the buffer widen the level until the check never fires.
"""

from __future__ import annotations

import pytest

from core import analyze


# ─── the incident, verbatim ─────────────────────────────────────────────────────────────────
def test_the_94_usdt_trade_would_have_been_blocked():
    """Plan 41: SHORT, model SL 44,000, market 44,542 at placement → skip."""
    plan = {"entry_thap": 43490, "entry_cao": 43520,
            "sl_original": 44000.0, "sl": 46640.0,
            "tp1": 42245.0, "tp2": 41310.0}
    reason = analyze._plan_invalidated_at_placement("SHORT", plan, 44542.0)
    assert reason is not None
    assert "44,000" in reason or "44000" in reason
    assert "vô hiệu" in reason


def test_a_valid_short_above_the_entry_still_places():
    """At the moment the planner worked (market 43,267) the plan was still valid."""
    plan = {"entry_thap": 43490, "entry_cao": 43520,
            "sl_original": 44000.0, "sl": 46640.0}
    assert analyze._plan_invalidated_at_placement("SHORT", plan, 43267.0) is None


def test_a_short_exactly_at_the_invalidation_level_still_places():
    """Touching the level is not crossing it (the exchange fills at the boundary)."""
    plan = {"sl_original": 44000.0, "sl": 46640.0}
    assert analyze._plan_invalidated_at_placement("SHORT", plan, 44000.0) is None


# ─── the mirror case ──────────────────────────────────────────────────────────────────────
def test_a_long_below_its_invalidation_level_is_blocked():
    plan = {"sl_original": 1730.0, "sl": 1619.0}
    assert analyze._plan_invalidated_at_placement("LONG", plan, 1721.0) is not None
    assert analyze._plan_invalidated_at_placement("BUY", plan, 1721.0) is not None
    assert analyze._plan_invalidated_at_placement("LONG", plan, 1740.0) is None


# ─── must use sl_original, never the buffered sl ─────────────────────────────────────────
def test_the_buffered_stop_is_not_the_invalidation_level():
    """44,542 is past the model's 44,000 but NOT past the buffered 46,640.

    Reading `sl` would have let this very trade through — the buffer must not widen the gate.
    """
    plan = {"sl_original": 44000.0, "sl": 46640.0}
    assert analyze._plan_invalidated_at_placement("SHORT", plan, 44542.0) is not None


def test_falls_back_to_sl_when_the_model_level_is_missing():
    """A plan without `sl_original` still gets a check, using whatever stop it carries."""
    plan = {"sl": 44000.0}
    assert analyze._plan_invalidated_at_placement("SHORT", plan, 44542.0) is not None
    assert analyze._plan_invalidated_at_placement("SHORT", plan, 43000.0) is None


# ─── fail-open: an unreadable tick is never a reason to refuse ──────────────────────────
def test_an_unreadable_price_never_blocks_a_valid_plan():
    plan = {"sl_original": 44000.0}
    for bad in (None, 0, -5, "garbage"):
        assert analyze._plan_invalidated_at_placement("SHORT", plan, bad) is None


def test_a_plan_without_any_stop_is_not_refused():
    assert analyze._plan_invalidated_at_placement("SHORT", {}, 44542.0) is None


def test_an_unknown_direction_is_not_refused():
    plan = {"sl_original": 44000.0}
    assert analyze._plan_invalidated_at_placement("NO_TRADE", plan, 1.0) is None


# ─── the gate is wired into BOTH pipelines, before placement ─────────────────────────────
def test_both_scan_paths_check_before_placing():
    import inspect

    src = inspect.getsource(analyze)
    # definition + 2 call sites (the spot pipeline lives inside `auto_scan_symbol_for_user`,
    # the futures one in `_auto_scan_futures`).
    assert src.count("_plan_invalidated_at_placement(") >= 3
    assert src.count("_live_price_at_placement(") >= 3

    for name, start, end in (
        ("spot", src.index("async def auto_scan_symbol_for_user"),
         src.index("async def _auto_scan_futures")),
        ("futures", src.index("async def _auto_scan_futures"),
         src.index("async def _watch_futures_entry_and_protect")),
    ):
        body = src[start:end]
        check_at = body.find("_plan_invalidated_at_placement(")
        place_at = body.find("_auto_execute_plan(")
        assert check_at != -1, f"{name}: no E1 check"
        assert place_at != -1, f"{name}: no placement"
        assert check_at < place_at, f"{name}: E1 must run BEFORE the order is placed"
