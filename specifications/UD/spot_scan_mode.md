# UD — Spot scan mode ("Chế độ": Ngắn hạn / Dài hạn)

**AD refs**: [api_readers](../AD/api_readers.md), [api_server](../AD/api_server.md),
[trading_autoscan](../AD/trading_autoscan.md), [trading_market_data](../AD/trading_market_data.md),
[analyze_store](../AD/analyze_store.md), [storage](../AD/storage.md),
[fe_config_drawer](../AD/fe_config_drawer.md), [spot_flow](spot_flow.md)

## What it is
The Mini App Spot card carries one extra switch, **"Chế độ"**, with two values:

| UI | stored | scan slot | frames analysed |
|---|---|---|---|
| Ngắn hạn | `short` | **900 s** (15-minute grid) | `FUTURES_TIMEFRAMES` — 4H / 1H / 15m, roles `("15m", "1H", "4H")` |
| Dài hạn | `long` | **3600 s** (hourly, today's behaviour) | `SPOT_TIMEFRAMES` — 1D / 4H / 1H, roles `("1H", "4H", "1D")` |

A missing / `NULL` / unreadable value **is** `long`: a row written before this feature keeps
behaving exactly as it did. **Futures never reads a mode** — its interval, slot and frames stay
whatever `AUTOSCAN_FUTURES_INTERVAL_SECONDS` / `FUTURES_TIMEFRAMES` already say.

`core/agent_mode.py` owns the whole vocabulary (`SPOT_SCAN_MODES`, `SPOT_MODE_DEFAULT`,
`SPOT_SCAN_INTERVAL_SECONDS`) and the three helpers
`normalize_spot_mode(value) -> str`, `spot_scan_interval_seconds(mode) -> int`,
`spot_analysis_frames(mode) -> dict | None` and `spot_analysis_roles(mode) -> tuple | None`. `short` returns the **very same** `core.analyze_config.FUTURES_TIMEFRAMES` object (no
copied 4H/1H/15m list) and `_mode_frame_roles("futures")` for the labels; `long` returns `None`,
which every caller reads as "keep today's set".

## Storage
`miniapp_agent_settings.mode TEXT` (`core/analyze_store.py`, added to the `CREATE TABLE` and
to the `ALTER TABLE … ADD COLUMN` list). One value per **(user, market, agent)** row —
i.e. per agent CARD, not per user.

* `set_miniapp_agent_settings(..., mode=None)` (`trading/autoscan.py`) stores
  `normalize_spot_mode(mode)`, so `None`/`"medium"` are persisted as `long`.
* `read_miniapp_agent_configs` always emits `mode`, normalised — an old row, a
  `NULL` and a garbage value all read back as `long`.
* `_auto_scan_order_cfg` forwards it (`"mode": agent.get("mode") or "long"`); this
  dict is what the scan uses for the coin's own agent.

### Migration must not touch it
`storage/mode_migration.py::migrate_mode_values` renames legacy **analysis-mode labels**
(`short|intraday -> futures`, `long|swing -> spot`) in *every* table with a `mode` column. This
column is NOT such a label, so `miniapp_agent_settings` is listed in
`MODE_LABEL_EXEMPT_TABLES` and skipped. Without the exemption the rename would run
on every `init_auto_scan_db()` (also at the start of every scan) and silently turn `short` into
`futures` (read back as `long`) — the 15-minute agent would drop to hourly.

## Cadence (per agent, slot per market)
`trading/autoscan.py`:

| Symbol | Rule |
|---|---|
| `_spot_agent_modes()` | all Spot agent modes (DB unreadable ⇒ `[]` ⇒ `long`) |
| `spot_scan_mode_for_user(uid)` | `short` if ANY of the user's Spot agents is `short` |
| `_spot_scan_mode_state()` | `(mode, agent)` that drives the next slot (the first `short` one, else `long`) |
| `_spot_auto_scan_interval_seconds()` | `short` → 900 s; `long` → `AUTOSCAN_SPOT_INTERVAL_SECONDS` (3600) |
| `_auto_scan_interval_seconds(market)` | `spot` → the line above, **anything else → the untouched `AUTOSCAN_INTERVAL_SECONDS`** |
| `_slot_is_hour_aligned(slot)` | minute == 0 and second == 0 |
| `spot_user_scan_due_in_slot(uid, slot)` | may a `long` agent run in this slot? |

`spot_user_scan_due_in_slot` is the meeting point of "cadence is per agent, the slot is per
market": when the market interval is already ≥ 3600 s, or the user has a `short` agent, it returns
`True`; otherwise only hour-aligned slots are due. A mixed roster (user A `long`, user B `short`)
therefore gets a 15-minute grid where only B is scanned on the :15/:30/:45 slots and both run on
the hour. An unreadable slot is treated as due (`True`), never silently skipped.

`_auto_scan_slot_info(market=…)` uses the same interval, so the slot grid, `next_slot`
and `interval_seconds` in the payload always agree with the cadence above.

### Why 900 s for `short`
The `short` analysis reads the Futures frames, whose trigger is the **15m** candle: 900 s is
exactly one closed trigger candle, and the slot lines up with it (00:00 → 00:15).

## The frame set fed into the analysis
`auto_scan_symbol_for_user` (`core/analyze.py`) resolves the mode from `order_cfg` — never
from a global — before fetching:

```python
spot_frames = spot_roles = None
if mode == "spot":
    spot_mode   = normalize_spot_mode((order_cfg or {}).get("mode"))
    spot_frames = spot_analysis_frames(spot_mode)   # FUTURES_TIMEFRAMES for short
    spot_roles  = spot_analysis_roles(spot_mode)    # ("15m", "1H", "4H") for short
timeframe_data = await collect_timeframe_data(binance_symbol, mode,
                                              roles=spot_roles, frames=spot_frames)
```

* `trading/market_data.py::collect_timeframe_data` takes `frames`: an explicit
  label → (interval, limit) dict wins over the market defaults, so `short` fetches the Futures
  frames **from the Spot API** (candles/prices are still Spot).
* The same `spot_roles` is handed to `_missing_critical_timeframes` and to
  `prepare_analysis_context(roles=…)`, so the packet sections are labelled in the frames that were
  actually fetched.
* `long` / missing mode ⇒ `frames=None, roles=None` ⇒ `SPOT_TIMEFRAMES` and today's 1H/4H/1D
  labels, byte-for-byte the previous behaviour.
* Futures passes `None`/`None` and is never handed a Spot mode.

Indicators, packet builders and prompts are **not** touched by this feature: only the cadence and
which frames are fetched (and therefore which labels the packet uses) change.

## API
* **Save** — `_save_agent_settings` (`api/server.py`): for `market == "spot"` the body field
  `mode` is validated against `SPOT_SCAN_MODES`; an unknown value is rejected with
  `"Chế độ chỉ nhận Ngắn hạn hoặc Dài hạn."` **before** any write. An older client that sends no
  `mode` keeps the mode already stored for that agent (default `long`). Spot stores it and echoes
  `mode` in the response payload; **Futures ignores the field entirely** — the keyword is
  not even passed to `set_miniapp_agent_settings` and `mode` never appears in its payload.
* **Card payload** — `_read_agent_plans` (`api/readers.py`) always emits `"mode"`,
  defaulting to `long`, so the drawer reopens on the SAVED value. Spot never reports leverage;
  Futures reads `long` (its rows cannot store anything else).

## Postconditions / invariants
1. `mode` is per agent; a Futures row reads `long` and no Futures code path consumes it.
2. `short` ⇒ market interval 900 s, `long` ⇒ 3600 s (or the configured
   `AUTOSCAN_SPOT_INTERVAL_SECONDS`); `AUTOSCAN_INTERVAL_SECONDS["futures"]` is untouched
   (it is an env value and may itself be 900 — the claim is "a Spot mode never changes it").
3. `short` fetches `FUTURES_TIMEFRAMES` **by reference**; a second 15m/1H/4H list must not exist.
4. A `long` agent is never scanned more than once an hour, whatever the roster mixes.
5. A missing/NULL/unreadable mode behaves exactly like `long` everywhere (storage, cadence,
   analysis, card payload, save).
6. The mode switch is logged once per change: `[SCAN] spot mode=<mode> interval=<n>s agent=<name>`
   (`_log_spot_scan_mode`, state in `_SPOT_SCAN_MODE_LOGGED`).

## Frontend
`ConfigDrawer.tsx`: a **"Chế độ"** section directly under **"Khối lượng mỗi lệnh"**, two
buttons **Ngắn hạn / Dài hạn** (`SPOT_MODE_PRESETS`) inside `grid grid-cols-2 gap-2`
(`data-testid="spot-mode-grid"`) — the same wrapper + `Chip` classes as the four volume
presets, so the pair spans the full preset row width. Default **Dài hạn**, the
saved value wins when present, the mode is part of the dirty snapshot and is sent
as `mode` on Save, Spot only. See [fe_config_drawer](../AD/fe_config_drawer.md).

## Error behaviour
* `mode` unreadable in the DB (SQLite error) ⇒ `read_miniapp_agent_configs` raises (as before);
  the cadence helper `_spot_agent_modes` catches it, logs `[SCAN] spot mode unreadable …` and
  falls back to an empty roster ⇒ `long` (hourly, today's behaviour).
* `mode` unknown in a Save body ⇒ rejected, nothing written.
* `collect_timeframe_data(frames=…)` is a plain dict override: a frame set that cannot be fetched
  degrades like any other missing frame (`thiếu dữ liệu khung quan trọng: …`).

## Tests
`tests/test_spot_scan_mode.py` — storage (`test_mode_is_stored_per_agent_and_market`,
`test_missing_mode_reads_as_long`, `test_an_unreadable_mode_is_stored_as_long`,
`test_the_order_cfg_carries_the_mode`), cadence
(`test_short_mode_scans_every_900_seconds`, `test_long_mode_keeps_the_hourly_scan`,
`test_futures_interval_is_untouched_by_a_spot_mode`, `test_mixed_roster_keeps_long_agents_on_the_hour`,
`test_scan_cycle_skips_a_long_agent_on_a_quarter_slot`), frames
(`test_short_mode_fetches_the_futures_frame_set`, `test_the_mode_hands_the_scan_exactly_the_futures_constant`,
`test_spot_short_analysis_is_fed_the_futures_frames`, `test_spot_long_analysis_keeps_today_frames`)
and the API (`test_save_stores_the_chosen_mode`, `test_save_defaults_to_long_and_keeps_a_stored_mode`,
`test_save_rejects_an_unknown_mode`, `test_futures_save_ignores_the_mode_field`,
`test_the_card_payload_carries_the_saved_mode`).
Frontend: `src/test/config-drawer-spot-mode.test.tsx`.
