# UD — Capital invariant (`reserved + need ≡ required`)

**Owner mindset, written as a spec.** One *commitment* = one `(user, market, symbol)`.
The owner asks one question of the app: *"for this commitment, how much money does my wallet
still have to hold, given that the exchange already holds part of it?"* Every capital
layer (agent enable gate, config save, scan preflight, Mini App card) must answer that one
question with one number.

**AD refs**: [analyze_capital](../AD/analyze_capital.md), [execution_executor](../AD/execution_executor.md),
[analyze_agent](../AD/analyze_agent.md), [api_readers](../AD/api_readers.md),
[trading_protection](../AD/trading_protection.md).
**UD refs**: [capital_needs](capital_needs.md), [capital_reserved_fallback](capital_reserved_fallback.md),
[margin_topup](margin_topup.md), [agent_wallet_lock](agent_wallet_lock.md),
[agent_enable_gate](agent_enable_gate.md), [config_save_validation](config_save_validation.md).
**Property tests**: [test_capital_invariant](../../tests/test_capital_invariant.py).

---

## 1. Definition

For every commitment `(user, market, symbol)`:

| symbol | meaning | code |
|---|---|---|
| `C` | the **capital** the user configured: `miniapp_agent_settings.qty` (USDT of margin, *not* notional) | `trading/autoscan.py` |
| `L` | leverage (`max(1, ·)`, Futures missing/0 → 20, Spot always 1) | `core/analyze_capital.py` |
| `required` | `required_balance_usdt(C, L, market)` = `C × max(1, L × 5 %)` (Futures) · `C` (Spot) | `execution/executor.py`, `FUTURES_BALANCE_RISK_PCT = 0.05` |
| `entry_margin` | the **initial margin the entry order locks** = `notional / max(1, L)` = `C`, for **every** `L`; persisted on the ledger row at placement | `auto_scan_signals.entry_margin` → `core/analyze_capital.py` |
| `held` | what the **exchange really holds** for that commit right now (money, not configuration) | § 2 |
| `reserved` | `min(held, max(required, isolatedWallet))` — the part of the requirement that is already funded | `core/analyze_capital.py` |
| `need` | `max(0, required − held)` — what the **wallet must still hold** | `core/analyze_capital.py` (`capital_preview_need`) |
| `total` | `Σ need` over the session's symbols | `core/analyze_capital.py` |

**INVARIANT**

```
reserved + need ≡ required            (within 1e-6)
reserved == what the exchange actually holds   (capped at `required`)
```

* `reserved` is capped at `required` on purpose: equity **above** the requirement is unrealised
  profit, not reserve — it can never make `need` negative, it is not money the bot may spend on
  another commitment.
* `need ≥ 0` and `need ≤ required` always. A committed symbol can never contribute `0` while the
  exchange holds nothing, and can never contribute more than its own requirement.
* `reserved` may only be `> 0` for a symbol that has a live/committed intent
  (`_symbols_with_live_order` / `_symbols_user_controlled`) — a symbol with no plan contributes
  its full `required`.
* The **wallet comparison** is `total` against the *free/available* balance, never against a
  total/wallet-equity figure (`execution/executor.py` Spot `balances[].free` Futures
  `availableBalance`).

### Units (the one convention every layer must share)

`auto_scan_signals.qty` is the **notional** of the order = `C × L` (`core/analyze_scan.py`), while `miniapp_agent_settings.qty` is the **capital** `C`. `auto_scan_signals.entry_margin`
is that same notional divided by the leverage — the **money** the exchange locks for the entry,
which is why the isolated margin top-up divides the ledger qty by the leverage before applying the
same `required` formula (`trading/protection.py`) and why a resting entry order's initial
margin is `notional / L = C`, **not** a fixed ratio of `required`.

---

## 1b. The gate table (A1–A4, B1–B4, C1–C3, D1)

Every rule the owner's fix package added, in the order a plan meets them. **All of them are
SKIP-only**: none resizes a plan, none adds a REST call to a scan cycle, none touches the money
invariant of §1 — a skipped slot simply never becomes a commitment.

