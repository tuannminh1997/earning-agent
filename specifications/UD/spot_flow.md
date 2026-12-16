# UD — Spot order flow

**AD refs**: [execution_orders](../AD/execution_orders.md), [analyze_scan](../AD/analyze_scan.md),
[spot_protection_oco](spot_protection_oco.md), [trading_recovery](../AD/trading_recovery.md)

## State machine (`auto_scan_signals.intent_status`, mode = `spot`)
```
entry_submitting ──ok(LIMIT pending)──▶ entry_accepted ──fill detected──▶ protected
      │                                      │                               │
      │                                      └──partial fill + cancelled──▶ partially_protected
      ├──exception (network)──▶ entry_unknown ──recovery──▶ protected / canceled
      └──abort (validation)──▶ (no row written)
terminal: closed, canceled, expired, failed, manual_canceled, user_controlled
```

## Pre-placement gates (S1/S2) — the futures gates, minus the liquidation rules

Between the planner/reviewer and any order, a spot BUY crosses the SAME gate family Futures uses,
in `trading/plan_gates.evaluate_spot_plan` (called by `core/analyze.py::_evaluate_spot_plan_gates`
 from `auto_scan_symbol_for_user`, right before the snapshot/placement):

| gate | spot rule | futures counterpart |
|---|---|---|
| **S1** SL buffer | **temporarily DISABLED** (`plan_gates.SL_BUFFER_ENABLED=False`) → the model's SL is used (`sl == sl_original`). When the switch is on: "Ngắn hạn" `clamp(ATR7(4H)%, 3 %, 6 %)`, "Dài hạn" `clamp(ATR7(1D)%, 10 %, 20 %)`, unreadable ATR → 4 % / 10 %. No buffer-based veto (the old 20 % ceiling was retired) | same shared switch / maths |
| **A2** widen only | `SL_final = model_SL × (1 − buffer)`, `sl_original` kept, TP1/TP2 untouched (no-op while the switch is off) | identical |
| — | **no `SL_total ≤ 7 %` rule**: the number is telemetry (`sl_total_gated = False`) | A3 also removed (telemetry only) |
| **C1** trend filter | **REMOVED by the owner** — the planner may fade the 1D structure (same as futures) | — |
| **C3** entry chase | **REMOVED by the owner** — an entry far from EMA20(1H) no longer skips a plan (same as futures) | — |

The inputs are the frames the scan already fetched (`4H`, `1H` from `timeframe_data`; the 1D frame
comes from `timeframe_data["1D"]` when the set has it — the short `15m/1H/4H` mode uses the 4H
ATR — otherwise from the cached `plan_gates.load_daily_frame(symbol, "spot")`, ≤1 read/symbol/
hour). **No extra REST call.** A refused plan is a silent skipped slot (D1): nothing is placed,
no gap/row in `auto_scan_signals`, the reason goes to `auto_scan_logs` as `[SCAN_SKIP] …`.

**Reviewer (C2)** — already active for spot; the verdict/reason are now persisted on the ledger
row exactly like futures: `auto_scan_signals.reviewer_verdict` (`PASS`/`ERROR`/`OFF`) and
`reviewer_reason` (≤240 chars) through `_update_signal_fields` after the signal row is written, and
a **REJECT still blocks placement** (the plan never reaches the executor; the refusal reason carries
`reviewer=REJECT: …` via `_review_rejection_reason`).

> **Reviewer hard rule (after C1 and the ATR veto were removed)**: the reviewer's hard rules are
> shared (`core/analyze_llm.py::_REVIEW_HARD_RULES`) and now contain **only the SL/TP geometry
> audit** (`invalid_level_geometry`). The old `trend_conflict` veto was removed together with the
> Python C1 gate (a counter-trend entry at a broken level is a legitimate setup), and the
> `ATR14(4H)% > 2.2 % → REJECT` veto was removed with the A1 skip — the reviewer no longer refuses
> a plan for its direction or for volatility. The reviewer also renders the run's ACTUAL frame
> roles (`roles=(trigger, structure, context)`), so a «Ngắn hạn» Spot agent is scored on
> 4H/1H/15m instead of a hardcoded 1D set. Its 5 questions audit the new BƯỚC 5 contract: SL
> outside the structure swing, TP1 before the first obstacle, an honest TP2 map (a lazy
> `tp2: null` is penalised by `claims_match_packet`), and a coherent `muc_tieu_chot`.

