import importlib
import os
import sqlite3

from datetime import datetime, timedelta, timezone

# The daily manual-analysis quota belongs to a Vietnamese user, so "today" must mean a Vietnam
# calendar day. date.today() would follow the container clock instead — on Railway that is UTC, so
# the quota silently rolled over at 06:00 VN and the user still saw yesterday's count all morning.
VN_TZ = timezone(timedelta(hours=7))


def vn_today() -> str:
    return datetime.now(VN_TZ).date().isoformat()


DB_PATH = os.getenv("DB_PATH", "bot.db")
def load_admin_ids() -> set[int]:
    raw_ids = os.getenv("ADMIN_USER_IDS", "")
    return {
        int(user_id.strip())
        for user_id in raw_ids.split(",")
        if user_id.strip().isdigit()
    }


ADMIN_USER_IDS = load_admin_ids()


DEFAULT_DAILY_LIMIT = 10


def ensure_whitelist_default_limit(conn: sqlite3.Connection) -> None:
    """Rebuild whitelist table if an old DB has daily_limit DEFAULT other than 10."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='whitelist'"
    ).fetchone()
    create_sql = row[0] if row else ""
    if "daily_limit INTEGER NOT NULL DEFAULT 10" in create_sql:
        return

    columns = {row[1] for row in conn.execute('PRAGMA table_info("whitelist")')}
    username_select = "COALESCE(username, '')" if "username" in columns else "''"
    conn.execute("ALTER TABLE whitelist RENAME TO whitelist_old")
    conn.execute(f"""
        CREATE TABLE whitelist (
            user_id INTEGER PRIMARY KEY,
            daily_limit INTEGER NOT NULL DEFAULT {DEFAULT_DAILY_LIMIT},
            used_today INTEGER NOT NULL DEFAULT 0,
            last_reset_date TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute(f"""
        INSERT INTO whitelist (user_id, daily_limit, used_today, last_reset_date, username)
        SELECT
            user_id,
            COALESCE(daily_limit, {DEFAULT_DAILY_LIMIT}),
            COALESCE(used_today, 0),
            COALESCE(last_reset_date, ''),
            {username_select}
        FROM whitelist_old
    """)
    conn.execute("DROP TABLE whitelist_old")


def _ensure_notification_preferences(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_notification_preferences (
            user_id INTEGER PRIMARY KEY,
            plan_notifications_enabled INTEGER NOT NULL DEFAULT 0
                CHECK (plan_notifications_enabled IN (0, 1)),
            updated_at TEXT NOT NULL DEFAULT ''
        )
    """)


def init_auth_db() -> None:
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS whitelist (
                user_id INTEGER PRIMARY KEY,
                daily_limit INTEGER NOT NULL DEFAULT {DEFAULT_DAILY_LIMIT},
                used_today INTEGER NOT NULL DEFAULT 0,
                last_reset_date TEXT NOT NULL DEFAULT ''
            )
        """)
        for col, definition in [
            ("daily_limit", f"INTEGER NOT NULL DEFAULT {DEFAULT_DAILY_LIMIT}"),
            ("used_today", "INTEGER NOT NULL DEFAULT 0"),
            ("last_reset_date", "TEXT NOT NULL DEFAULT ''"),
            ("username", "TEXT NOT NULL DEFAULT ''"),
        ]:
            try:
                conn.execute(f"ALTER TABLE whitelist ADD COLUMN {col} {definition}")
            except sqlite3.OperationalError:
                pass
        ensure_whitelist_default_limit(conn)
        _ensure_notification_preferences(conn)
        conn.commit()


def get_plan_notifications_enabled(user_id: int) -> bool:
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT plan_notifications_enabled FROM user_notification_preferences WHERE user_id=?",
                (int(user_id),),
            ).fetchone()
    except sqlite3.Error:
        # Settings is read-only; a first-run/legacy DB should not turn the
        # whole Mini App into a 500 just because this optional table is absent.
        return False
    return bool(row and row[0])