| id | gate | rule | outcome when violated | code |
|---|---|---|---|---|
| **A1** | SL buffer | **REMOVED** — no volatility veto any more; buffer = `clamp(ATR7(4H)%, 3 %, 6 %)` feeds A2 only, and the whole buffer is temporarily OFF (`SL_BUFFER_ENABLED=False`) | never skips | `trading/plan_gates.py` |
| **A2** | widen only | `SL_final = model_SL ∓ buffer` — only ever **wider**; TP1/TP2 untouched, `sl_original` kept (no-op while the switch is off) | (applies; never tightens) | `trading/plan_gates.py` |
| **A3** | SL budget | **REMOVED** — `SL_total%` is telemetry only, never a SKIP | telemetry | `trading/plan_gates.py` |
| **A4** | ATR unreadable | `buffer = 4 %` fallback (logged once); only used by A2 when the switch is ON | (fallback) | `trading/plan_gates.py` |
| **B1** | requirement | `required = C × max(1, L × 5 %)` — `notional × 5 % ⇒ liquidation ≈4.5–4.6 %` (paired with `FUTURES_MAX_SL_DISTANCE_PCT = 0.045` before placement) | (defines the wallet demand) | `execution/executor.required_balance_usdt` |
| **B2** | credentials | a credential never appears in a URL / query string (GET whitelist) | request refused | `api/server`, pinned by `Testing/test_miniapp_input_validation.md` |
| **B3** | wallet vs `required` | the wallet must cover `required` with the **real `SL_total`** behind it; a shortfall **DROPS** the plan (never 70 %, never a smaller size) | **SKIP** the slot | `core/analyze.py` `_futures_plan_preflight` |
| **B4** | write endpoint | strict body validation: unknown/extra fields are rejected **before** any exchange call | request refused | `api/server`, pinned by `Testing/test_miniapp_key_secrecy.md` |
| **C1** | trend filter | **REMOVED** — the planner may fade the higher-timeframe structure (`trend_line` is `None` on every verdict; `trend_conflict` + `structure_4h` survive as telemetry) | — | `trading/plan_gates.py` |
| **C2** | reviewer veto | reviewer must answer **PASS/REJECT** (never REDUCE); its only hard rule is `invalid_level_geometry` (SL/TP geometry audit). The old trend-conflict and ATR vetoes were removed. A REJECT refuses even a 50/50 score; a missing answer is not an error | plan **refused** (`reviewer` stage) | `core/analyze_llm.py` |
| **C3** | entry chase | **REMOVED** — an entry far from EMA20(1H) no longer refuses a plan (`entry_chase` is `None` on every verdict; the helper survives for replay/tests) | — | `trading/plan_gates.py` |
| **E1** | plan already invalid | a tick is re-read **at placement time** (never the pre-LLM snapshot) and compared with `sl_original`: SHORT above it / LONG below it ⇒ the plan's own invalidation level is crossed ⇒ **SKIP** the slot. A tick that cannot be read never blocks (fail-open; the exchange-side stop still protects) | **SKIP** the slot | `core/analyze.py` `_plan_invalidated_at_placement` / `_live_price_at_placement`, called in BOTH scan paths before `_auto_execute_plan` |
| **D1** | silence | a skipped slot sends **no Telegram** message; only a plan that passed **every** gate is announced; the reason goes to `auto_scan_logs` + one `[SCAN_SKIP] …` line | (applies to every row above) | `core/analyze.py` |

Order in `core/analyze.py::_auto_scan_futures`: planner → validator → **A2, A4**
(`_evaluate_futures_plan_gates`) → C2 verdict persisted (`reviewer_verdict` /
`reviewer_reason`, `core/analyze_store.py` schema) → **B3** `_futures_plan_preflight` →
**E1** live-tick invalidation re-check → place → the Telegram message. `B2`/`B4` guard the Mini App
endpoints, not the scan.

### The SPOT variant of the same table (S1/S2)

The spot agent runs the **same** gates through `plan_gates.evaluate_spot_plan`
(`core/analyze.py::_evaluate_spot_plan_gates`, called from `auto_scan_symbol_for_user`),
with no liquidation rules:

