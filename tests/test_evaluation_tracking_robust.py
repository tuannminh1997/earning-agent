import sqlite3
from datetime import datetime, timedelta, timezone

from storage import evaluation_store as es


def test_corrupt_timestamp_does_not_abort_other_cases(monkeypatch, tmp_path):
    db = str(tmp_path / "eval_tracking.db")
    monkeypatch.setattr(es, "DB_PATH", db)
    monkeypatch.setattr(es, "EVALUATION_ENABLED", True)
    es.init_evaluation_db()
    now = datetime.now(timezone.utc)
    valid_created = now - timedelta(hours=1)
    with sqlite3.connect(db) as conn:
        for created, symbol in (("9999-99-99T99:99:99+00:00", "BTCUSDT"),
                                (valid_created.isoformat(), "ETHUSDT")):
            conn.execute(
                "INSERT INTO evaluation_cases"
                "(created_at,user_id,chat_id,source,symbol,mode,pipeline_phase,"
                "final_result,current_price,planner_direction,tracking_status,"
                "expires_at,entry_deadline,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (created, 7, 7, "test", symbol, "futures", "planner",
                 "NO_TRADE", 100.0, "NO_TRADE", "OPEN",
                 (now + timedelta(days=1)).isoformat(),
                 (now + timedelta(days=1)).isoformat(), now.isoformat()),
            )
        conn.commit()
    candle_open = now - timedelta(minutes=30)
    monkeypatch.setattr(
        es, "_fetch_klines",
        lambda *args, **kwargs: [[
            int(candle_open.timestamp() * 1000), "100", "110", "90", "105", "0",
            int((candle_open + timedelta(minutes=15)).timestamp() * 1000),
        ]],
    )

    result = es.update_evaluation_tracking()

    assert result["checked"] == 2
    assert result["updated"] == 1
    with sqlite3.connect(db) as conn:
        rows = dict(conn.execute(
            "SELECT symbol, tracking_status FROM evaluation_cases").fetchall())
    assert rows["ETHUSDT"] == "OPEN"
    assert rows["BTCUSDT"] == "OPEN"
