# UD — isolated margin top-up (pump ONCE, up to the target frozen at entry)

**AD refs**: [trading_protection](../AD/trading_protection.md), [execution_orders](../AD/execution_orders.md),
[capital_needs](capital_needs.md), [capital_reserved_fallback](capital_reserved_fallback.md),
[futures_flow](futures_flow.md)

## Signature
```python
_futures_topup_isolated_margin(user_id: int, keys: tuple[str, str], plan_id: str) -> dict
_set_plan_margin_target(user_id: int, plan_id: str, target: float, allow_lower: bool = False) -> None
_set_plan_topup_state(user_id: int, plan_id: str, attempts: int, error: str, next_at: str = "") -> str
reconcile_margin_funded_flags(user_id: int | None = None) -> dict
```
`trading/protection.py` → `{"plan", "topped", "reason", "closed", "target", "held", "ambiguous"}`
and `reconcile_margin_funded_flags` → `{"plans", "cleared", "kept", "skipped"}`.

## The rule (owner)
A futures entry fills with volume `C` (e.g. 100). The bot tops the margin up by the reserve
`required − C` (e.g. 80) so the position holds `required` (180). **That is the whole intent:**
pump exactly once, up to the target computed AT ENTRY, then never again — even when the
position later goes into loss.

The old behaviour sized the shortfall on **equity** (`isolatedWallet + unRealizedProfit`) and
`reconcile_margin_funded_flags` cleared `margin_funded` whenever `equity < target`. Every loss
tick therefore re-derived a bigger shortfall and re-pumped: `isolatedWallet` climbed
140 → 208 in production. The owner explicitly rejects that "feed the loss" behaviour.

## Target — frozen at entry, never re-derived from the config
```
C        = auto_scan_signals.qty / auto_scan_signals.leverage     # qty is NOTIONAL (C × L)
L        = the ENTRY leverage stored on the row at placement
target   = auto_scan_signals.margin_target                        # written ONCE at placement:
         = required_balance_usdt(C, L, "futures")                 #   C × max(1, L × 0.05)
```
* `margin_target` is written by `core/analyze_scan._auto_execute_plan` through
  `_upsert_intent(margin_target=…, leverage=…)` when the plan is created, with **write-once**
  SQL (`CASE WHEN COALESCE(margin_target,0)>0 THEN margin_target ELSE …`): a replayed placement,
  a recovery write or a config edit after funding can never move it.
* `auto_scan_signals.leverage` is the **ENTRY leverage**, also written once by `_upsert_intent`
  (`CASE WHEN COALESCE(leverage,0)>0 THEN leverage ELSE …`). The top-up reads the target
  leverage from the LEDGER and never from `_auto_scan_order_cfg` / the agent card: a legacy row
  (stored notional 2000, `leverage = 0`) whose agent card was later changed to the x5 preset
  used to be re-derived as `2000/5 × 1.35 = 540` (or 400) instead of 140, and the pump fired
  300 into the position (F2).
* Rows written before those columns existed (`margin_target = 0`) get the target derived from
  `qty`/`leverage` (the stored ENTRY leverage) once and immediately stored
  (`_set_plan_margin_target`, same write-once guard), so the target is immutable from the first
  top-up attempt onwards.
* **No target, no pump.** When `margin_target = 0` **and** the entry leverage is unknown
  (`0`/NULL) the top-up REFUSES to invent one: `[TOPUP_NO_TARGET] plan=… margin_target=0
  leverage=0 qty=…` is logged, nothing is posted and `margin_funded` stays `0` (the reserve is
  still in the wallet, so every capital layer keeps counting it).
* A **PARTIAL fill** (`executed_qty < ordered coins`) targets the requirement of the FILLED
  size only — see below.
* At x20 with `C = 100`: `target = 100 × max(1, 20 × 0.05) = 100` (no pump needed); at x30 with
  `C = 100`: `target = 100 × 1.5 = 150` (pump `50`).