| id | gate | futures | spot | why |
|---|---|---|---|---|
| **S1** | SL buffer | `clamp(ATR7(4H)%, 3 %, 6 %)`, **no SKIP**, currently OFF (`SL_BUFFER_ENABLED=False`) | short: same 4H math · long: `clamp(ATR7(1D)%, 10 %, 20 %)`, **no SKIP**, currently OFF | every volatility veto was removed; the buffer only widens the stop when enabled |
| **A3** | SL budget | **REMOVED** — `SL_total` is telemetry on both markets (`sl_total_gated` stays `False`); no limit is compared | — | `trading/plan_gates.py` |
| **C1** | trend filter | **REMOVED** (both markets) | — | the planner reads the same structure from the packet |
| **C3** | entry chase | **REMOVED** (same both markets) | — | the planner targets the structure the packet shows; in a vertical move that is far from the 1H EMA by construction |

A spot gate SKIP is the same silent skip as a futures one (D1): no order, no row, reason in
`auto_scan_logs`, one `[SCAN_SKIP] …` line. `required` for spot stays `C` (there is no leverage),
so the money invariant of §1 is untouched by S1/S2. The C2 reviewer verdict/reason are persisted
on the ledger row for spot exactly like futures; `required` for spot is unchanged.
`FUTURES_BALANCE_RISK_PCT = 0.05`, so the funding relation is `required = C × max(1, L × 5 %)`
(see [capital_needs](capital_needs.md)).

Ledger/audit columns added by C2 on `auto_scan_signals` (`core/analyze_store.py` migration):

| column | values | meaning |
|---|---|---|
| `reviewer_verdict` | `PASS` / `REJECT` / `ERROR` / `OFF` | what the reviewer said (`OFF` = `PLAN_REVIEWER=0`, `ERROR` = fail-closed path) |
| `reviewer_reason` | text (≤240 chars) | the veto reason, or `total=NN/50` for a scored PASS |

A REJECTed or gate-skipped plan has **no row at all** (nothing was placed); its only trace is the
`auto_scan_logs` reason. The two columns therefore describe plans that really were placed.

**Replay**: `scripts/replay_gates.py` re-applies A2 + A4 to an export of closed plans
(offline, cached klines, no DB) and prints the SKIP reason or the resulting `SL_total` plus the
PnL of the surviving set — the only way to ask "what would these gates have refused?". The replay
is **futures only**: the live DB has no closed spot plans yet, so the spot variant (S1/S2) cannot
be replayed and is covered by unit tests instead (`tests/test_plan_gates.py`).

---

## 2. The state table

`required`, `reserved` and `need` for one commitment, by the state of its **newest live plan**
(`_capital_ledger_fill_states`, `core/analyze_capital.py`) and of the exchange.
`held` is what the exchange really holds — `reserved` must equal it (capped at `required`).