The manual spot path (`core/analyze_analysis.py::analyze_symbol`) and the Predictions tab
(`predict_chat_analysis`) run **neither** the Reviewer **nor** `_apply_spot_sl_buffer` — whatever
Entry/SL/TP the LLM returns is shown directly to the user once SL/Entry/TP geometry is valid
(`validate_plan` / `validate_chat_plan`).

Spec: [tp_sl_guard](tp_sl_guard.md) § Exact formula (Spot); tests: `tests/test_plan_gates.py`
(the `test_spot_*` cases).

## Steps
0. **Pre-placement gates** — a BUY passes `evaluate_spot_plan` before anything else; with the
   buffer switch off the only possible refusal is a malformed plan (C1/C3 and all volatility
   vetoes are removed) — a refused plan is a silent skip.
1. **Plan → order translation** — `_auto_execute_plan` validates Spot geometry
   (`sl < entry zone < tp1`, `tp2 > tp1`), the live price must sit inside `(sl, tp1)`
   (`core/analyze_scan.py`), and derives `tp1_share = plan_tp1_share(plan)` from the model's
   `muc_tieu_chot` (100 % at TP1 or 100 % at TP2 — never a user setting).
2. **Stale OCO cleanup + intent write** — before the order, `cancel_stale_spot_ocos(user,
   exec_symbol, keys, {plan_id})` cancels leftover bot OCO lists of old/deleted plans on this
   symbol (live plans + user OCOs kept; another symbol untouched). Client ids are fixed before the
   request: entry `{plan}-e`, TP `{plan}-tp`, SL `{plan}-sl`, TP2 `{plan}-tp2`, SL2 `{plan}-sl2`,
   OCO lists `{plan}-list` / `{plan}-list2` (written immediately so recovery can find OCO-B).
3. **Entry** — `place_spot_plan(..., limit_entry=True)`: LIMIT GTC BUY at the fastest edge
   (LONG → `entry_cao`). A duplicate `clientOrderId` (`-2010`) re-queries the old order and
   **reuses** it; an unverifiable lookup refuses to resend (would buy twice).
4. **Fill wait** — the caller/`_watch_spot_fill_and_protect`/`ensure_spot_protection` poll
   `executedQty`; a partial fill cancels the remainder before protection.
5. **OCO attach** — `attach_spot_oco` sells `min(executed - base fee, free balance)` floored to
   `stepSize`; for a new plan it attaches ONE OCO at the chosen TP for the whole qty
   (`tp1_share=1` → OCO-A at `tp1`; `tp1_share=0` → OCO-B at `tp2`). Legacy split ratios still
   create 2 OCOs. Failure → market-sell that tranche.
6. **Live management** — `handle_spot_user_event` maps events by client id / list id to exactly
   one plan; a legacy split plan with TP2 still treats an OCO-A fill as a partial exit
   (`deferred: tp1_partial_exit`) and leaves OCO-B alone. `ensure_spot_protection` expects only
   the chosen leg (`expect_tp1`/`expect_tp2` from `tp2`/`tp1_share`).
7. **Close** — if a chosen TP/SL leg filled, `spot_pending_state` reports the filled leg and its
   `filled_price`; the ledger closes with `TP1`/`TP2`/`SL` + close price + real PnL. If the
   protection is gone AND the coins are gone (`attach_spot_oco` → `-4164` +
   `spot_base_availability.free < min_qty`), `resolve_spot_flat_close` finds the closing SELL
   fill(s) and labels the close:
   * the plan's own leg → `TP1`/`TP2`/`SL`;
   * another bot plan's leg → `ORPHAN_TP`/`ORPHAN_SL`;
   * any other exchange sell → `MANUAL`.
   
   It records the real PnL, `close_price`, and `_mark_signal_closed(id, reason, close_price)`
   enqueues the notification with the matching label ("Đóng plan — …").