## Algorithm
```
1. read the plan row (symbol, direction, qty, leverage, entry_price, executed_qty,
   margin_target, margin_funded, topup_attempts, topup_next_at)
   -> "không thấy plan" when missing
2. margin_funded = 1  ->  RETURN immediately: "đã bơm đủ trước đó (margin_funded=1) → không bơm lại"
   (no exchange read at all: a loss must not even re-derive a shortfall)
3. target:
     PARTIAL entry (executed_coins < qty/entry_price × (1 − 1 %))
                     -> required_balance_usdt(executed_coins × price / L, L)   # F8
     else margin_target > 0            -> margin_target
     else entry leverage ≥ 1, C > 0    -> required_balance_usdt(C, L)
     else                              -> "[TOPUP_NO_TARGET] plan=…" + RETURN (margin_funded=0)
   -> "không có mục tiêu vốn …" when it cannot be computed
   the derived/partial target is frozen NOW (write-once; the partial repair may only LOWER it)
4. skip unless get_futures_margin_type == "isolated"   -> "không phải ISOLATED → bỏ qua bơm vốn"
5. positionRisk read of the plan's side -> (equity, isolatedWallet, |positionAmt|)
   held = max(0, isolatedWallet)                        # MEASURED on EVERY tick
   need = round(max(0, target − held), 8)               # THE pump amount
6. need <= 0  -> nothing to pump: _mark_margin_funded + topup state reset, NO POST (F3)
                 reason "đủ vốn (giữ H ≥ mục tiêu T)"
7. topup_next_at in the future -> MEASURE but do NOT post (reason "chờ backoff (lần n, tới …)")
8. otherwise ONE POST /fapi/v1/positionMargin (type=1) with `need` — exactly one per plan per
   tick, never a retry loop, never a `time.sleep` in the protection tick:
     success      -> _mark_margin_funded (margin_funded=1), topup state reset (0, "", ""),
                     topped = need, reason "bơm đủ 80.00 (giữ 100.00 → mục tiêu 180.00, x20)",
                     one immediate re-read FOR THE LOG ONLY, then RETURN
     AMBIGUOUS    -> "-1000" / RequestException raised AFTER the request left the process:
                     "[TOPUP_AMBIGUOUS] plan=… target=… held=… need=… lần n (…)",
                     topup_attempts += 1, topup_next_at = now + backoff, margin_funded STAYS 0,
                     reason "kết quả bơm KHÔNG XÁC ĐỊNH (lỗi mạng) → không gửi lại, tick sau
                     đo lại". NOTHING is re-posted in this tick (F1)
     REJECTED     -> "[TOPUP_FAILED] plan=… target=… held=… (thiếu N, lần n, backoff tới …: …)",
                     topup state persisted, _clear_margin_funded(reason="topup failed"),
                     reason "thiếu tiền bơm N USDT → giữ nguyên vị thế"
```

### Why the pump is a MEASURED transfer (F1)
`signed_request` wraps every `requests.RequestException` as `ExecutorError(-1000)`
(`execution/market.py`) **after** the request left the process; the margin POST of
`add_isolated_position_margin` (`execution/orders.py`) can therefore have moved the money
while the answer never arrived. The old code re-posted the same `need` up to 5 times:
target 180, held 100 → the first POST lands but times out → attempts 2-5 post 80 again →
`isolatedWallet` = 340, then latched. Now an ambiguous POST is never repeated in the same tick;
the NEXT tick re-reads `isolatedWallet` (180) and latches without posting.

## The pump amount and the general case
`need = max(0, target − isolatedWallet_of_this_tick)`:

| `isolatedWallet` at fill (`C = 100`, `L = 20`, `target = 180`) | pump |
|---|---|
| `C` (the normal case, e.g. 100) | `target − C` = 80 |
| `C/2` (e.g. 50) | `target − 50` = 130 |
| `target + 10` (position already over-collateralised, e.g. 190) | `0` — nothing is posted, the plan is latched |
| a position already in loss before the pump | still `target − isolatedWallet`; the unrealised loss is NOT funded |
| a **half-filled entry** (50 % of the order, remainder cancelled) | the target itself is halved: `required_balance_usdt(C/2, L) = 90` → pump 40 (F8) |