| # | state | `held` (exchange) | `reserved` | `need` | code | pinned by |
|---|---|---|---|---|---|---|
| 1 | **no plan** | nothing | `0` | `required` (wallet holds 100 %) | `_capital_reserved_map` never sees the symbol | `test_capital_reserved.py::test_without_live_orders_full_requirements_are_counted`; matrix `none × L × market` |
| 2 | **LIMIT unfilled** (`entry_accepted`, `order_status=NEW`) | volume/margin locked by the resting entry = `C` | `C` | `required − C` | entry margin from the ledger column `auto_scan_signals.entry_margin` (`_capital_ledger_entry_margins`) | `::test_pending_entry_contributes_its_uncovered_reserve`, `::test_pending_limit_entry_still_reserves_the_entry_margin`, `::test_ledger_entry_margin_is_the_reserve_at_every_leverage`; matrix `pending × L` |
| 3 | **filled, not topped up** (or top-up failed) | the entry margin inside the position = `C` | `C` | `required − C` (the reserve is still in the wallet) | equity branch (funded flag 0 → no extra rule) | `::test_filled_but_not_topped_up_still_reserves_the_entry_margin`; matrix `filled_not_topped × L` |
| 4 | **partial fill** (`executed_qty > 0`, not fully filled, `margin_funded=0`) | filled part's margin **+** the margin the unfilled remainder still locks = whole entry margin `C` | `max(equity, C)` | `required − C` | + `_capital_ledger_fill_states` (`partial`) | `::test_partial_fill_reserves_the_whole_entry_margin`, `::test_partial_fill_without_position_risk_row_keeps_the_entry_margin`; matrix `partial × L` |
| 5 | **filled + topped up** (`entry_filled`/`FILLED` **and** `margin_funded=1`, equity ≥ `required`) | `required` (the top-up landed) | `min(required, equity)` = `required` | `0` | + `_capital_ledger_fill_states` (`funded`) | `::test_filled_and_funded_position_reserves_its_equity`, `::test_margin_topup_marks_the_plan_funded_and_unblocks_the_next_agent`; matrix `filled_topped × L` |
| 6 | **position at loss** (funded, equity below `required`) | `equity = required − loss` | `min(required, equity)` = equity | `required − equity` = **the shortfall the wallet must hold** | (**fixed** — was clamped up to `required`, HOLE 2) | matrix `filled_topped_loss × L` |
| 7 | **position at profit** (funded, equity `> required`) | equity `> required` | `required` (capped) | `0` (100 %+) | | matrix `filled_topped_profit × L` |
| 8 | **closing** — `order_status='closing'` (the only spelling any writer produces; `intent_status` stays `recovery_required`, A7) | being returned by the exchange | `0` — not committed | `required` | `_CAPITAL_COMMITTED_INTENT_STATUSES` **plus** `_CAPITAL_NOT_CLOSING_SQL` appended to every committed-plan query | `::test_a7_closing_writer_releases_the_coins_requirement` (drives the REAL writer), `::test_closing_plan_is_not_counted_as_committed` (legacy intent) |
| 9 | **user_controlled** (the user unchecked the agent, L17) | whatever is left inside the position the bot no longer manages | `required` | `0` | `fully_reserved=user_controlled - committed` | `::test_user_controlled_plan_contributes_nothing` |
| 9b | **user_controlled, agent being RE-ENABLED** (`always_count`) | the live hold of the released order/position (`min(required_new, equity)`) | that hold | `required_new − hold` | `released` set of `_capital_reserved_map` (**fixed**, HOLE 10) | `::test_hole_user_controlled_re_enable_double_counts` |
| 10 | **agent switched OFF** | — | excluded from the total (spends nothing) | `0` (dropped) | `_disabled_agent_symbols` `capital_needs` | `::test_spot_disabled_agent_plan_is_not_counted_so_the_save_is_allowed`, `::test_futures_disabled_agent_plan_is_not_counted` |
| 11 | **spot, no plan** | nothing | `0` | `C` | `required_balance_usdt` Spot = `C` `executor.py` | `::test_spot_requirement_is_plain_qty`; matrix `spot-none` |
| 12 | **spot, quote locked by an open order** | the locked quote = order qty | locked qty | `required − locked` | `_spot_open_order_locked` `_capital_reserved_map` | `::test_spot_requirement_is_plain_qty` (2nd half); matrix `spot-pending` |
| 13 | **filled + funded, position GONE** (readable positionRisk, no row for the coin) | nothing (closed by hand / liquidated / margin withdrawn) | `0` | `required` | `_capital_reserved_map` "vanished" branch (**fixed**, HOLE 3) + the write-side `trading/protection.reconcile_margin_funded_flags` | `::test_hole_margin_funded_never_cleared`, `::test_reconcile_clears_margin_funded_when_the_position_is_gone` |
| 14 | **spot, partially filled** | the quote the **resting remainder** still locks = `C × (1 − filled)` | that remainder | the rest of `C` | `_spot_open_order_locked` returns `qty − executed_qty × entry_price`, i.e. the quote **still resting** (**fixed**, HOLE 6) | matrix `spot-partial`, `::test_spot_partial_fill_reserves_only_the_resting_quote` |

Row 5/6 note (`funded_partial`): a plan whose entry **never fully filled** but was topped up by
hand (`margin_funded=1`, the `funded_partial` element of `_capital_ledger_fill_states`) keeps `reserved = required`: the
position is *smaller* than the commitment, so its equity cannot be compared with the whole
requirement (`::test_partial_fill_manually_funded_contributes_nothing`). Only a **fully filled**
funded position is judged by its equity — that is exactly the HOLE 2 rule.

Symbols of an agent beyond the admin `agent_count` quota never spend money
(`_session_capital_symbols`) — they are not part of the invariant's domain.

---

## 3. The three refinements

The definition above is the base invariant. Three refinements decide whether "100 %" is
honest; each one is a separate contract.

### R1 — compare against the FREE / available balance

The demand `total` is compared with money that can actually fund a new order, never with a
wallet-equity figure:

* Spot: `balances[].free` for USDT (`execution/executor.py`).
* Futures: `availableBalance` (incl. the per-asset fallback).
* `verify_order_balance` raises `-2019` when `available < required` and never accepts
  unreadable account data.

