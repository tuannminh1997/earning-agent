# AD — `core/analyze_analysis.py`

## Purpose
The analysis pipeline itself: build the market context, call the planner, validate/repair
the plan, render it for the user, and score older predictions.

## Public API / entry points
| Symbol | Role |
|---|---|
| `analyze_symbol(symbol, mode, user_id=None, chat_id=None)` | manual analysis entry point (Spot geometry-only pass-through; Futures dispatches to `_analyze_symbol_futures`) |
| `_analyze_symbol_futures(...)` | Futures manual branch (packet + reviewer + validator/repair + SL buffer switch) |
| `prepare_analysis_context(binance_symbol, mode, user_id=None, timeframe_data=None, roles=None, frames=None)` | klines → indicators → market packet / feature snapshot |
| `auto_check_pending_predictions(force=False)` | job entry: pulls due predictions and scores them |
| `predict_chat_coin(raw)` | `("btc")` → `(ok, "BTCUSDT", message)` |
| `predict_chat_analysis(symbol, horizon="short")` | Predictions-tab («Dự đoán») Spot analysis: LLM levels pass straight to the user after SL/Entry/TP geometry validation (no reviewer, no SL buffer) |

## One packet shape for both markets
`prepare_analysis_context` builds the packet the same way for Futures and Spot — one builder
returns `(text, facts)` and the caller adds `price`/`current_price`:
* Futures: `build_futures_packet` (`trading/packet.py`).
* Spot: `build_spot_packet` (`trading/packet.py`) — header + top-level macro overview
  (`== REGIME_CONTEXT ==` + `== MỨC THAM CHIẾU ==` + `== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ ==` +
  `== BIẾN ĐỘNG GIÁ & TAKER ==`) followed by **LARGE → SMALL** frames with the shared per-candle
  column blocks + `t0` indicators + 8-bar trajectories. Same section order as Futures, with zero
  duplicate `RAW OHLCV` dump and no `SYNCHRONIZED_DECISION_SNAPSHOT` placeholder.
* `ctx["facts"]` is returned for **both** modes and carries per-candle
  `o_/h_/l_/c_/vr_/tb_/rng_/cl_`, `regime_*` (incl. `range_atr`), `price_chg_*`,
  `taker_buy_pct_*`, frame indicators, reference levels and swing boundaries — only `funding_*` /
  `oi_chg_*` / `long_short_*` stay Futures-only.

## Inputs / outputs
* Input: symbol (`BTCUSDT`), `mode` (`futures` | `spot`), optional `user_id`, optional preloaded
  `timeframe_data`, optional `roles` (`("15m","1H","4H")` or `SPOT_LONG_ROLES` `("1D","1W","1M")`),
  optional `frames`.
* `prepare_analysis_context` returns `{timeframe_data, system_prompt, current_price, user_prompt,
  funding_context, facts, roles, market_snapshot, feature_snapshot}`. `system_prompt` comes from
  `load_system_prompt(mode, roles)` rendered with the requested role set.
* `analyze_symbol` / `_analyze_symbol_futures` return `{"text": <rendered>, "json": <json_str>}`.
* `predict_chat_analysis` returns `{text, json, facts, horizon, frames, roles}`.
* `auto_check_pending_predictions` returns
  `{force, due_count, entry_filled_count, closed_count, rescheduled_count, skipped_count}`.

## Daily/weekly reference levels (both modes)
`prepare_analysis_context` always gathers `_fetch_daily_weekly_levels` (public `1d`/`1w` klines,
market-agnostic). Both markets render `== MỨC THAM CHIẾU ==` followed by
`== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ ==` (`reference_levels_block` appends
`structure_swing_block`) using the shared `FUTURES_HH_LL_SPEC` windows (`15m 48`, `1H 24/48`,
`4H 18`). A Spot frame with no entry in the spec (`1D/1W/1M`) prints no `hh_`/`ll_` line.

## Predictions & manual Spot flow (direct LLM output, geometry validation only)
`predict_chat_analysis` runs the Spot analysis for the Predictions tab («Dự đoán»). Its horizons
are resolved by `core/agent_mode.py`:

| horizon | resolver | frames | roles (trigger, structure, context) |
|---|---|---|---|
| `short` | `predict_analysis_frames/roles("short")` | `FUTURES_TIMEFRAMES` 4H/1H/15m | 15m, 1H, 4H |
| `long` | `predict_analysis_frames/roles("long")` | `PREDICT_LONG_TIMEFRAMES` 1D/1W/1M | 1D, 1W, 1M (`SPOT_LONG_ROLES`) |

**Manual Spot / Predictions rule**:
* **No Reviewer pass** (`_review_plan_if_enabled` is never called in `predict_chat_analysis` or in
  manual Spot `analyze_symbol`).
* **No SL buffer mutation** (`_apply_spot_sl_buffer` is never called in `predict_chat_analysis` or
  manual Spot `analyze_symbol`): whatever SL, Entry and TP the LLM returns are delivered untouched
  to the user.
* **Geometry check only**: `predict_chat_analysis` verifies Spot BUY geometry via
  `validate_chat_plan` (`0 < sl < entry_thap <= entry_cao < tp1`, `tp2 > tp1` when present, and
  valid `muc_tieu_chot`); `analyze_symbol("spot")` runs `validate_plan(spot_pred, facts)`
  unconditionally on `BUY`. Invalid geometry turns the output into `NO_TRADE`.
* Reviewer calls remain active on the automated trading paths (`core/analyze.py`
  `auto_scan_symbol_for_user` with `roles=spot_roles` and `_auto_scan_futures`) plus
  `_analyze_symbol_futures`.

## Data / state it owns
Writes `predictions` (via `trading.lifecycle.save_prediction` /
`update_prediction_result` / `mark_entry_filled`), `analysis_snapshots`
(`_save_analysis_snapshot`), `evaluation_cases` (through `storage.evaluation_store`).

## Dependencies
* **Depends on**: `core.agent_mode`, `trading.market_data`, `trading.packet`, `trading.engine_plan`,
  `trading.plan_validator`, `trading.lifecycle`, `core.analyze_llm`, `core.analyze_prompts`,
  `core.analyze_protection`, `core.analyze_config`, `core.analyze_store`,
  `storage.evaluation_store`.
* **Depended on by**: `core/analyze.py`, `scheduler/symbol_control.py` (`job_check_predictions`),
  `api/server.py` (Predictions tab).

## Failure modes
* Missing candles for a critical timeframe → `prepare_analysis_context` raises `RuntimeError` so no
  levels are invented from incomplete frames; on `predict_chat_analysis("long")` when `NO_TRADE` is
  returned with fewer than 2 higher frames (`1D/1W/1M`), `long_insufficient_data_note` replaces a
  verbose model explanation with a concise listing-history notice.
* Invalid plan geometry → Futures manual attempts one repair before falling back to `NO_TRADE`
  (logging `[TEOPARD_TECHNICAL_REJECT]` via `log_hidden_rejection`); Spot manual / Predictions
  immediately converts the result to `NO_TRADE` without placing or saving an invalid plan.
* Final LLM failure raises out of the analysis helper so the caller/job reports the failure cleanly.
* Scoring never raises out of `auto_check_pending_predictions`: each prediction is wrapped and logged.
