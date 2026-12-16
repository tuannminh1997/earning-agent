"""Planner TP2 policy + reviewer frame/role sync.

Covers two rules introduced together:
  1. `tp2` is an objective structure-map reading, NOT an exit decision. A plan may carry a real
     `tp2` and still choose `muc_tieu_chot = "TP1"`; `tp2 = null` must be justified by naming the
     wall that blocks the extension. This keeps the planner from degenerating into "always null"
     or "tp2 exists -> always exit at TP2".
  2. The reviewer's frame names / hard rule follow the NEW design: C1 (`trend_conflict`) is gone,
     the veto is the SL/TP geometry audit, and Spot uses the RUN's actual roles (so a "Ngắn hạn"
     agent is scored on 4H/1H/15m, never a hardcoded 1D).
"""

from __future__ import annotations

import pytest

from core import analyze
from trading.plan_validator import validate_plan


# ─── planner prompts ─────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path", [
    "prompts/analyze_system_prompt_futures.txt",
    "prompts/analyze_system_prompt_spot.txt",
])
def test_prompts_separate_tp2_from_the_exit_choice(path):
    text = open(path, encoding="utf-8").read()
    # tp2 is a structure-map reading that does not depend on where the position exits.
    assert "phép đo bản đồ cấu trúc khách quan" in text
    assert "KHÔNG phụ thuộc việc bạn chốt lời" in text
    # Having a tp2 does NOT force TP2.
    assert "KHÔNG đồng nghĩa phải chọn" in text
    # Lazy null is refused; the model must name the blocking wall.
    assert "Chỉ được để `tp2` là null khi" in text
    assert "nêu đích danh mức cản" in text
    # bang_chung.tp2 always carries a Vietnamese justification (even when the number is null).
    assert "giải trình tiếng Việt" in text


def test_prompts_are_directionally_balanced_for_futures_and_spot():
    import inspect
    from trading import market_data

    futu = open("prompts/analyze_system_prompt_futures.txt", encoding="utf-8").read()
    spot = open("prompts/analyze_system_prompt_spot.txt", encoding="utf-8").read()
    # Futures: symmetric OI + no retail-bias kneejerk SHORT + 1H structure authority + minor [1H] ripple vs major [4H] wall
    assert "short-covering" in futu and "long-liquidation" in futu
    assert "không có thiên kiến mặc định nghiêng về LONG hay SHORT" in futu
    assert "long_short_top" in futu and "long_short_crowd" in futu
    assert "nếp gấp phụ" in futu and "nếp gấp phụ" in spot
    assert "ema200_4h" in futu and "EMA200" in spot
    # Top-trader ratio uses position notional, not raw account headcount
    ls_src = inspect.getsource(market_data.get_long_short_ratio_context)
    assert "topLongShortPositionRatio" in ls_src
    assert "topLongShortAccountRatio" not in ls_src
    # Model decides purely from market structure; Python filters leverage / 4.5 % SL cap afterwards
    for p, txt in (("futures", futu), ("spot", spot)):
        assert "20x" not in txt, f"{p}: không fix cứng đòn bẩy 20x trong prompt"
        assert "4.5%" not in txt, f"{p}: ngưỡng lọc 4.5% thuộc về Python sau khi LLM trả plan, không nhét vào prompt"
        assert "isolated" not in txt.lower(), f"{p}: không nhét cấu hình margin vào prompt"
    # Spot: fixed reversal wording (break downtrend structure, not "cấu trúc tăng") + balanced BUY vs NO_TRADE evaluation
    assert "phá lên được cấu trúc giảm" in spot
    assert "phá được cấu trúc tăng" not in spot
    assert "tiêu chuẩn khách quan ngang nhau" in spot


# ─── reviewer payload: frames + hard rules ──────────────────────────────────────────────
_PLAN = {"quyet_dinh": "LONG", "entry_thap": 99.0, "entry_cao": 101.0,
         "sl": 95.0, "tp1": 110.0, "tp2": 120.0, "muc_tieu_chot": "TP1"}


def test_reviewer_hard_rule_is_the_geometry_audit_not_c1():
    payload = analyze._plan_reviewer_payload("futures", "BTCUSDT", "packet", _PLAN)
    ids = [rule["id"] for rule in payload["hard_rules"]]
    assert ids == ["invalid_level_geometry"]
    assert "trend_conflict" not in ids, "C1 must not be re-enforced by the reviewer"


def test_reviewer_uses_the_futures_frames():
    payload = analyze._plan_reviewer_payload("futures", "BTCUSDT", "packet", _PLAN)
    assert payload["state"]["timeframe_roles"] == (
        "Futures: bối cảnh 4H, cấu trúc 1H, trigger 15m.")


def test_reviewer_uses_the_default_spot_frames():
    payload = analyze._plan_reviewer_payload("spot", "BTCUSDT", "packet", _PLAN)
    assert payload["state"]["timeframe_roles"] == (
        "Spot: bối cảnh 1D, cấu trúc 4H, trigger 1H.")


def test_reviewer_follows_the_short_spot_agent_frames():
    """A «Ngắn hạn» spot agent analyses 4H/1H/15m — the reviewer must not look for 1D."""
    payload = analyze._plan_reviewer_payload(
        "spot", "BTCUSDT", "packet", _PLAN, roles=("15m", "1H", "4H"))

    assert payload["state"]["timeframe_roles"] == (
        "Spot: bối cảnh 4H, cấu trúc 1H, trigger 15m.")
    instructions = {key: q["instructions"] for key, q in payload["questions"].items()}
    assert "4H → 1H" in instructions["direction_supported"]
    assert "15m" in instructions["trigger_confirmed"]
    assert "1D" not in instructions["direction_supported"]
    assert "1D" not in instructions["trigger_confirmed"]
    # No unrendered placeholders leak into the request.
    for text in instructions.values():
        assert "{context}" not in text and "{structure}" not in text and "{trigger}" not in text


def test_reviewer_keeps_five_scored_questions():
    payload = analyze._plan_reviewer_payload("futures", "BTCUSDT", "packet", _PLAN)
    assert set(payload["questions"]) == {
        "direction_supported", "trigger_confirmed", "entry_retested",
        "claims_match_packet", "sl_tp_match_structure"}


def test_reviewer_wrapper_accepts_roles():
    """The public helper must forward `roles` so the auto-scan call site can pass its own set."""
    import inspect
    for fn in (analyze._plan_reviewer_payload, analyze._openrouter_review_plan,
               analyze._review_plan_if_enabled):
        assert "roles" in inspect.signature(fn).parameters


# ─── validator: a null tp2 with a justification is valid ────────────────────────────────
def test_validator_accepts_null_tp2_with_a_justification_and_tp1_exit():
    plan = {"quyet_dinh": "LONG", "entry_thap": 99.0, "entry_cao": 101.0,
            "sl": 95.0, "tp1": 110.0, "tp2": None, "muc_tieu_chot": "TP1",
            "bang_chung": {"entry": "entry", "sl": "swing 1H", "tp1": "cản đầu",
                           "tp2": "cản 112 chặn ngay sau tp1"}}
    assert validate_plan(plan, {}) == []


def test_validator_still_refuses_tp2_exit_without_a_tp2_price():
    plan = {"quyet_dinh": "LONG", "entry_thap": 99.0, "entry_cao": 101.0,
            "sl": 95.0, "tp1": 110.0, "tp2": None, "muc_tieu_chot": "TP2",
            "bang_chung": {"entry": "entry", "sl": "swing 1H", "tp1": "cản đầu",
                           "tp2": "không có"}}
    errors = validate_plan(plan, {})
    assert errors and "TP2" in errors[0]
