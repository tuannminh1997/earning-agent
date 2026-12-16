import asyncio
from datetime import datetime, timezone

import pytest

from core import analyze
from storage import evaluation_store
from trading.plan_validator import validate_plan


def _decision_response(scores, model=analyze.PLAN_REVIEWER_MODEL):
    return {
        "model": model,
        "answers": {
            key: {"type": "score", "score": value}
            for key, value in zip(analyze._PLAN_REVIEW_QUESTIONS, scores)
        },
    }


def test_reviewer_payload_uses_exact_model_and_five_scored_questions():
    payload = analyze._plan_reviewer_payload("spot", "BTCUSDT", "closed candles", {"quyet_dinh": "BUY"})

    assert payload["model"] == "openai/gpt-6-luna-decisions"
    assert set(payload["questions"]) == {
        "direction_supported", "trigger_confirmed", "entry_retested",
        "claims_match_packet", "sl_tp_match_structure",
    }
    assert all(question["type"] == "score" for question in payload["questions"].values())
    assert all(len(question["criteria"]) == 10 for question in payload["questions"].values())
    assert payload["state"]["timeframe_roles"].startswith("Spot:")


def test_reviewer_scores_sum_to_25_pass(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return _decision_response([5, 5, 5, 5, 5])

    captured = {}
    real_post = analyze.requests.post

    def fake_post(url, **kwargs):
        if "openrouter.ai" not in str(url):
            return real_post(url, **kwargs)
        captured["url"] = url
        captured.update(kwargs)
        return Response()

    monkeypatch.setattr(analyze.requests, "post", fake_post)
    monkeypatch.setattr(analyze, "OPENROUTER_API_KEY", "test-key")
    result = analyze._openrouter_review_plan("futures", "BTCUSDT", "packet", {"quyet_dinh": "LONG"})

    assert result["total"] == 25
    assert result["passed"] is True
    assert captured["url"] == "https://openrouter.ai/api/alpha/decisions"
    assert captured["json"]["model"] == "openai/gpt-6-luna-decisions"
    assert captured["json"]["state"]["market_packet"] == "packet"


def test_low_entry_retest_score_can_be_offset_by_total(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return _decision_response([10, 10, 1, 10, 10])

    real_post = analyze.requests.post

    def _post(url, *args, **kwargs):
        if "openrouter.ai" not in str(url):
            return real_post(url, *args, **kwargs)
        return Response()

    monkeypatch.setattr(analyze.requests, "post", _post)
    monkeypatch.setattr(analyze, "OPENROUTER_API_KEY", "test-key")
    result = analyze._openrouter_review_plan("spot", "BTCUSDT", "packet", {"quyet_dinh": "BUY"})

    assert result["total"] == 41
    assert result["passed"] is True


def test_reviewer_rejects_total_below_threshold(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return _decision_response([10, 5, 1, 1, 1])

    real_post = analyze.requests.post

    def _post(url, *args, **kwargs):
        if "openrouter.ai" not in str(url):
            return real_post(url, *args, **kwargs)
        return Response()

    monkeypatch.setattr(analyze.requests, "post", _post)
    monkeypatch.setattr(analyze, "OPENROUTER_API_KEY", "test-key")
    result = analyze._openrouter_review_plan("spot", "BTCUSDT", "packet", {"quyet_dinh": "BUY"})

    assert result["total"] == 18
    assert result["passed"] is False


def test_reviewer_enabled_fails_closed_on_api_error(monkeypatch):
    monkeypatch.setattr(analyze, "PLAN_REVIEWER_ENABLED", True)

    def fail(*args, **kwargs):
        raise TimeoutError("review timeout")

    monkeypatch.setattr(analyze, "_openrouter_review_plan", fail)
    result = asyncio.run(analyze._review_plan_if_enabled("futures", "BTCUSDT", "packet", {}))

    assert result["enabled"] is True
    assert result["passed"] is False
    assert result["failed_closed"] is True


def test_rejected_scores_still_save_plan_entry_sl_tp(monkeypatch, tmp_path):
    from storage import evaluation_store
    import sqlite3

    monkeypatch.setattr(evaluation_store, "DB_PATH", str(tmp_path / "eval.db"))
    monkeypatch.setattr(evaluation_store, "EVALUATION_ENABLED", True)

    evaluation_store.save_evaluation_case(
        user_id=9, chat_id=9, source="autoscan", symbol="BTCUSDT", mode="futures",
        final_result="SHORT", planner_direction="SHORT", planner_status="TRADE",
        entry_low=100.0, entry_high=101.0, sl=95.0, tp1=110.0, tp2=115.0,
    )

    with sqlite3.connect(evaluation_store.DB_PATH) as conn:
        row = conn.execute(
            "SELECT planner_direction, entry_low, entry_high, sl, tp1, tp2 "
            "FROM evaluation_cases ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row == ("SHORT", 100.0, 101.0, 95.0, 110.0, 115.0)


def test_reviewer_disabled_skips_api(monkeypatch):
    monkeypatch.setattr(analyze, "PLAN_REVIEWER_ENABLED", False)
    monkeypatch.setattr(analyze, "_openrouter_review_plan", lambda *args: pytest.fail("must not call reviewer"))
    result = asyncio.run(analyze._review_plan_if_enabled("spot", "BTCUSDT", "packet", {}))

    # C2: the verdict is "OFF" (the reviewer never ran) so the ledger column stays honest.
    assert result == {"enabled": False, "passed": True, "scores": {}, "total": None,
                      "verdict": "OFF", "reason": ""}


def test_structure_validator_accepts_spot_buy_plan():
    plan = {
        "quyet_dinh": "BUY", "entry_thap": 98, "entry_cao": 100,
        "sl": 90, "tp1": 110, "tp2": 120,
    }
    assert validate_plan(plan, {}) == []


def test_evaluation_created_at_can_carry_reviewer_timestamp(monkeypatch, tmp_path):
    monkeypatch.setattr(evaluation_store, "DB_PATH", str(tmp_path / "eval.db"))
    monkeypatch.setattr(evaluation_store, "EVALUATION_ENABLED", True)
    evaluation_store.init_evaluation_db()
    stamp = datetime(2026, 11, 5, 8, 16, tzinfo=timezone.utc)

    evaluation_store.save_evaluation_case(
        user_id=9, chat_id=9, source="autoscan", symbol="BTCUSDT",
        mode="futures", final_result="NO_TRADE", created_at=stamp,
    )

    import sqlite3
    with sqlite3.connect(evaluation_store.DB_PATH) as conn:
        created_at = conn.execute(
            "SELECT created_at FROM evaluation_cases ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
    assert created_at == stamp.isoformat()
