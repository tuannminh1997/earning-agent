# AD — `trading/packet.py`

## Purpose
Builds the deterministic **market packet** (`OBJECTIVE_MARKET_PACKET`) and mirrored `facts` dict
consumed by the planner and validator. Both Spot and Futures share the exact same top-down packet
structure: header, **macro overview first** (`== REGIME_CONTEXT ==`, `== MỨC THAM CHIẾU ==`,
`== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ ==`, and `== PHÁI SINH ==` / `== BIẾN ĐỘNG GIÁ & TAKER ==`),
followed by **LARGE → SMALL** frame blocks (each carrying per-candle rows, full `t0` single-value
indicators, 8-bar `t-7→t0` `EMA20/EMA50/EMA200/RSI14/CVD_8` trajectories, and the `LIVE` candle).

## Public API / entry points
| Symbol | Role |
|---|---|
| `build_futures_packet(...)` / `build_spot_packet(...)` | top-level Futures and Spot packet builders returning `(packet_text, facts)` |
| `build_feature_engineering_block(...)` | shared packet body assembler (header + frames + reference/swing blocks + `REGIME_CONTEXT`) |
| `build_feature_snapshot(...)` / `build_market_snapshot(...)` | compact DB/debug snapshots (never sent to the model) |
| `frames_large_to_small(labels)` / `FRAME_DURATION_ORDER` | descending duration sort (`1M > 1W > 1D > 4H > 1H > 15m`) |
| `_role_ema_col(trigger, structure, context)` / `_REGIME_ROLE_WINDOW` / `FUTURES_REGIME_ROLES` | maps frame roles to EMA column (`ema_50` on context, `ema_20` on structure/trigger) and regime window (`6 / 12 / 24`) |
| `_futures_candle_block(...)` / `_futures_singles_block(...)` | shared per-candle table renderer (`o_/h_/l_/c_/vr_/tb_/rng_/cl_`) and closed-candle `t0` indicator summary |
| `reference_levels_block(...)` / `build_spot_reference_levels_block(...)` / `_futures_hh_ll(...)` / `_fetch_daily_weekly_levels(symbol)` | `== MỨC THAM CHIẾU ==` (`prev_day_*`, `today_*`, `prev_week_*`, plus `FUTURES_HH_LL_SPEC`: `15m 48`, `1H 24/48`, `4H 18`) |
| `structure_swing_block(...)` / `_swing_pivots(df, wing=2)` | `== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ ==` over **closed** candles (`swing_high_*`, `swing_low_*`, and deduplicated `[frame]`-tagged unbroken boundaries `resistance_above_*` / `support_below_*`; omits 6-candle rolling boxes and historical broken-pivot clutter so TP/SL never anchor on micro scalping levels) |
| `regime_context(...)` / `_futures_regime_context(...)` | shared `== REGIME_CONTEXT ==` measurement block (`range_width`, `range_atr`, `range_position`, `alternations`, `net_move`, `ema_gap`, `ema_slope_4bars`, `adx14`) |
| `_spot_market_extras_block(...)` / `_price_change_windows(...)` / `_futures_taker_windows(...)` | `price_chg_1h/4h/24h` and `taker_buy_pct_1h/4h` |
| `get_funding_rate_history` / `_futures_oi_price_changes` / `_fetch_futures_derivs` | Futures-only funding and open-interest deltas |
| `_missing_critical_timeframes(...)` / `_safe_float` | data-completeness gate and `NaN`/`inf`-safe float helper |

## Key invariants
* **Rolling extremes**: `FUTURES_HH_LL_SPEC` omits 3–6 h extremes (`hh_15m_12/24`, `ll_15m_12/24`)
  so the planner anchors on structural swings (`structure_swing_block`) and wider boundaries rather
  than short-term noise.
* **Closed candles only for structure**: `_swing_pivots` slices via `_v50_closed_df`, so an
  unclosed live candle can never shift a printed swing high/low.
* **Mirrored `facts`**: every printed number is mirrored into `facts` (callers add `price` and
  `current_price`); `NaN`/`inf` never leak into text or `facts`.

## Dependencies
* **Depends on**: `pandas`, `numpy`, `trading.market_data` (public klines/OI/funding GETs; frames
  arrive pre-enriched by `trading.engine_indicators.add_indicators_futures`), `core.analyze_config`,
  `core.analyze_utils` (`fmt`), and lazily `core.analyze_prompts` (`_v50_*` helpers).
* **Depended on by**: `core/analyze_prompts.py`, `core/analyze_analysis.py`, `core/analyze.py`.

## Tests
`tests/test_reference_levels_spot.py`, `tests/test_spot_packet_parity.py`,
`tests/test_spot_prompt_templating.py`, `tests/test_tp_choice_and_structure.py`.