### R2 — use EQUITY (not margin) for the wallet reserve once a position exists

Isolated margin is not the current money left inside a losing position:
`equity = isolatedWallet + unRealizedProfit` (`execution/executor.py::futures_position_holdings`).
A position at a loss therefore holds **less** than its initial margin, so the **capital layer**
(`core/analyze_capital.py`) reserves `min(required, equity)` and asks the wallet to hold the
shortfall `required − equity` (row 6, HOLE 2 closed). By contrast, the isolated-margin **top-up**
(`trading/protection._futures_topup_isolated_margin`, see [margin_topup](margin_topup.md)) pumps
`max(0, margin_target − isolatedWallet)` **once** at fill and keeps `margin_funded=1` even in loss
so the bot never feeds a losing position.

### R3 — fee buffer + round UP (`demand_quantum`), so "100 %" is never understated

A wallet holding exactly `required` cannot pay the taker fee of the entry it is funding. The demand
must therefore be

```
demand = ceil( (required − reserved) × (1 + fee_rate) / quantum ) × quantum
```

with `fee_rate` = the account's taker rate (`0.1 %` default, `taker_fee_rate`) and `quantum` from
`demand_quantum` (bounded by `MAX_USABLE_STEP = 0.01` so a coin `stepSize > 0.01` is never mistaken
for a USDT quote step). **Implemented** by `execution/executor.required_with_fee` (`R3`):
`capital_needs` applies it to every coin with `need > 0` and then rounds UP to the printed grid
(`_capital_to_cent`, `0.01` USDT), so `sum(parts.need) == total` (A9/A11). Pinned by
`tests/test_capital_invariant.py::test_hole_no_fee_buffer` /
`::test_hole_no_step_round_up` and `tests/test_capital_fee_buffer.py`.

---

## 4. The comparison base (what `total` is compared against)

| layer | base | freshness | code |
|---|---|---|---|
| Mini App card (`Tạm khóa` / On hold) | `availableBalance` (Futures) / `free` USDT (Spot), cached per `(user, market)` | **≤ 3 s** (`_BALANCE_CACHE_TTL = 3.0`, `_AGENT_NEED_TTL = 3.0`) | `api/readers.py` `_apply_agent_balance_lock` |
| Agent enable gate | live `verify_order_balance` | per call | `core/analyze_agent.py` `_agent_enable_capital_block` |
| Config save & realtime preview (`capital_save_plan`) | live `verify_order_balance` / live `_read_balance` over the unified agent + tab scope | per call (1 s plan memo on `GET /api/capital-preview`, live wallet every time) | `api/server.py` `_save_agent_settings` & `/api/capital-preview` |
| Scan preflight (`_autoscan_balance_preflight`) | live `verify_order_balance` + the other agents' `need` | per scan | `core/analyze.py` `_autoscan_balance_preflight` |

**Accepted by the owner**: the UI may compare against a balance up to 3 s old (the card poll is
3 s, so a card is never painted from a value older than the poll it lives in). This is *not* a
hole: the money gates (enable / save / preflight / order placement) always use the live read,
and a stale card can only mislead the eye for one poll, never let an order through.

---

## 5. The property-test matrix

`tests/test_capital_invariant.py` is the executable form of § 1–2. One parameterised test,
axes `state × leverage × market`:

* `state ∈ {none, pending, partial, filled_not_topped, filled_topped, filled_topped_loss,
  filled_topped_profit}`
* `leverage ∈ {1, 5, 10, 20, 50, 125}` (Spot: leverage is forced to 1 → the three applicable
  states `none`, `pending`, `partial`).
* `C = 100`, `LOSS = 30`, `PROFIT = 20`, `FILL = 50 %`.

Each cell mocks the exchange (`futures_isolated_wallets` equity for positions, the ledger row
for a resting Spot order) and asserts:

* **(a)** `reserved + need == required` (1e-6),
* **(b)** the code's implied reserve equals the mocked exchange-held amount (capped at
  `required`), i.e. `total == required − reserved`,
* **(c)** `need ≥ 0`, a wallet of `need − 1` is blocked and a wallet of exactly `need` is
  allowed (`_agent_enable_capital_block`); for `need == 0` an empty wallet is enough.

