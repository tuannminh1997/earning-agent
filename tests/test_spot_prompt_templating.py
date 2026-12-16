"""Mode-aware SPOT system prompt — one templated file, frames rendered per role set.

`prompts/analyze_system_prompt_spot.txt` names the frames of the CURRENT role set through the
placeholders `{context_frame}` / `{structure_frame}` / `{trigger_frame}`; `load_system_prompt`
fills them in from `roles` (trigger, structure, context):

    default (1H, 4H, 1D)   → context 1D, structure 4H, trigger 1H
    short   (15m, 1H, 4H)  → context 4H, structure 1H, trigger 15m
    long    (1D, 1W, 1M)   → context 1M, structure 1W, trigger 1D   (SPOT_LONG_ROLES)

Only the frame names change between modes — every other sentence stays byte-identical to the
pre-change prompt (golden sha256 of the default render + a normalized diff across the three sets).
"""

import asyncio
import hashlib
import inspect
import re

import pandas as pd
import pytest

from core import analyze
from core import analyze_analysis as aa
from core.analyze_config import SPOT_LONG_ROLES
from core.analyze_prompts import SPOT_PROMPT_PLACEHOLDERS

PROMPT_PATH = "prompts/analyze_system_prompt_spot.txt"

# sha256 of the frame-name-hardcoded prompt this change template-ized: rendering the DEFAULT role
# set (roles=None) must return exactly that text, byte for byte.
PRE_CHANGE_DEFAULT_SHA256 = "5c318ecc79264d99d771e6c3bbc3aa41f4a890666ace1ab9a567026473e01f04"
PRE_CHANGE_LINE_COUNT = 116

CASES = [
    # (label, roles, expected placeholder values, must appear, must be absent)
    ("default", None,
     {"context_frame": "1D", "structure_frame": "4H", "trigger_frame": "1H"},
     ("1D", "4H", "1H"), ("1W", "1M")),
    ("short", ("15m", "1H", "4H"),
     {"context_frame": "4H", "structure_frame": "1H", "trigger_frame": "15m"},
     ("4H", "1H", "15m"), ("1D", "1W", "1M")),
    ("long", SPOT_LONG_ROLES,
     {"context_frame": "1M", "structure_frame": "1W", "trigger_frame": "1D"},
     ("1M", "1W", "1D"), ("4H", "1H")),
]


def _rendered(roles):
    return analyze.load_system_prompt("spot", roles)


def _normalized(text: str, values: dict[str, str]) -> str:
    """Replace each rendered frame name with its role token, longest first (no partial names).

    The `MỨC THAM CHIẾU` definition line is skipped: it is the Futures wording word for word (its
    `hh_15m_48` example is a literal, not the current mode's trigger frame).
    """
    kept = [line for line in text.splitlines() if not line.startswith("- MỨC THAM CHIẾU:")]
    body = "\n".join(kept)
    for token, value in sorted(values.items(), key=lambda kv: len(kv[1]), reverse=True):
        body = body.replace(value, "{" + token + "}")
    return body


# ─── the template itself ─────────────────────────────────────────────────────


def test_spot_prompt_file_is_a_template_without_hardcoded_frames():
    raw = open(PROMPT_PATH, encoding="utf-8").read()
    for name in SPOT_PROMPT_PLACEHOLDERS:
        assert "{" + name + "}" in raw, name
    assert SPOT_PROMPT_PLACEHOLDERS == ("context_frame", "structure_frame", "trigger_frame")
    # No frame name is hardcoded any more: every mention is a placeholder.
    for hardcoded in ("1D", "4H", "1H", "1W", "1M"):
        assert hardcoded not in raw, hardcoded


def test_spot_prompt_frame_values_exposes_the_role_mapping():
    assert analyze.spot_prompt_frame_values(None) == {
        "context_frame": "1D", "structure_frame": "4H", "trigger_frame": "1H"}
    assert analyze.spot_prompt_frame_values(("15m", "1H", "4H")) == {
        "context_frame": "4H", "structure_frame": "1H", "trigger_frame": "15m"}
    assert analyze.spot_prompt_frame_values(SPOT_LONG_ROLES) == {
        "context_frame": "1M", "structure_frame": "1W", "trigger_frame": "1D"}
    # Loading the prompt renders exactly those values.
    for roles in (None, ("15m", "1H", "4H"), SPOT_LONG_ROLES):
        text = _rendered(roles)
        for name, value in analyze.spot_prompt_frame_values(roles).items():
            assert "{" + name + "}" not in text
            assert value in text


# ─── rendering the right frames per role set ─────────────────────────────────


@pytest.mark.parametrize("label,roles,values,present,absent", CASES)
def test_prompt_renders_the_frames_of_the_current_mode(label, roles, values, present, absent):
    text = _rendered(roles)
    context, structure, trigger = values["context_frame"], values["structure_frame"], values["trigger_frame"]

    # The sentence that names the three frames of the packet.
    assert (
        f"Packet có ba khung {context}, {structure}, {trigger} của Binance Spot: "
        f"{context} là bối cảnh lớn, {structure} là cấu trúc, {trigger} là trigger."
    ) in text
    # The role definitions.
    assert f"- {context} chỉ là bối cảnh lớn:" in text
    assert f"- {structure} là khung quyết định cấu trúc:" in text
    assert f"- {trigger} là khung trigger:" in text
    assert f"{trigger} không tự lật cấu trúc {context}/{structure}." in text
    # The REGIME_CONTEXT window sentence and the step order.
    assert f"Cửa sổ tối đa là {context}=6 nến đóng, {structure}=12, {trigger}=24;" in text
    assert f"theo thứ bậc {context} → {structure} → {trigger}," in text
    assert f"BƯỚC 2 — DÙNG {structure} KIỂM TRA CẤU TRÚC VÀ VÙNG GIAO DỊCH" in text
    assert f"BƯỚC 3 — DÙNG {trigger} XÁC ĐỊNH TRIGGER" in text
    # The output schema names the trigger frame too.
    assert f'"kich_hoat": "trigger đã xảy ra trên nến {trigger} đóng' in text
    assert f"({context}, {structure}, trigger {trigger}, phản biện" in text

    for name in present:
        assert name in text, (label, name)
    for name in absent:
        assert name not in text, (label, name)