## Packet: the Futures packet shape, Spot data
`build_spot_packet` (`trading/packet.py`) returns `(text, facts)` exactly like
`build_futures_packet`, and `core/analyze_analysis.py` unpacks it the same way (adds `price` /
`current_price`, then hands the dict to `validate_plan`).
* **Header**: `OBJECTIVE_MARKET_PACKET`, then `Symbol {symbol} | SPOT | tạo lúc {created} | giờ VN
  (UTC+7)`, then the Futures note line `Dữ liệu trong packet là số liệu thị trường; bạn tự phân tích
  và tự quyết định hướng cùng kế hoạch.`, then the Futures `Khoảng cách trong [ ]: …` line with the
  structure frame's ATR14.
* **Frame order**: **LARGE → SMALL** by duration — the direction Futures reads in
  (`FUTURES_FRAME_ORDER` 4H → 1H → 15m): `4H/1H/15m` (`short`), `1D/4H/1H` (default),
  `1M/1W/1D` (`long`). The old context-first reversal is gone, and so is the ascending helper.
* **Per-candle rows**: every frame prints the SAME column blocks the Futures packet prints — the
  one renderer `_futures_candle_block` (`trading/packet.py`), same role-based candle counts
  (context 18, structure 30, trigger 24), same `FUTURES_FULL_COLS_N` (24) split
  into a trimmed old segment + a full-column newest segment, same `o/h/l/c | ema | vr | tb% | rng |
  cl%` columns and `t0/t-1` tags, with no duplicate `RAW OHLCV` dump. For the frames both markets
  use the blocks are byte-identical. Each block is followed by the frame's `t0` indicator line, the
  8-bar `t-7→t0` `EMA20/EMA50/EMA200/RSI14/CVD_8` trajectories, and the live-candle line.
* **`REGIME_CONTEXT`**: the very block Futures prints — same header, same window sentence
  (`context=6, structure=12, trigger=24`), same per-frame row fields (`range_width`, `range_atr`,
  `range_position`, `alternations`, `net_move`, `ema_gap`, `ema_slope_4bars`, `adx14`), same closing
  warning line — placed at the top of the packet before the frame tables (`regime_context`
  `trading/packet.py`).
* **`SYNCHRONIZED_DECISION_SNAPSHOT` is gone for Spot** — the packet is the whole payload, so the
  prompt no longer describes a live/decision snapshot block.