A cell that still violates the invariant carries `@pytest.mark.xfail(reason="HOLE: …",
strict=True)`, so the suite stays green now and the marker turns into an XPASS failure the
moment the hole is closed (the removal of the marker is the signal that the fix landed).
**No cell is left**: the last one (`spot-partial`, HOLE 6) now asserts the invariant — the
partial fill reserves only the quote still resting (§6).

`test_ledger_entry_margin_is_the_reserve_at_every_leverage` (one case per leverage) pins the
**primary** source of the entry margin: the cell writes `auto_scan_signals.entry_margin` (what
`core/analyze_scan` persists at placement) with an *older* order whose config has since been
edited, and asserts the reserve is the persisted margin, not the new config and not `required / 1.8`.

---

## 6. Open holes (11 → 0)

Pinned by the matrix/test file below.

**Closed — all 11.** Every marker that pinned them is gone, so the cells and
tests now assert the contract (a regression turns them RED instead of XPASSing):

| # | hole | what closed it | pin that now passes |
|---|---|---|---|
| 1 | `/1.8` divisor only correct at x20 | the REAL entry margin is persisted on the ledger row (`auto_scan_signals.entry_margin`, written by `core/analyze_scan.py`, refreshed on fill by `trading/protection._set_plan_entry_margin`, zeroed by the cancel/expire/close statements of `trading/recovery.py` and `core/analyze_protection.py`), read by `_capital_ledger_entry_margins` and used by `_capital_reserved_map`. `required / 1.8` survives only as `CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR` | matrix `pending`/`partial` × L (10 cells) + `::test_ledger_entry_margin_is_the_reserve_at_every_leverage` |
| 2 | funded + loss clamped up to `required` | `reserved = min(required, equity)` (`core/analyze_capital.py`) | matrix `filled_topped_loss` × L (6 cells) |
| 3 | `margin_funded` never cleared | read side: a *readable* positionRisk payload without a row for the coin means "the position is gone" → `reserved = 0` (`core/analyze_capital.py`; an EMPTY payload still means "cannot tell"); write side: `trading/protection._clear_margin_funded` + `reconcile_margin_funded_flags` (clears ONLY when the position is gone, never on `equity < target`) | `::test_hole_margin_funded_never_cleared`, `::test_reconcile_clears_margin_funded_when_the_position_is_gone`, `::test_reconcile_keeps_margin_funded_when_the_position_is_in_loss` |
| 4 | `margin_funded` set by a top-up that fell short | `_mark_margin_funded` only runs when the one pump succeeds or when the measured `isolatedWallet` already covers `margin_target` (`trading/protection._futures_topup_isolated_margin`) | `::test_topup_latches_after_the_one_pump_even_when_the_wallet_read_lags` |
| 5 | duplicate coin → `required` 0 | `_capital_duplicate_cfg` called from `_capital_stored_cfg` (`core/analyze_capital.py`); the ORDER layer keeps its own "no auto order" answer (`trading/autoscan._auto_scan_order_cfg`) | `::test_hole_duplicate_coin_requirement_is_zero` |
| 6 | spot over-reserves after a partial fill | `_spot_open_order_locked` (`core/analyze_capital.py`) reserves the quote STILL RESTING — `qty − executed_qty × entry_price` — instead of the whole original `qty` | matrix `spot-partial`, `::test_spot_partial_fill_reserves_only_the_resting_quote` |
| 9 | top-up fed losses when sized on `equity` | `_read_position` returns `(equity, isolatedWallet, abs(positionAmt))` and `_futures_topup_isolated_margin` pumps `max(0, margin_target − isolatedWallet)` **once**, latching `margin_funded=1` without ever re-pumping on unrealized loss | `::test_topup_pumps_target_minus_wallet_not_equity`, `test_margin_topup_once.py` |
| 10 | `user_controlled` + re-enable double count | `released = (user_controlled - committed) & always` (`core/analyze_capital.py`) → `_capital_reserved_map(released=…)`; `_autoscan_balance_preflight` uses the same per-coin `need` as `own_need` | `::test_hole_user_controlled_re_enable_double_counts` |
| 11 | scan preflight failed OPEN | `_autoscan_balance_preflight` (`core/analyze.py`) blocks on `other_invalid` | `::test_hole_preflight_fails_open_on_an_unreadable_requirement` |
| 7 | **no fee buffer** — a wallet of exactly "100 %" was accepted although the entry still owes the taker fee | `execution/executor.required_with_fee` (taker rate + `demand_quantum`) applied by `capital_needs` to every `need > 0` (`core/analyze_capital.py`), so a wallet of exactly `required` is **blocked** | `::test_hole_no_fee_buffer` |
| 8 | **no step/quantum round-up** — the demand was not rounded up to the quote quantum | same helper + `_capital_to_cent` (`core/analyze_capital.py`) rounds the demand UP to the `0.01` printed grid, so `sum(parts.need) == total` (A9/A11) | `::test_hole_no_step_round_up` |

