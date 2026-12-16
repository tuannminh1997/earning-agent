import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "migrate_agent_state", ROOT / "ops" / "migrate_agent_state.py"
)
migrator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrator)


def _db(tmp_path, with_agent_column=True):
    path = str(tmp_path / "migrate.db")
    conn = sqlite3.connect(path)
    agent_col = "agent TEXT," if with_agent_column else ""
    conn.execute(
        "CREATE TABLE auto_scan_signals ("
        "id INTEGER PRIMARY KEY, user_id INTEGER, mode TEXT, symbol TEXT, "
        f"{agent_col} intent_status TEXT, order_status TEXT)"
    )
    conn.execute(
        "CREATE TABLE miniapp_agent_settings ("
        "user_id INTEGER, market TEXT, agent TEXT, symbol TEXT, "
        "PRIMARY KEY(user_id, market, agent))"
    )
    conn.commit()
    return path, conn


def test_migrate_backfills_unambiguous_agent_and_keeps_existing(tmp_path):
    path, conn = _db(tmp_path)
    conn.executemany(
        "INSERT INTO miniapp_agent_settings(user_id,market,agent,symbol) VALUES(?,?,?,?)",
        [(7, "futures", "ToTo", "BTCUSDT"), (7, "spot", "FiFi", "ETHUSDT")],
    )
    conn.executemany(
        "INSERT INTO auto_scan_signals"
        "(user_id,mode,symbol,agent,intent_status,order_status) VALUES(?,?,?,?,?,?)",
        [
            (7, "futures", "BTCUSDT", None, "placed", "placed"),
            (7, "futures", "SOLUSDT", None, "placed", "placed"),
            (7, "spot", "ETHUSDT", "FiFi", "protected", "placed"),
        ],
    )
    conn.commit()
    conn.close()

    report = migrator.migrate(path)

    assert report["backfilled"] == 1
    assert report["remaining_null"] == 1
    assert report["active_unbound"] == 1
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT symbol, agent FROM auto_scan_signals ORDER BY id").fetchall()
    conn.close()
    assert rows == [("BTCUSDT", "ToTo"), ("SOLUSDT", None), ("ETHUSDT", "FiFi")]


def test_migrate_adds_agent_column_and_converts_legacy_mode(tmp_path):
    path, conn = _db(tmp_path, with_agent_column=False)
    conn.execute(
        "INSERT INTO miniapp_agent_settings(user_id,market,agent,symbol) VALUES(8,'spot','FiFi','SHIBUSDT')"
    )
    conn.execute(
        "INSERT INTO auto_scan_signals(user_id,mode,symbol,intent_status,order_status) "
        "VALUES(8,'long','1000SHIBUSDT','placed','placed')"
    )
    conn.commit()
    conn.close()

    report = migrator.migrate(path)

    assert report["added_agent_column"] is True
    assert report["backfilled"] == 1
    conn = sqlite3.connect(path)
    row = conn.execute(
        "SELECT mode, symbol, agent FROM auto_scan_signals").fetchone()
    conn.close()
    assert row == ("spot", "SHIBUSDT", "FiFi")