* **Reference levels**: the same `== MỨC THAM CHIẾU ==` block the Futures packet prints, from the
  same `_fetch_daily_weekly_levels` fetch (public `1d`/`1w` klines) and the same
  `reference_levels_block` renderer: `prev_day_high/low/close` (yesterday's UTC day),
  `today_open/high/low` (today's running UTC day), `prev_week_high/low` (previous UTC week), then
  `hh_<frame>_N` / `ll_<frame>_N` with the **same windows as Futures** (`FUTURES_HH_LL_SPEC`:
  15m 48, 1H 24/48, 4H 18; the old 15m 12/24 rolling extremes were removed). A Spot frame with
  no entry in that spec (`1D/1W/1M`) prints no hh_/ll_ line, exactly like Futures. It sits right
  after `REGIME_CONTEXT` at the top of the packet (matching Futures),
  and is followed by the shared `== CẤU TRÚC SWING & VÙNG CẢN LỊCH SỬ ==` block (confirmed
  fractal swings + deduplicated `[frame]`-tagged unbroken pivots + reclaimed/swept pivots + fresh
  6-candle closed range) from `structure_swing_block`. `prompts/analyze_system_prompt_spot.txt`
  defines the keys with the Futures wording, word for word.
* **`== BIẾN ĐỘNG GIÁ & TAKER ==`**: Spot's own `price_chg_1h/4h/24h` (from its 1H candles) and
  `taker_buy_pct_1h/4h` (Spot klines carry `takerBuyBaseVolume`), under the Futures key names. No
  1H frame (long set) → the block is simply absent.
* **Facts**: the Spot builder mirrors `price`/`current_price`, `<ema20|ema50|ema200|rsi14|atr14|adx14>_<frame>`
  (`atr14_1h`, `ema50_4h`, …), `vwap_15m`, every reference-level key (`prev_day_*`, `today_*`,
  `prev_week_*`, `hh_*`, `ll_*`), the per-candle `o_/h_/l_/c_/vr_/tb_/rng_/cl_<frame>_t<N>`,
  `regime_*` (incl. `regime_<frame>_width_atr` = `range_atr`), `price_chg_*` and `taker_buy_pct_*`.
  Only the genuinely Futures-only families — funding, OI, long-short ratio — stay absent.
* **System prompt**: `prompts/analyze_system_prompt_spot.txt` is a template rendered by
  `load_system_prompt` (`core/analyze_prompts.py`) from `roles`:
  short → `4H/1H/15m`, default → `1D/4H/1H`, long → `1M/1W/1D` as context/structure/trigger.
  Wording is otherwise byte-identical, so the analysis logic does not change with the mode.
* **Predictions tab ("Dự đoán")** reuses this same pipeline: horizon `short` = the Spot `short`
  set (4H/1H/15m, via `core/agent_mode.predict_analysis_frames/roles`), horizon `long` = the
  long-term set `1D/1W/1M` (`PREDICT_LONG_TIMEFRAMES`). Same packet, same prompt, same facts —
  only the reviewer pass is skipped (`core/analyze_analysis.py::predict_chat_analysis`).

## Pre/postconditions
* Pre: `verify_order_balance(SPOT_API_BASE, …, required = qty × price)` must pass inside
  `place_plan` (`execution/orders.py`).
* Post: every created order/OCO has a deterministic client id stored in the ledger; `qty` in the
  ledger is the **USDT notional**, while `executed_qty` holds coins.

## Invariants (money)
1. Coins are never left without a sell side: either an OCO exists or the tranche was market-sold.
2. For a new plan one OCO covers the whole sellable qty at the chosen TP (`tp1_share` 1.0/0.0);
   legacy split plans keep `qty_tp1 + qty_tp2 == sellable qty` (both step multiples,
   `split_tp_qty`).
3. Only the plan's own OCO list is ever cancelled during protection/reconcile — never by symbol
   (that would wipe another plan's protection on the same coin). The separate pre-placement stale
   cleanup only cancels bot-shaped lists of dead/old plans on that symbol and preserves every
   live plan's list ids and every user-placed OCO.
4. The TTL cleanup (`SPOT_ENTRY_TTL_SECONDS = 259200`) only cancels bot entries with
   `executedQty == 0`, skipping user orders, `user_controlled` plans and the VN night window.

## Error behaviour
* `-2010 duplicate` → reuse/verify, never a second MARKET BUY.
* OCO attach failure with an unverifiable lookup → error asks the user to check the GUI; no sell.
* Network error on entry → `entry_unknown`, plan not sent, message says the exchange state is
  unknown.
* `LIMIT` entry still pending → `protection_pending=True`, the GTC stays (no 3-second cancel).

## Tests
`tests/test_spot_order_flow.py`, `tests/test_spot_fill_watch.py`,
`tests/test_reference_levels_spot.py` (incl. the Futures byte-identical golden sha256),
`tests/test_spot_packet_parity.py` (frame order, per-candle blocks, facts families,
`REGIME_CONTEXT` equality with Futures), `tests/test_spot_prompt_templating.py` (the three
role sets render the right frames, wording otherwise unchanged),
`tests/test_demo_futures_cleanup_live.py`,
`tests/test_v4_fixes.py` (spot protection single-TP leg expectations),
`tests/test_flat_close_classification.py` (Spot flat close + stale OCO cleanup),
`tests/test_plan_gates.py` (the spot variant: `::test_spot_short_buffer_matches_the_futures_formula`,
`::test_spot_long_buffer_uses_the_daily_frame_clamped_ten_to_twenty_pct`,
`::test_spot_long_gate_reads_the_1d_frame_and_short_reads_the_4h_frame`,
`::test_spot_has_no_buffer_veto`, `::test_spot_trend_filter_is_gone_too`,
`::test_spot_entry_chase_is_gone_too`, `::test_spot_sl_total_is_measured_but_never_gated`,
`::test_spot_gate_is_wired_into_the_spot_scan_path`).