### HOLE 7 / HOLE 8 — how the contradiction was resolved

The old pins asserted `total == required − held` to `1e-6` while R3 asks for
`ceil(required × 1.001 / step) × step` (180.18 for `100 @ x20`), so both could not hold. The
owner decided in favour of R3: `capital_needs` now returns the fee-buffered, step-rounded
demand, and the pins were rewritten to match — every matrix cell and every total of
`tests/test_capital_reserved.py` uses `_demand(required − held)` and treats a wallet of exactly
`required` as too small. **No xfail marker is left in either file.**

### A legacy test that looks like it contradicts HOLE 2 (resolved, not changed)

`tests/test_capital_reserved.py::test_partial_fill_manually_funded_contributes_nothing` pins "50 %
filled + `margin_funded=1` + equity 50 → need 0", which is the same *shape* as HOLE 2 (funded, equity
< `required`). It is **not** the same state: there the entry never fully filled, so the position is
smaller than the commitment and its equity cannot be compared with the whole requirement. The two
are separated by the `funded_partial` element of `_capital_ledger_fill_states` (`core/analyze_capital.py`): a **partial** entry keeps `reserved = required`, a
**fully filled** funded position is judged by its equity (row 6 of §2). Behaviour of that legacy
test is unchanged.

### The HOLE 3 conflict with a legacy test (resolved in the second pass, test unchanged)

HOLE 3 contradicted `tests/test_capital_reserved.py::test_filled_and_funded_position_without_position_risk_row_contributes_nothing`,
which pins "filled + funded but positionRisk has no row for the coin → need 0". That rule was
written for the production case *"the money is inside the position and positionRisk does not show
the coin"* (a ticker/format mismatch, e.g. `BTC` vs `BTCUSDT` — `_capital_position_entry`), where the payload is **empty/unreadable**.

The read path now distinguishes the two by the payload itself, exactly as this spec proposed:

| positionRisk answer | conclusion | reserved |
|---|---|---|
| read failed / empty payload | cannot tell (ticker/index mismatch possible) | `required` (documented behaviour, legacy test unchanged) |
| readable payload **with rows for other coins**, no row for this one | the read worked and the position is gone | `0` → `need = required` (HOLE 3) |
| a row for this coin with `has_position=False` / wallet 0 | the exchange explicitly says "no position" | `0` (for a funded / released plan) |

So the legacy test keeps its behaviour (`{}` → need 0) and the invariant test gets the truth
(`{ETHUSDT: …}` → need = required). **No legacy test had to change** for any of the six fixes.

---

## 7. Postconditions this spec adds to `capital_needs`

* `reserved(sym) + need(sym) == required(sym)` for every symbol in `parts` (1e-6).
* `reserved(sym) == min(held(sym), max(required(sym), isolatedWallet(sym)))` where `held` is the
  exchange-held amount for that commitment (position equity, the resting order's margin, the
  locked Spot quote); the cap only exceeds `required` by margin the user really deposited (A4).
* `0 ≤ need(sym) ≤ required(sym)`; `total == Σ need`.
* `reserved(sym) > 0` ⇒ the symbol has a committed intent (`_CAPITAL_COMMITTED_INTENT_STATUSES`
  minus `closing`, or `user_controlled`) **and** its newest plan is not under cleanup
  (`order_status != 'closing'`, row 8 / A7).
* Unreadable exchange state never frees money: the fallback is the conservative direction
  ([capital_reserved_fallback](capital_reserved_fallback.md)) — but a fallback is not a value:
  it must not be quoted as if it were the live hold. **Satisfied**: the entry margin is a real
  persisted number (`auto_scan_signals.entry_margin`), and `required / 1.8` — a ratio, not a
  hold — fires only when neither that number nor the configured capital can be read.