def set_plan_notifications_enabled(user_id: int, enabled: bool) -> None:
    stamp = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO user_notification_preferences
                   (user_id, plan_notifications_enabled, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   plan_notifications_enabled=excluded.plan_notifications_enabled,
                   updated_at=excluded.updated_at""",
            (int(user_id), 1 if enabled else 0, stamp),
        )
        conn.commit()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_USER_IDS


def add_whitelist_user(user_id: int, username: str = "") -> None:
    today = vn_today()
    with sqlite3.connect(DB_PATH) as conn:
        if username:
            conn.execute(
                """
                INSERT INTO whitelist (user_id, daily_limit, used_today, last_reset_date, username)
                VALUES (?, ?, 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
                """,
                (user_id, DEFAULT_DAILY_LIMIT, today, username),
            )
        else:
            conn.execute(
                """
                INSERT OR IGNORE INTO whitelist (user_id, daily_limit, used_today, last_reset_date)
                VALUES (?, ?, 0, ?)
                """,
                (user_id, DEFAULT_DAILY_LIMIT, today),
            )
        conn.commit()


def remove_whitelist_user(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "DELETE FROM whitelist WHERE user_id = ?",
            (user_id,),
        )
        try:
            conn.execute(
                "DELETE FROM user_notification_preferences WHERE user_id = ?",
                (user_id,),
            )
        except sqlite3.Error:
            pass
        conn.commit()
    # Removing access must also stop new scans for that user. Open filled plans
    # keep their TP/SL and REST reconciliation until they close.
    try:
        from core.analyze import disable_user_auto_scan
        disable_user_auto_scan(user_id)
    except Exception as exc:
        print(f"[AUTH] disable autoscan for removed user {user_id} failed: {exc}", flush=True)
    try:
        from core.analyze import reset_user_auto_scan_config
        reset_user_auto_scan_config(user_id)
    except Exception as exc:
        print(f"[AUTH] reset config for removed user {user_id} failed: {exc}", flush=True)
    existing_keys = None
    try:
        from credentials.key_store import get_api_keys
        existing_keys = get_api_keys(user_id)
    except Exception:
        existing_keys = None
    for module_name, func_name in (
        ("streams.futures_user_stream", "stop_futures_user_stream"),
        ("streams.spot_user_stream", "stop_spot_user_stream"),
    ):
        try:
            module = importlib.import_module(module_name)
            getattr(module, func_name)(user_id, existing_keys)
        except Exception:
            pass
    try:
        from credentials.key_store import delete_api_keys
        delete_api_keys(user_id)
    except Exception as exc:
        print(f"[AUTH] delete api keys for removed user {user_id} failed: {exc}", flush=True)


def is_user_whitelisted(user_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM whitelist WHERE user_id = ?",
            (user_id,),
        ).fetchone()

    return row is not None


def list_whitelist_users() -> list[dict]:
    """(user_id, username) rows for the Mini App admin table."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT user_id, username FROM whitelist ORDER BY user_id"
        ).fetchall()
    return [{"user_id": int(row[0]), "username": str(row[1] or "")} for row in rows]


def get_whitelist_username(user_id: int) -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT username FROM whitelist WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return str(row[0] or "") if row else ""


def get_user_usage(user_id: int) -> tuple[int, int]:
    """Return (daily_limit, used_today) after auto-resetting if the date has rolled over."""
    today = vn_today()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT daily_limit, used_today, last_reset_date FROM whitelist WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        if row is None:
            return DEFAULT_DAILY_LIMIT, 0

        daily_limit, used_today, last_reset_date = row

        if last_reset_date != today:
            conn.execute(
                "UPDATE whitelist SET used_today = 0, last_reset_date = ? WHERE user_id = ?",
                (today, user_id),
            )
            conn.commit()
            return daily_limit, 0

        return daily_limit, used_today
