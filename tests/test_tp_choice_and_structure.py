"""The model's own exit choice (`muc_tieu_chot`), the derived tp1_share, and the new
swing-structure packet block.

Why these exist:
  * The per-user "Tỷ trọng TP1" slider was removed. Every plan now closes 100 % of the position
    at ONE level, chosen by the model: `muc_tieu_chot` = "TP1" or "TP2".
    `tp_labels.plan_tp1_share` maps that choice onto the stored `tp1_share` column (1.0 / 0.0),
    so the executor, ledger, Telegram builders and Mini App labels keep working unchanged.
  * The packet used to print 3–6 hour rolling extremes (`hh_15m_12/24`, `ll_15m_12/24`), the
    nearest numbers on screen — a model anchors on them for TP/SL. They are gone, and a new
    `== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ ==` block prints confirmed swings plus the nearest
    unbroken boundaries above/below price.
"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from core import analyze
from core.tp_labels import plan_tp1_share
from trading import plan_validator


# ─── plan_tp1_share ──────────────────────────────────────────────────────────────────────
def test_tp1_choice_takes_the_whole_position():
    assert plan_tp1_share({"tp2": 110.0, "muc_tieu_chot": "TP1"}) == 1.0


def test_tp2_choice_takes_the_whole_position():
    assert plan_tp1_share({"tp2": 110.0, "muc_tieu_chot": "TP2"}) == 0.0


def test_tp2_choice_is_case_and_space_insensitive():
    assert plan_tp1_share({"tp2": 110.0, "muc_tieu_chot": "  tp2 "}) == 0.0


def test_no_tp2_always_closes_at_tp1():
    assert plan_tp1_share({"tp2": None, "muc_tieu_chot": "TP2"}) == 1.0
    assert plan_tp1_share({"muc_tieu_chot": "TP2"}) == 1.0
    assert plan_tp1_share({"tp2": 0}) == 1.0


def test_missing_or_unknown_choice_falls_back_to_tp1():
    assert plan_tp1_share({}) == 1.0
    assert plan_tp1_share({"tp2": 110.0}) == 1.0
    assert plan_tp1_share({"tp2": 110.0, "muc_tieu_chot": "garbage"}) == 1.0
    assert plan_tp1_share(None) == 1.0


# ─── validate_plan ──────────────────────────────────────────────────────────────────────
_BASE_LONG = {"quyet_dinh": "LONG", "entry_thap": 99.0, "entry_cao": 101.0,
              "sl": 95.0, "tp1": 110.0, "tp2": 120.0}


def test_a_valid_tp_choice_passes():
    assert plan_validator.validate_plan({**_BASE_LONG, "muc_tieu_chot": "TP2"}, {}) == []
    assert plan_validator.validate_plan({**_BASE_LONG, "muc_tieu_chot": "TP1"}, {}) == []


def test_a_missing_choice_is_accepted_for_backwards_compatibility():
    assert plan_validator.validate_plan(dict(_BASE_LONG), {}) == []


def test_an_explicit_wrong_choice_is_refused():
    errors = plan_validator.validate_plan({**_BASE_LONG, "muc_tieu_chot": "TP3"}, {})
    assert errors and "muc_tieu_chot" in errors[0]


def test_tp2_choice_without_a_tp2_price_is_refused():
    plan = {**_BASE_LONG, "tp2": None, "muc_tieu_chot": "TP2"}
    errors = plan_validator.validate_plan(plan, {})
    assert errors and "TP2" in errors[0]


# ─── the packet spec / structure block ──────────────────────────────────────────────────
def _zigzag(n: int = 80, base: float = 60000.0) -> pd.DataFrame:
    rows = []
    for i in range(n):
        mid = base + math.sin(i / 3.0) * 400.0
        rows.append({"open": mid, "high": mid + 150.0, "low": mid - 150.0, "close": mid})
    return pd.DataFrame(rows)


def test_the_rolling_short_extremes_are_gone_from_the_spec():
    keys = {key for key, _label, _n in analyze.FUTURES_HH_LL_SPEC}
    for gone in ("hh_15m_12", "ll_15m_12", "hh_15m_24", "ll_15m_24"):
        assert gone not in keys, gone
    # A wide boundary on the context frame is in, so the model has room-scale levels too.
    assert "hh_4h_18" in keys and "ll_4h_18" in keys


def test_structure_block_prints_confirmed_swings_and_nearest_boundaries():
    df = _zigzag()
    facts: dict = {}
    block = analyze.structure_swing_block({"4H": df, "1H": df}, 60000.0, 300.0, facts)

    assert "CẤU TRÚC SWING" in block
    assert "swing highs" in block and "swing lows" in block
    assert any(k.startswith("swing_high_") for k in facts)
    assert any(k.startswith("swing_low_") for k in facts)
    # At least one unbroken boundary exists on each side of 60,000 in a sine series.
    assert "resistance_above_1" in facts
    assert "support_below_1" in facts
    # Same-price pivot across 4H and 1H is deduplicated and keeps the higher-timeframe [4H] tag.
    assert "[4H]" in block
    assert len({facts[k] for k in facts if k.startswith("resistance_above_")}) == sum(
        1 for k in facts if k.startswith("resistance_above_")
    )
    assert len({facts[k] for k in facts if k.startswith("support_below_")}) == sum(
        1 for k in facts if k.startswith("support_below_")
    )
    # 6-hour rolling box (`recent6_*`) and broken-pivot clutter (`swept_above_*` / `reclaimed_below_*`)
    # MUST NOT appear in the swing block (they pull TP/SL onto micro scalping levels next to Entry).
    assert "Biên 6 nến đóng mới nhất" not in block
    assert not any(k.startswith(("recent6_", "swept_above_", "reclaimed_below_")) for k in facts)
    assert "không phải khuyến nghị" not in block  # never a recommendation
    assert "[%" in block or "[+" in block  # distances are printed


def test_a_live_candle_cannot_move_a_printed_swing():
    df = _zigzag()
    moved = df.copy()
    moved.loc[moved.index[-1], ["high", "low", "close"]] = [999999.0, 1.0, 500000.0]

    facts_a: dict = {}
    facts_b: dict = {}
    a = analyze.structure_swing_block({"4H": df, "1H": df}, 60000.0, None, facts_a)
    b = analyze.structure_swing_block({"4H": moved, "1H": moved}, 60000.0, None, facts_b)
    assert a == b, "only closed candles may define structure"
    assert facts_a == facts_b


def test_no_price_means_no_structure_block():
    assert analyze.structure_swing_block({"4H": _zigzag()}, None, None, {}) == ""


# ─── the prompts carry the new rules ────────────────────────────────────────────────────
@pytest.mark.parametrize("path", [
    "prompts/analyze_system_prompt_futures.txt",
    "prompts/analyze_system_prompt_spot.txt",
])
def test_both_prompts_require_a_single_exit_choice_and_the_structure_block(path):
    text = open(path, encoding="utf-8").read()
    assert "muc_tieu_chot" in text
    assert "CẤU TRÚC SWING" in text
    assert "MỨC VÔ HIỆU CẤU TRÚC" in text
    assert "CHƯỚNG NGẠI VẬT" in text
    for gone in ("hh_15m_12", "ll_15m_12", "hh_15m_24", "ll_15m_24"):
        assert gone not in text, f"{path}: còn key đã xóa {gone}"
