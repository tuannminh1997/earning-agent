# Testing — single-TP choice, structure packet, Reviewer policy, flat-close classification

**Validates**: [AD tp_labels](../AD/tp_labels.md), [AD analyze_prompts](../AD/analyze_prompts.md),
[AD analyze_config](../AD/analyze_config.md), [AD analyze_llm](../AD/analyze_llm.md),
[AD trading_plan_validator](../AD/trading_plan_validator.md),
[AD trading_packet](../AD/trading_packet.md),
[AD trading_pnl](../AD/trading_pnl.md), [AD trading_protection](../AD/trading_protection.md),
[UD pnl_calculation](../UD/pnl_calculation.md),
[UD spot_flow](../UD/spot_flow.md).

## `tests/test_tp_choice_and_structure.py`
| id | given → when → then |
|---|---|
| tp1-choice-whole-position | `muc_tieu_chot="TP1"` → `plan_tp1_share(plan) == 1.0` (100 % exits at TP1) |
| tp2-choice-whole-position | `muc_tieu_chot="TP2"` with a real `tp2` → `plan_tp1_share == 0.0` (100 % exits at TP2) |
| choice-parsing | `"tp2"`, padded/lowercase values normalise to `TP2` |
| no-tp2 / missing-or-unknown | no TP2 → 1.0; missing/unknown choice falls back to TP1 |
| validator-choice | valid TP1/TP2 passes; missing is accepted for compatibility; an explicit wrong value is refused; `TP2` without a `tp2` price is refused |
| rolling-extremes-removed | `FUTURES_HH_LL_SPEC` has no `hh_15m_12/24` / `ll_15m_12/24`; keeps `15m 48`, `1H 24/48`, `4H 18` |
| structure-block | `structure_swing_block` prints confirmed swings + nearest unbroken boundaries; a live (unclosed) candle cannot move a printed swing; no price → no block |
| both-prompts | futures + spot system prompts require the structure block, SL outside the swing, Room-to-Run TP1/TP2 and the single `muc_tieu_chot` choice |

## `tests/test_reviewer_and_tp2_policy.py`
| id | given → when → then |
|---|---|
| prompts-separate-tp2-from-choice | `tp2` is an objective structural map independent of `muc_tieu_chot`; `bang_chung.tp2` is explained even when numeric `tp2` is `null`; lazy-null policy present |
| reviewer-hard-rule | `_REVIEW_HARD_RULES` has `invalid_level_geometry` only (no `trend_conflict`) |
| reviewer-frames | Reviewer payload renders Futures (`15m/1H/4H`), Spot default (`1H/4H/1D`), Spot short (`15m/1H/4H`) roles dynamically |
| reviewer-questions | 5 scored questions remain, frame wording dynamic (`{context}/{structure}/{trigger}`) |
| reviewer-wrapper | `_review_plan_if_enabled` accepts optional `roles` and forwards it |
| validator-tp2-policy | null `tp2` + justification + TP1 exit accepted; TP2 exit without `tp2` refused |

## `tests/test_flat_close_classification.py`
| id | given → when → then |
|---|---|
| manual-close | flat futures plan with no own algo trigger → `MANUAL`, real `close_price`, real PnL from closing `userTrades`, `pnl_order_ids` |
| tp-hit | own TP algo FINISHED → `TP1`, `tp1_filled=1`, PnL recorded |
| orphan-tp | old/deleted plan's FINISHED `…-tp2` closed the position → `ORPHAN_TP`, real PnL |
| stale-futures-algos | old-plan algos on the symbol cancelled; live-plan and non-bot algos kept; other symbols untouched |
| unattributed-flat | no fills/algo → `reason=None` (caller keeps `RECOVERY_POSITION_FLAT`) |
| close-message-labels | `MANUAL`/`SL`/`ORPHAN_TP` render the mapped Vietnamese labels + `PnL` in USDT only |
| spot-manual | Spot SELL outside the bot → `MANUAL`, inventory-replay PnL + close price |
| spot-orphan | old plan's `spot-…-tp` sold the coins → `ORPHAN_TP` |
| stale-spot-ocos | old bot OCO lists cancelled, live plan list + user list kept |
| ensure-spot-flat-close | protection missing + `-4164` + `free < min_qty` → `ensure_spot_protection` closes the plan with `MANUAL`/PnL and `settled=1` |

## Frontend tests
`miniapp/src/test/tp-ratio-removed.test.ts` — the Config Drawer has no "Tỷ trọng TP1" field /
slider / payload field; the Agent Card has no TP-ratio config cell and renders ONE `TP` cell;
drawer still saves the other fields.

`miniapp/src/test/agent-card.test.tsx` — single TP leg status, R/R computed from Entry/SL/chosen
TP (`1:x.xx`), R/R follows TP2 when `tpRatio` is 0 and stays neutral (not money), config cells
without "Tỷ trọng TP1".

`miniapp/src/test/predictions-scroll.test.ts` — scroll pinning source contract (composer
focus/touch, sentinel, viewport `resize` only + shell height reset).

## Commands
```bash
python -m pytest tests/test_tp_choice_and_structure.py tests/test_reviewer_and_tp2_policy.py \
                 tests/test_flat_close_classification.py -q
cd miniapp && npx vitest run src/test/tp-ratio-removed.test.ts src/test/agent-card.test.tsx \
                            src/test/predictions-scroll.test.ts
```
