"""Store the user's API key — ONE SHARED key for futures and spot, Fernet-encrypted before writing to DB.

Binance: 1 API key can trade both Spot and Futures (same account). So the key is
stored per user, NOT split by market.

The key comes from the DATA_ENCRYPTION_KEY environment variable (set in Railway Variables and local .env).
Fail-closed: missing key or decryption failure means NO read/write, so the flow can report back to the user.
"""
import os
import stat
import sqlite3
from datetime import datetime, timezone

try:
    from cryptography.fernet import Fernet
except ImportError:  # pragma: no cover
    Fernet = None

DB_PATH = os.getenv("DB_PATH", "bot.db")
TABLE = "user_api_keys"


class KeyError_(RuntimeError):
    """Key configuration error (missing env, cannot decrypt...)."""


def _fernet():
    if Fernet is None:
        raise KeyError_("Thiếu thư viện cryptography (pip install cryptography).")
    key_file = os.getenv("DATA_ENCRYPTION_KEY_FILE", "").strip()
    if key_file:
        try:
            if os.name == "posix" and (stat.S_IMODE(os.stat(key_file).st_mode) & 0o007):
                raise KeyError_("DATA_ENCRYPTION_KEY_FILE không được phép cho world đọc/ghi.")
            with open(key_file, "r", encoding="ascii") as fh:
                key = fh.read().strip()
        except KeyError_:
            raise
        except (OSError, UnicodeError) as exc:
            raise KeyError_("Không đọc được DATA_ENCRYPTION_KEY_FILE.") from exc
    else:
        key = os.getenv("DATA_ENCRYPTION_KEY", "").strip()
    if not key:
        raise KeyError_("Thiếu DATA_ENCRYPTION_KEY_FILE hoặc DATA_ENCRYPTION_KEY.")
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise KeyError_(f"DATA_ENCRYPTION_KEY không hợp lệ: {exc}") from exc


def _migrate_to_shared_key(conn: sqlite3.Connection) -> None:
    """Migrate the legacy (user_id, market) table → 1 key/user.

    Keep the NEWEST row per user (largest updated_at) so no previously entered key is lost.
    DDL runs in the same transaction as the copy, so any error rolls back without data loss.
    """
    tmp = f"{TABLE}_shared_tmp"
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    conn.execute(f"""
        CREATE TABLE {tmp} (
            user_id    INTEGER PRIMARY KEY,
            api_key_enc TEXT NOT NULL,
            secret_enc  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        )
    """)
    conn.execute(f"""
        INSERT INTO {tmp} (user_id, api_key_enc, secret_enc, updated_at)
        SELECT user_id, api_key_enc, secret_enc, updated_at
        FROM {TABLE}
        WHERE rowid IN (
            SELECT rowid FROM (
                SELECT rowid,
                       ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY updated_at DESC, rowid DESC) AS rn
                FROM {TABLE}
            ) ranked WHERE rn = 1
        )
    """)
    conn.execute(f"DROP TABLE {TABLE}")
    conn.execute(f"ALTER TABLE {tmp} RENAME TO {TABLE}")


def init_key_db() -> None:
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                user_id    INTEGER PRIMARY KEY,
                api_key_enc TEXT NOT NULL,
                secret_enc  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
        """)
        columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{TABLE}")')}
        if "market" in columns:
            _migrate_to_shared_key(conn)
        conn.commit()


def save_api_keys(user_id: int, api_key: str, secret: str) -> None:
    f = _fernet()  # fail-closed before writing
    api_key, secret = api_key.strip(), secret.strip()
    if len(api_key) < 20 or len(secret) < 20:
        raise KeyError_("API key/secret quá ngắn — kiểm tra lại bạn đã dán đủ chưa.")
    init_key_db()
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            f"""
            INSERT INTO {TABLE} (user_id, api_key_enc, secret_enc, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                api_key_enc=excluded.api_key_enc,
                secret_enc=excluded.secret_enc,
                updated_at=excluded.updated_at
            """,
            (user_id, f.encrypt(api_key.encode()).decode(),
             f.encrypt(secret.encode()).decode(), now),
        )
        conn.commit()


def get_api_keys(user_id: int) -> tuple[str, str] | None:
    """Return (api_key, secret) as text; None if not stored. Raise KeyError_ on config/decryption error."""
    f = _fernet()
    init_key_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            f"SELECT api_key_enc, secret_enc FROM {TABLE} WHERE user_id=?",
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    try:
        return f.decrypt(row[0].encode()).decode(), f.decrypt(row[1].encode()).decode()
    except Exception as exc:
        raise KeyError_("Không giải mã được API key đã lưu (DATA_ENCRYPTION_KEY bị đổi?) — nhập lại key mới.") from exc


def has_api_keys(user_id: int) -> bool:
    init_key_db()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            f"SELECT 1 FROM {TABLE} WHERE user_id=?", (user_id,)
        ).fetchone()
    return row is not None


def delete_api_keys(user_id: int) -> bool:
    """Remove the user's API key (one removal loses both futures and spot). Return True if a row was deleted."""
    init_key_db()
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            f"DELETE FROM {TABLE} WHERE user_id=?", (user_id,)
        )
        conn.commit()
        return cur.rowcount > 0
