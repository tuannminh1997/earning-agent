# AD — `credentials/` (whitelist + encrypted key store)

## Purpose
Access control and secret storage: the Telegram-user whitelist (`credentials/auth.py`) and the
single per-user Binance API key, Fernet-encrypted at rest (`credentials/key_store.py`).

## Public API / entry points
`credentials/auth.py`: `init_auth_db()`, `load_admin_ids()` → `ADMIN_USER_IDS`, `is_admin`,
`is_user_whitelisted`, `add_whitelist_user(user_id, username)`, `remove_whitelist_user`,
`list_whitelist_users`, `get_whitelist_username`, `get_user_usage` → `(limit, used_today)`,
`vn_today()`, `get/set_plan_notifications_enabled`, `ensure_whitelist_default_limit`
(DEFAULT_DAILY_LIMIT = 10).
`credentials/key_store.py`: `init_key_db()`, `save_api_keys(user_id, api_key, secret)`,
`get_api_keys(user_id)` → `(key, secret) | None`, `has_api_keys`, `delete_api_keys`,
`KeyError_` (config/decryption failure).

## Inputs / outputs
`ADMIN_USER_IDS` comes from env (comma-separated). Keys are encrypted with
`DATA_ENCRYPTION_KEY` or a `DATA_ENCRYPTION_KEY_FILE` (must not be world-readable).
`get_api_keys` returns `None` when no key is stored but **raises** `KeyError_` when the
encryption key is missing/invalid or a stored value cannot be decrypted.

## Data / state it owns
`whitelist` (`user_id`, `daily_limit`, `used_today`, `last_reset_date`, `username`),
`user_notification_preferences`, `user_api_keys` (`user_id` PK, `api_key_enc`, `secret_enc`,
`updated_at`). The legacy `(user_id, market)` table is migrated to one row per user by
`_migrate_to_shared_key` (keeps the newest row).

## Dependencies
* **Depends on**: `cryptography.fernet`, `sqlite3`, `os`; `remove_whitelist_user` lazily calls
  `core.analyze` (disable/reset autoscan), `credentials.key_store.delete_api_keys` and the
  stream stop functions.
* **Depended on by**: `bot.py`, `api/server.py`, `api/readers.py`, `core/analyze_capital.py`,
  `core/analyze_agent.py`, `core/analyze_scan.py`, `trading/*`, `streams/*`.

## Failure modes
* **Fail-closed**: a missing/invalid encryption key means no read and no write — the caller
  reports it to the user instead of trading blindly.
* Daily quota resets on the Vietnam calendar day (`vn_today`), not the container's UTC date.
* Removing a user disables their autoscan, wipes config + keys and stops their streams; each
  step is individually wrapped so one failure does not abort the removal.
* Short keys (< 20 chars) are rejected before encryption.
* `sqlite3` errors on optional tables degrade to defaults (`False` for notification prefs).
