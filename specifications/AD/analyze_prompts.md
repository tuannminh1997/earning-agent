# AD — `core/analyze_prompts.py`

## Purpose
Builds every prompt sent to the model and sanitizes/renders what comes back: system prompt loading
(including the **mode-aware, templated SPOT prompt**), per-mode user prompt assembly, hidden-section
stripping and the Vietnamese plan renderers for Telegram and the Mini App Predictions chat.

## Public API / entry points
| Symbol | Role |
|---|---|
| `load_system_prompt(mode, roles=None)` / `_load_prompt_file(filename)` | reads `prompts/*.txt`; for Spot renders `{context_frame}`, `{structure_frame}`, `{trigger_frame}` |
| `SPOT_PROMPT_PLACEHOLDERS` / `spot_prompt_frame_values(roles=None)` / `_render_spot_prompt(text, roles=None)` / `_mode_frame_roles(mode, roles=None)` | role-tuple → frame-label mapping and Spot template rendering |
| `build_user_prompt(...)` / `build_futures_user_prompt(...)` | Spot and Futures user-prompt assemblers |
| `_v50_closed_df` / `_v50_raw_limit` / `_v50_raw_candles` / `_v50_live_line` / `_v50_indicator_series` / `_v50_timestamp_value` / `_v50_time_value` | closed-candle slicing, raw OHLCV trimming and indicator/live-candle formatting helpers |
| `sanitize_user_output(output)` / `_remove_hidden_liquidity_sections(text)` / `_strip_public_evidence_for_user(output)` | strip internal markers and order-book leakage before display |
| `render_plan_text(plan, symbol, mode_label, price)` | Telegram-formatted plan text (uses `core.telegram_icons`) |
| `render_chat_plan_text(plan, symbol, current_price)` | Predictions chat-bubble formatter (uses chat section emojis and single chosen `TP`) |
| `long_insufficient_data_note(timeframe_data, horizon)` | concise notice when a newly listed coin lacks `1D/1W/1M` history on a `long` prediction |
| `log_hidden_rejection(...)` | prints `[TEOPARD_TECHNICAL_REJECT]` audit line when a plan fails validation |

## Mode-aware SPOT system prompt (one templated file)
`prompts/analyze_system_prompt_spot.txt` uses `{context_frame}`, `{structure_frame}` and
`{trigger_frame}` placeholders filled by `load_system_prompt` → `_render_spot_prompt`:

| flow | `roles` | rendered frames (context / structure / trigger) |
|---|---|---|
| Spot default (`long` agent) | `None` → `("1H","4H","1D")` | 1D / 4H / 1H |
| Spot `short` («Ngắn hạn») | `("15m","1H","4H")` | 4H / 1H / 15m |
| Predictions `long` («Dài hạn») | `SPOT_LONG_ROLES` = `("1D","1W","1M")` | 1M / 1W / 1D |

The `MỨC THAM CHIẾU` definition line in both prompts describes `prev_day_*`, `today_*`,
`prev_week_*` and generic `hh_<khung>_N và ll_<khung>_N` rolling extremes alongside
`CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ`. `load_system_prompt("futures")` returns
`prompts/analyze_system_prompt_futures.txt` verbatim.

## Planner price-plan contract (BƯỚC 5 in both prompts)
Both system prompts define the 4-step trader price plan:
* **5.1 Entry** — confirmed closed-candle trigger on the trigger frame.
* **5.2 SL** — outside the protecting structure swing on the structure/context frame (stated in
  `bang_chung.sl`), never on trigger-candle wick noise.
* **5.3 TP1 / TP2** — TP1 front-runs the first structural obstacle; `tp2` is an independent
  objective structural map (may be `null` only with a named blocking wall or empty history in
  `bang_chung.tp2`).
* **5.4 `muc_tieu_chot`** — `"TP1"` or `"TP2"` for 100 % exit (no split).

## Frame order in the user prompt
Both Spot and Futures user prompts embed `OBJECTIVE_MARKET_PACKET` once (no duplicate `RAW OHLCV:`
dump on Spot), with macro overview blocks at the top and frame tables ordered **LARGE → SMALL** via
`frames_large_to_small` (default `1D → 4H → 1H`, short `4H → 1H → 15m`, long `1M → 1W → 1D`;
per-role candle counts: context `18`, structure `30`, trigger `48`) plus `_v50_indicator_series`
(`t-7→t0` trajectories of `EMA20/EMA50/EMA200/RSI14` and `CVD_8`).

## Inputs / outputs
Input: `timeframe_data`, facts/plan dicts, `mode`, `roles`. Output: strings only (no DB or network).

## Data / state it owns
Reads `prompts/*.txt` from disk on each call; holds `FUTURES_FRAME_ORDER` and `FUTURES_FRAME_EMA`.

## Dependencies
* **Depends on**: `pandas`, `core.analyze_config` (`BINANCE_QUOTE_ASSET`, `FUTURES_FULL_COLS_N`,
  `SPOT_DISPLAY`, `SPOT_FULL_COLS_N`, `SPOT_LONG_ROLES`, `VN_TZ`), `core.analyze_utils` (`fmt`,
  `utc_now`), `core.telegram_icons`, `core.tp_labels` (`chosen_tp_from_plan`, `plan_tp1_share`),
  `trading.packet` (`frames_large_to_small`, `_analysis_row`, `_safe_float`, `_taker_buy_ratio`).
* **Depended on by**: `core/agent_mode.py`, `core/analyze_llm.py`, `core/analyze_analysis.py`,
  `core/analyze_store.py`, `core/analyze.py`.

## Failure modes
* Missing prompt file → `_load_prompt_file` raises `FileNotFoundError` rather than sending an empty
  system prompt.
* Missing frame/indicator values render as `"N/A"` via `fmt`.
* Sanitizers are idempotent regex passes.
