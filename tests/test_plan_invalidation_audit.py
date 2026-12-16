"""E1 audit table — every refusal must leave a queryable row, never just a text line.

The text `[SCAN_SKIP] … (E1)` in `auto_scan_logs.reason` is enough to debug one incident, but not
enough to JUDGE the rule later ("did the market keep going the plan's way after we skipped?").
`plan_invalidation_skips` stores the numbers the decision actually used.
"""

from __future__ import annotations

import sqlite3

import pytest

from core import analyze
from trading import autoscan


@pytest.fixture
def db(monkeypatch, tmp_path):
    """Point EVERY module that holds a `DB_PATH` binding at a fresh file, then build the schema."""
    path = str(tmp_path / "e1_audit.db")
    from core import analyze_config, analyze_store

    for mod in (analyze, analyze_store, analyze_config):
        monkeypatch.setattr(mod, "DB_PATH", path, raising=False)
    monkeypatch.setattr(analyze_store, "_auto_scan_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze_store.init_auto_scan_db()
    return path


def _rows(path):
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM plan_invalidation_skips ORDER BY id")]


def test_the_table_exists_after_init(db):
    with sqlite3.connect(db) as conn:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "plan_invalidation_skips" in names


def test_the_incident_row_carries_every_number_the_decision_used(db, monkeypatch):
    """Plan 41: SHORT, entry 43,490-43,520, model SL 44,000, live tick 44,542."""
    monkeypatch.setattr(analyze, "DB_PATH", db)
    from core import analyze_store
    monkeypatch.setattr(analyze_store, "DB_PATH", db)

    autoscan.record_plan_invalidation_skip(
        5920124635, 5920124635, "BTCUSDT", "futures", "SHORT",
        live_price=44542.0,
        plan={"entry_thap": 43490, "entry_cao": 43520,
              "sl_original": 44000.0, "sl": 46640.0,
              "tp1": 42245.0, "tp2": 41310.0},
        scan_slot="2026-12-05T17:15:00+00:00",
        plan_created_at="2026-12-05T17:24:15+00:00",
        reason="[SCAN_SKIP] BTCUSDT SHORT giá 44542 đã vượt SL gốc 44000 → bỏ slot (E1)",
    )

    rows = _rows(db)
    assert len(rows) == 1
    r = rows[0]
    assert r["symbol"] == "BTCUSDT"
    assert r["mode"] == "futures"
    assert r["direction"] == "SHORT"
    assert r["live_price"] == pytest.approx(44542.0)
    assert r["sl_original"] == pytest.approx(44000.0)
    assert r["sl_final"] == pytest.approx(46640.0)
    assert r["entry_low"] == pytest.approx(43490.0)
    assert r["entry_high"] == pytest.approx(43520.0)
    assert r["entry_mid"] == pytest.approx(43505.0)
    assert r["tp1"] == pytest.approx(42245.0)
    assert r["tp2"] == pytest.approx(41310.0)
    # how far past the invalidation level the market already was
    assert r["distance_pct"] == pytest.approx((44542.0 - 44000.0) / 44000.0 * 100, abs=1e-6)
    assert r["scan_slot"] == "2026-12-05T17:15:00+00:00"
    assert r["plan_created_at"] == "2026-12-05T17:24:15+00:00"
    assert "E1" in r["reason"]


def test_it_falls_back_to_the_buffered_stop_when_original_is_missing(db, monkeypatch):
    monkeypatch.setattr(analyze, "DB_PATH", db)
    from core import analyze_store
    monkeypatch.setattr(analyze_store, "DB_PATH", db)
    autoscan.record_plan_invalidation_skip(
        1, 1, "ETHUSDT", "spot", "LONG",
        live_price=1600.0,
        plan={"sl": 1700.0, "entry_thap": 1710, "entry_cao": 1720})
    r = _rows(db)[0]
    # `sl_original` falls back to whatever stop the plan carries…
    assert r["sl_original"] == pytest.approx(1700.0)
    # …and `sl_final` records the same field only when the plan really had a distinct buffered stop.
    assert r["sl_final"] == pytest.approx(1700.0)


def test_garbage_numbers_become_null_instead_of_crashing(db, monkeypatch):
    monkeypatch.setattr(analyze, "DB_PATH", db)
    from core import analyze_store
    monkeypatch.setattr(analyze_store, "DB_PATH", db)
    autoscan.record_plan_invalidation_skip(
        1, 1, "BTCUSDT", "futures", "short",
        live_price="not-a-number", plan={"sl_original": None, "entry_thap": "x"})
    r = _rows(db)[0]
    assert r["live_price"] is None
    assert r["sl_original"] is None
    assert r["entry_mid"] is None
    assert r["distance_pct"] is None
    assert r["direction"] == "SHORT"          # normalised


def test_an_audit_failure_never_breaks_the_skip(db, monkeypatch):
    """A broken DB must not turn a safe skip into a crash."""
    monkeypatch.setattr(analyze, "DB_PATH", "/nonexistent-dir/x.db")
    from core import analyze_store
    monkeypatch.setattr(analyze_store, "DB_PATH", "/nonexistent-dir/x.db")
    autoscan.record_plan_invalidation_skip(
        1, 1, "BTCUSDT", "futures", "SHORT", live_price=1.0, plan={"sl_original": 2.0})
    # no exception raised = pass


def test_both_scan_paths_write_the_audit_row():
    import inspect

    src = inspect.getsource(analyze)
    assert src.count("record_plan_invalidation_skip,") >= 2, (
        "E1 must persist in BOTH the spot and the futures pipeline")
