"""ISOLATED margin top-up: every entry path (recovery step3 + single-leg repair) + wallet check before scanning."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ANALYZE = (ROOT / "core/analyze.py").read_text(encoding="utf-8")


def test_topup_called_from_both_entry_and_repair_paths():
    # Standard path: recover_intent_ledger — "entry filled → ensure protection".
    recover = ANALYZE.split("# 3. Entry đã khớp")[1][:400]
    assert "_futures_topup_isolated_margin(user_id, keys, plan_id)" in recover
    # The single-leg repair branch (_repair_cancelled_futures_leg) calls it again too —
    # it is idempotent so it is always safe (it only tops up when something is missing).
    repair = ANALYZE.split("def _repair_cancelled_futures_leg")[1].split(
        "\ndef ")[0]
    assert "_futures_topup_isolated_margin(user_id, keys, plan_id)" in repair, \
        "repair leg đơn phải thử bơm vốn lại"
    assert "place_futures_single_protection" in repair


def test_balance_preflight_runs_before_planner_for_every_scan():
    """Before EVERY scan (both Futures and Spot) the wallet must be checked for the required capital
    (Futures C×K, Spot C) — called before spending an AI call."""
    body = ANALYZE.split("async def auto_scan_symbol_for_user")[1].split(
        "async def _auto_scan_futures")[0]
    pre = body.find("_autoscan_balance_preflight")
    planner_markers = ["prepare_analysis_context", "request_json_analysis",
                       "analyze_symbol("]
    assert pre != -1, "preflight phải chạy trong auto_scan_symbol_for_user"
    assert all(body.find(m) == -1 or pre < body.find(m) for m in planner_markers), \
        "preflight phải đứng TRƯỚC bước gọi AI"
    # Preflight inside: only futures multiplies K; spot capital=C; + subtract other agents' commitment.
    pre_body = ANALYZE.split("def _autoscan_balance_preflight")[1].split(
        "def _autoscan_balance_alert_key")[0]
    assert "required_balance_usdt(required_usdt, leverage, mode)" in pre_body
    assert "others_need" in pre_body