def test_default_render_is_byte_identical_to_the_pre_change_prompt():
    text = _rendered(None)
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == PRE_CHANGE_DEFAULT_SHA256
    assert len(text.splitlines()) == PRE_CHANGE_LINE_COUNT


def test_only_frame_names_change_between_modes():
    """Diff the long-mode render against the pre-change (default) text: frame names only."""
    default = _rendered(None)
    long_text = _rendered(SPOT_LONG_ROLES)
    short_text = _rendered(("15m", "1H", "4H"))
    assert long_text != default

    default_norm = _normalized(default, {"context_frame": "1D", "structure_frame": "4H", "trigger_frame": "1H"})
    long_norm = _normalized(long_text, {"context_frame": "1M", "structure_frame": "1W", "trigger_frame": "1D"})
    short_norm = _normalized(short_text, {"context_frame": "4H", "structure_frame": "1H", "trigger_frame": "15m"})
    assert long_norm == default_norm
    assert short_norm == default_norm
    assert "{" + "context_frame" + "}" in default_norm     # sanity: normalization is on


def test_futures_prompt_is_untouched_by_the_templating():
    futures = analyze.load_system_prompt("futures")
    assert futures == open("prompts/analyze_system_prompt_futures.txt", encoding="utf-8").read().strip()
    for name in SPOT_PROMPT_PLACEHOLDERS:
        assert "{" + name + "}" not in futures


# ─── what the Predictions follow-up will need ────────────────────────────────


def _sample_df(n=300):
    idx = pd.date_range("2020-01-01", periods=n, freq="h", tz="UTC")
    rows = []
    for i, ts in enumerate(idx):
        o = 60000.0 + i * 2.0
        rows.append({"timestamp": ts, "open": o, "high": o + 60.0, "low": o - 60.0,
                     "close": o + 10.0, "volume": 100.0 + (i % 5),
                     "close_time": ts + pd.Timedelta(hours=1), "quote_volume": 1000.0,
                     "count": 10, "taker_buy_volume": 55.0,
                     "taker_buy_quote_volume": 550.0, "ignore": 0})
    return pd.DataFrame(rows)


@pytest.mark.parametrize("roles,labels,expected_core", [
    (None, ("1D", "4H", "1H"), "1D là bối cảnh lớn, 4H là cấu trúc, 1H là trigger"),
    (SPOT_LONG_ROLES, ("1D", "1W", "1M"), "1M là bối cảnh lớn, 1W là cấu trúc, 1D là trigger"),
])
def test_analysis_context_builds_the_prompt_for_the_requested_horizon(monkeypatch, roles, labels, expected_core):
    dfs = {label: analyze.add_indicators_futures(_sample_df()) for label in labels}

    async def fake_collect(symbol, mode, roles=None, frames=None):
        return dfs

    monkeypatch.setattr(aa, "collect_timeframe_data", fake_collect)
    monkeypatch.setattr(aa, "_fetch_daily_weekly_levels", lambda symbol: {})
    monkeypatch.setattr(aa, "get_current_price_str",
                        lambda symbol, market="futures": ("Giá hiện tại: 60,000.00 USDT", 60000.0))
    monkeypatch.setattr(aa, "fetch_orderbook_snapshot", lambda symbol, market="futures": None)
    monkeypatch.setattr(aa, "summarize_orderbook", lambda snapshot, price=None: "")

    ctx = asyncio.run(aa.prepare_analysis_context("BTCUSDT", "spot", roles=roles))

    assert expected_core in ctx["system_prompt"]
    assert f"({labels[2]} =)" not in ctx["system_prompt"]  # no stray placeholder syntax
    for name in SPOT_PROMPT_PLACEHOLDERS:
        assert "{" + name + "}" not in ctx["system_prompt"]
    # The packet behind it lists the same frame set, LARGE → SMALL.
    featured = [line.split(" chỉ báo", 1)[0]
                for line in ctx["user_prompt"].splitlines() if "chỉ báo trên nến đóng t0" in line]
    assert featured == analyze.frames_large_to_small(labels)


def test_load_system_prompt_is_all_the_predictions_follow_up_needs():
    """Predictions only has to pass `roles`: the prompt is already mode-aware and the mapping
    (`spot_prompt_frame_values`) is public, so both horizons render without new plumbing.

    The horizon → frame/role mapping itself lives in `core.agent_mode`
    (`predict_analysis_frames` / `predict_analysis_roles`), shared with the Spot agent modes.
    """
    params = inspect.signature(analyze.load_system_prompt).parameters
    assert list(params) == ["mode", "roles"]
    assert callable(analyze.spot_prompt_frame_values)
    # Predictions runs the analysis WITHOUT the reviewer pass: the flow never calls it.
    source = inspect.getsource(aa.predict_chat_analysis)
    assert "_review_plan_if_enabled" not in source
    assert "predict_analysis_roles(" in source and "predict_analysis_frames(" in source
