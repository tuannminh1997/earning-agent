# AD — `storage/` (evaluation store + mode migration)

## Purpose
Long-term learning/telemetry data (`storage/evaluation_store.py`) and the one-way migration of
legacy mode labels (`storage/mode_migration.py`), plus the pre-restart operator backfill script
(`ops/migrate_agent_state.py`).

## Public API / entry points
`storage/evaluation_store.py`:
| Symbol | Role |
|---|---|
| `init_evaluation_db()` | create the `evaluation_cases` schema |
| `save_evaluation_case(**kwargs)` | store one decision case (zlib-compressed prompts) |
| `update_evaluation_tracking()` | fetch klines and fill post-trade outcome metrics |
| `cleanup_evaluation_data()` | retention: full rows 60 d, metadata 180 d, `auto_scan_logs` 14 d |
| `clear_evaluation_data()` | wipe case rows (used by `clear_prediction_history`) |
| `export_database_snapshot(destination)` | consistent SQLite backup copy |
| `prompt_hash(text)` / `_compress(text)` | zlib + sha256 helpers for prompt deduplication |

`storage/mode_migration.py`:
* `migrate_mode_values(conn)` — renames legacy `mode` values (`short`/`intraday` → `futures`,
  `long`/`swing` → `spot`) in every non-exempt table (`MODE_LABEL_EXEMPT_TABLES` excludes
  `miniapp_agent_settings`, whose `mode` column stores the Spot scan mode `"short"`/`"long"`), and
  rewrites Futures `1000*` aliases (`1000SHIBUSDT` → `SHIBUSDT`) on Spot rows.

## Inputs / outputs
`save_evaluation_case` accepts symbol/mode/source/prompt/response/packet snapshots and returns the
new row id (or `None` when `EVALUATION_ENABLED` is off). `update_evaluation_tracking` returns
`{"updated": n, ...}`; `migrate_mode_values` returns the count of updated rows.

## Data / state it owns
`evaluation_cases` and retention cleanup of `auto_scan_logs`. Migration updates legacy `mode` /
`symbol` columns in place.

## Dependencies
* **Depends on**: `sqlite3`, `requests`, `zlib`, `hashlib`, `core.analyze_config` (URLs, `DB_PATH`,
  retention constants), `core.analyze_utils`.
* **Depended on by**: `core/analyze_store.py` (`_save_analysis_snapshot`, `init_auto_scan_db`),
  `trading/autoscan.py`, `scheduler/symbol_control.py` (cleanup + tracking jobs),
  `ops/migrate_agent_state.py` (one-off pre-restart `agent` column backfill + mode migration).

## Failure modes
* `EVALUATION_ENABLED=0` disables writes while keeping readers intact.
* Cleanup never touches `predictions`, `auto_scan_signals` or user configuration.
* `update_evaluation_tracking` skips cases whose klines cannot be fetched and never raises out of
  the scheduled job.
* `migrate_mode_values` is idempotent and never touches `miniapp_agent_settings.mode`.