## Partial fill (F8)
`core/analyze.py` cancels the entry remainder (`_watch_futures_entry_and_protect` →
`cancel_futures_entry_remainder`) and persists the really-filled quantity in
`auto_scan_signals.executed_qty` (COINS). The top-up then compares it with the ordered coins
(`qty / entry_price`, 1 % tolerance for the exchange's stepSize floor) and targets

```
filled_capital = executed_qty × entry_price / L
target         = required_balance_usdt(filled_capital, L) = filled_capital × max(1, L × 5 %)
```

which is frozen with `_set_plan_margin_target(..., allow_lower=True)` (only ever a DOWNWARD
correction). Pumping the full reserve into a half position over-collateralised the wrong size
and made the capital layer reserve money that was never needed.

## Pre/postconditions
* Pre: the entry is filled (fully or partially); the symbol is ISOLATED; the row carries — or
  yields from its own ENTRY leverage — a positive `margin_target`.
* Post: at most **one successful POST for the life of the plan** — `margin_funded=1` is the
  latch, and every later invocation returns before touching the exchange.
* Post: `margin_funded=0` means the reserve is still in the wallet (pump never landed, outcome
  ambiguous, or no position yet), so the capital layer keeps counting it.
* Post: at most **1 POST per plan per tick**, and no sleep anywhere in the path (F12).
* `positionAmt` is not modified by a top-up (only `isolatedWallet`, i.e. the liquidation price
  moves away).

## The flag lifecycle (`margin_funded`) — the "pump once" latch
```
                     ┌───────────────────────────── _mark_margin_funded (1)
   new plan ─────────┤   after the ONE successful POST, or when the position already holds
   margin_funded=0   │   the target on the measured read (WITHOUT a POST — F3)
                     │
                     ├─ _futures_topup_isolated_margin: definitively REJECTED POST -> 0
                     │     (the reserve is still in the wallet, keep counting it; a retry is
                     │      scheduled by topup_next_at, never in the same tick)
                     └─ reconcile_margin_funded_flags: POSITION GONE               -> 0
                           (readable payload without this coin / explicit flat row:
                            closed by hand, liquidated, isolated margin withdrawn)
```
**A position that still exists NEVER clears the flag — not at equity 0, not at any loss.** That
is the money fix: clearing on `equity < target` re-armed the pump on every protection tick.
An AMBIGUOUS pump also leaves the flag at 0 (the money may or may not be inside the position,
so the reserve keeps being counted until the next measurement).
`reconcile_margin_funded_flags` also never scans terminal plans (its SQL takes only live
`intent_status` values), so a closed plan is out of the set by construction. An **unreadable**
positionRisk keeps the flag (`skipped`) — the conservative direction
([capital_reserved_fallback](capital_reserved_fallback.md)).

The reserve itself is untouched by all of this: `core/analyze_capital` keeps reserving the
**current equity** of a funded position, so a losing position still reports `reserved = equity`,
`need = required − equity` in the capital drawer ([capital_needs](capital_needs.md)).

## Retry state and backoff (F12)
| column | meaning |
|---|---|
| `auto_scan_signals.topup_attempts` (`INTEGER NOT NULL DEFAULT 0`) | consecutive failed POSTs (0 = none / the last one succeeded) |
| `auto_scan_signals.topup_last_error` (`TEXT`) | last failure text (`ambiguous: …` for a lost response) |
| `auto_scan_signals.topup_next_at` (`TEXT`) | ISO instant before which the plan must NOT post again (`''` = no backoff) |

Backoff = `30 s → 2 min → 10 min` (capped, `_TOPUP_BACKOFF_SECONDS`). The gate applies to the
**POST only**: every tick still reads `isolatedWallet`, so a plan whose wallet reached the target
latch on the spot and drops its backoff. The old code retried 5× with `time.sleep(2)` inside the
10 s protection loop, which blocked the protection of EVERY user while one plan could not be
funded.

## Invariants (money)
1. `topped = max(0, target − isolatedWallet_of_this_tick)` — never more, never re-derived from
   equity, and never posted twice for the same measurement (one POST per tick).
2. A successful pump sets `margin_funded=1` and the next call posts **nothing**; `margin_target`
   is never rewritten by the top-up (except the partial-fill DOWNWARD correction).
3. A failed pump keeps `margin_funded=0` (reserve counted by every capital layer) and never
   removes TP/SL and never market-closes a healthy position — the older "close on failure"
   behaviour was deliberately removed.
4. `capital` is derived by dividing the notional by the ENTRY leverage; using the raw notional
   or the CURRENT config leverage would over-request (2000 × 1.8 = 3600, or 2000/5 × 1.35).
5. An ambiguous POST (network error after the request was sent) is treated as "the money may
   have moved": no repeat in the same tick, flag stays 0, next tick measures.
6. Closing happens only in the deferred paths (`EMERGENCY_CLOSE_PENDING` / protection repair),
   never from the top-up itself.

## Error behaviour
* positionRisk unreadable → `reason = "đọc positionRisk lỗi: …"`, nothing posted, position
  untouched.
* `add_isolated_position_margin` returning `{"ok": False}` → definitive rejection (backoff +
  `[TOPUP_FAILED]`); raising `ExecutorError(-1000)` (or any `requests` network error) →
  AMBIGUOUS (backoff + `[TOPUP_AMBIGUOUS]`, no second POST, flag stays 0).
* Hedge mode: `pos_side = direction`, one-way: `"BOTH"` (`executor._detect_hedge`).
* The function never raises out of the recovery loop; the caller logs the returned `reason`.

## Call sites
`trading/recovery.py` (after a confirmed futures fill), `core/analyze.py`
(`_watch_futures_entry_and_protect` and `_repair_cancelled_futures_leg` — the latter is safe
because a funded plan returns before any exchange call).
`scheduler/symbol_control.job_futures_protection` runs `reconcile_margin_funded_flags()`.

## Tests
`tests/test_margin_topup_once.py` — the owner's rule, exhaustively:
* `test_pump_is_required_minus_the_wallet_at_fill` — matrix `L ∈ {1,5,10,20,30,50,125}` ×
  `C ∈ {50,100,200}` × `isolatedWallet` at fill `∈ {C, C/2, C+10}`: the pump equals
  `max(0, C × max(1, L × 0.05) − held)`, at most ONE post, `margin_funded=1`, target unchanged;
* `test_funded_position_in_loss_never_pumps_again` — every `L × C`: equity at 30 % of the target
  → zero posts and `reconcile_margin_funded_flags` keeps the flag;
* `test_failed_pump_is_one_post_per_tick_with_backoff` — 1 POST per tick, no `time.sleep`,
  `topup_next_at` grows 30 s → 2 min → 10 min (cap), `margin_funded=0`, and `capital_needs` still
  asks the wallet for `required − equity`;
* `test_config_change_after_funding_does_not_move_the_target` — qty 100 → 200 (+ a replayed
  `_upsert_intent` carrying 300) leaves `margin_target` at 150 and posts nothing;
* `test_closed_position_clears_the_flag_and_never_pumps` — the reconcile clears the flag and the
  next top-up posts nothing;
* `test_pump_amount_ignores_the_unrealised_profit`, and
  `test_legacy_row_without_margin_target_derives_and_freezes_it`;
* **F1** `test_lost_response_posts_once_and_the_next_tick_measures_and_latches` — `L ∈
  {30,50,125}` × `C`: the POST is applied and the answer lost → exactly one POST, `ambiguous`,
  `margin_funded=0`, `topup_next_at` set; the next tick measures the target and latches WITHOUT posting;
* **F2** `test_legacy_row_without_entry_leverage_refuses_to_pump` (`margin_target=0`,
  `leverage=0`, every config leverage) → `[TOPUP_NO_TARGET]`, no pump, flag 0;
  `test_legacy_row_uses_the_entry_leverage_not_the_current_config` (`L × C`, config pinned at
  x5) → target = `C × max(1, L × 0.05)`; `test_legacy_row_pins_the_x5_preset_scenario` →
  150 / pump 50 at x30, not 600;
* **F3** `test_already_funded_legacy_row_latches_without_posting` (`L × C`) — `held ≥ target`
  with `margin_target=0` → latch + freeze, zero POSTs;
* **F8** `test_partial_fill_targets_only_the_filled_size` (`L × C` × fill 50 %/25 %) — the target
  is the requirement of the FILLED capital, one POST of `target − held`;
  `test_full_fill_is_not_mistaken_for_a_partial_one` — a stepSize floor is not a partial fill;
* `test_upsert_intent_persists_the_entry_leverage_once` — the leverage column is write-once.

`tests/test_margin_topup.py` (`test_topup_target_uses_capital_not_notional`,
`test_topup_failure_keeps_the_position_open`,
`test_failed_pump_makes_one_post_and_no_sleep`, `test_unknown_entry_leverage_never_pumps`,
`test_topup_passes_api_key_and_secret_to_detect_hedge`), `tests/test_margin_topup_paths.py`,
`tests/test_capital_invariant.py` (`test_topup_latches_after_the_one_pump_even_when_the_wallet_read_lags`,
`test_topup_pumps_target_minus_wallet_not_equity`,
`test_reconcile_keeps_margin_funded_when_the_position_is_in_loss`,
`test_reconcile_clears_margin_funded_when_the_position_is_gone`).
