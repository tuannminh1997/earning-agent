# UD — reserved capital fallback (never free money)

**AD refs**: [analyze_capital](../AD/analyze_capital.md), [execution_executor](../AD/execution_executor.md),
[api_readers](../AD/api_readers.md)

## Signature
```python
_capital_reserved_map(user_id, market, committed, required_by_symbol,
                      entry_margin_by_symbol, keys=None, fully_reserved=None,
                      filled_funded=None, partial_fill=None, funded_partial=None,
                      released=None) -> dict[str, float]
```
`core/analyze_capital.py` — `entry_margin_by_symbol` comes from
`_capital_ledger_entry_margins` (one ledger read of `auto_scan_signals.entry_margin`);
`filled_funded` / `partial_fill` / `funded_partial` come from ONE ledger read,
`_capital_ledger_fill_states(user_id, market) -> (funded, partial, funded_partial)`,
which `capital_needs` calls for futures only. The former per-state wrappers
(`_capital_filled_funded_symbols`, `_capital_partial_fill_symbols`,
`_capital_funded_partial_symbols`) no longer exist.

`committed` itself comes from `_symbols_with_live_order`: live `intent_status` values
**minus** plans whose `order_status='closing'` (`_CAPITAL_NOT_CLOSING_SQL`, A7 — see
[capital_needs](capital_needs.md)).

## Purpose
Answer "how much does the exchange **already hold** for this symbol?" without ever answering
`0` for a symbol that has a live order — and without answering a *ratio* (`required / 1.8`)
as if it were the live hold.

## The entry margin (what a resting entry really locks)
The initial margin of a Futures entry order is `notional / leverage = C` — the configured
capital — at **every** leverage, while `required = C × max(1, L × 5 %)`. A fixed ratio of
`required` therefore equals `C` only when `L ≤ 20` (`max(1, L × 5 %) = 1`): at `L > 20` dividing
by `1.0` would over-reserve unless the real `entry_margin` / configured `C` is read first.

So the amount is resolved per symbol, in this order of trust (`capital_needs`):

1. `auto_scan_signals.entry_margin` — the REAL initial margin persisted on the plan row.
   Written at placement by `core/analyze_scan._auto_execute_plan` as
   `notional / max(1, leverage)`, refreshed on fill from the position
   (`trading/protection._set_plan_entry_margin`, i.e. the `isolatedWallet` read by the top-up)
   and set to `0` when the plan ends (cancel / expire / close: `trading/recovery.py`,
   `core/analyze_protection.py`).
2. the STORED config's own capital (`miniapp_agent_settings.qty` = `C`) when the column is
   absent or `0` — rows written before the migration; that config sized the resting order, so
   it *is* its initial margin (Spot: the whole quote).
3. `required / CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR` (`1.0`). **Last resort only**,
   when neither the ledger column nor the config can be read, so a live order is never
   reserved as `0` money.

## Exact rules (futures)
```
equity   = max(0, isolatedWallet + unRealizedProfit)        # per /fapi/v2/positionRisk row
held     = equity
reserved = held
if held <= 0 and not has_position:                          # no row / PENDING entry
    reserved = required  if FILLED+funded (margin_funded=1) # money INSIDE the position
             = entry_margin otherwise                       # what the resting order locks (C)
elif FILLED+funded:
    reserved = required      if the ENTRY never fully filled  # funded_partial: position < commit
             = held          otherwise                        # a LOSS reserves its lower equity
elif PARTIALLY filled:       reserved = max(held, entry_margin)   # + still-locked remainder
reserved = min(reserved, max(required, isolatedWallet))      # A4 cap (see below)
```
`capital_position_reserved(entry, required)` is the ONE definition of that cap:
`min(held, max(required, isolatedWallet))`, so no layer can re-derive it.

The positionRisk row is looked up by exact key, then by the `BASE ⇄ BASEUSDT` spelling
(`_capital_position_entry`) — a config holding `BTC` must find the `BTCUSDT` row instead of
falling through to the entry margin.
* A position at a **loss** has `equity < isolatedWallet` → the wallet must cover more, so the
  loss is *not* clamped away (HOLE 2 closed). A fully filled funded position is judged by its
  equity, never clamped up to `required`.
* Money the user deposited **above** the requirement (manual margin add, or a size taken before
  the exchange leverage was lowered) is real money the exchange holds: the cap is
  `max(required, isolatedWallet)`, so `reserved` may **exceed** `required` (need 0) — the old
  `min(held, required)` hid those USDT and the next agent's order died on `-2019` (A4). Profit
  above that cap is still not reserve.
* Hedge mode returns two rows per symbol; both `isolatedWallet` and `unRealizedProfit` are
  summed and `has_position` is true when any `positionAmt != 0` (`executor.py`).
* Bare numeric values from older callers/tests are accepted (`_capital_position_wallet`).
* The owner-confirmed states, with `required = 180` and entry margin `C = 100`: no plan → `0`;
  LIMIT not filled → `100` (need 80); FILLED but top-up failed → equity (100, need 80);
  **PARTIALLY filled → `max(equity, 100) = 100` (need 80)**; FILLED + topped up → equity, capped
  at `180` (need 0); FILLED + funded but positionRisk missing → `required = 180` (need 0);
  FILLED + funded **at a loss of 30** → equity `110` (need 30 — HOLE 2); funded with 400 in the
  position → `400` (need 0 — A4).
* A plan whose cleanup is under way (`order_status='closing'`, A7) never reaches this map: it is
  not committed, so nothing is credited for it and its whole `required` stays in the total.

## `margin_funded` — the "pump already ran" latch (flag semantics)
`margin_funded=1` means **"the isolated-margin top-up already ran for this plan"**, not "the
position is still worth the target". The pump happens exactly once, up to
`auto_scan_signals.margin_target` frozen at entry
([margin_topup](margin_topup.md)); after that the plan is never pumped again.

```
margin_funded = 1   after the ONE successful pump (or when the first read already holds the
                    target)                  -> trading/protection._futures_topup_isolated_margin
margin_funded = 0   the pump never landed (5 failed attempts, insufficient free balance)
                    -> the reserve is still in the WALLET, every layer keeps reserving it
margin_funded = 0   the POSITION IS GONE (readable positionRisk without this coin, or an
                    explicit flat row: closed by hand / liquidated / margin withdrawn)
                    -> trading/protection.reconcile_margin_funded_flags
```

Never cleared because of PnL: a position that still EXISTS keeps the flag at **any** equity
(wallet 160 + P/L −100 = equity 40 → the flag stays 1). Clearing it on `equity < target` used to
re-arm the pump every protection tick and the bot fed the loss (``isolatedWallet` 160 → 320 in
production). Terminal plans are not scanned at all (the reconciler's SQL takes only live
`intent_status` values), and an **unreadable** positionRisk keeps the flag (never free money).

What the flag means for the numbers stays exactly as in the table above: a filled+funded plan
reserves its **current equity** (capped by `max(required, isolatedWallet)`), so a losing position
shows a bigger `need` in the capital drawer while the pump stays where it is.

## PARTIAL-FILL row (one row of the same table)
A partially filled entry has `executed_qty > 0` but the entry never reached "fully filled"
(`entry_filled = 0`, `order_status = 'PARTIALLY_FILLED'`), and the margin top-up only runs after
a FULL fill, so the ledger still says `margin_funded = 0` — a partial fill is therefore **never**
treated as fully funded unless `margin_funded = 1` (the user topped the partial position up by
hand). The exchange holds the filled part's margin **plus** the margin the unfilled remainder of
the order still locks, i.e. the whole entry margin, so the reserve is floored at `entry_margin`
instead of dropping to the filled half (50 % filled → equity 50 → need 90 before the fix, `40`
after). Because `auto_scan_signals.qty` is NOTIONAL USDT while `executed_qty` is coins,
"partially filled" is derived from the fill flags, never from `executed_qty < qty`.

```
executed_qty > 0 and not (entry_filled or order_status == 'FILLED')   # partial fill
reserved = max(max(0, isolatedWallet + unRealizedProfit),             # filled part
               entry_margin)                                          # + locked remainder
need     = max(0, required - reserved)                                # 180 - 100 = 80
```

A **partial fill that was then topped up by hand** (`margin_funded = 1`) is a different state:
the position is smaller than the commitment, so its equity cannot be compared with the whole
`required` → `reserved = required` (need 0). That is the `funded_partial` element of
`_capital_ledger_fill_states` and it is why
`test_partial_fill_manually_funded_contributes_nothing` keeps passing while a fully filled
funded position at a loss reserves its lower equity.

## Exact rules (spot)
```
resting  = qty - executed_qty * entry_price            # the quote the rest of the order still locks
reserved = resting if it is readable and > 0           # _spot_open_order_locked
if unreadable/absent -> reserved = required            # conservative
```
Spot has no margin, so `free` already excludes nothing for an unfilled LIMIT BUY — the bot's own
order row provides the locked amount. A **partially filled** Spot entry only locks the quote of
its RESTING remainder: the executed part has already been spent into base coins, which a
USDT-only comparison cannot see, so reserving the whole original quote reported that money as
still held (need 0 for a commitment that is only partly funded — HOLE 6, **closed**; pinned by
the matrix cell `spot-partial` and `test_capital_invariant.py::
test_spot_partial_fill_reserves_only_the_resting_quote`).

## Fully reserved symbols
`fully_reserved` (plans with `intent_status='user_controlled'`, L17) get
`reserved = required` → contributes `0`, and `positionRisk` is not read for them. A
`user_controlled` coin the caller is RE-EVALUATING right now (`always_count`) is passed as
`released` instead: its reserve is the live hold (HOLE 10).

## Pre/postconditions
* Pre: `committed` ⊆ symbols known to `required_by_symbol`; `entry_margin_by_symbol` holds one
  positive `entry_margin` per committed symbol.
* Post: `len(reserved) <= len(committed)`; every value `>= 0`; no symbol with an order maps to `0`
  while an order is known to exist (equity, the entry margin for a pending entry **and for a
  partially filled one**, or `required` for a filled+funded plan whose positionRisk row is
  missing). `reserved > required` is possible ONLY through margin the user really deposited (A4).

## Invariants (money)
1. `reserved + need ≡ required` per symbol, except that `reserved` may exceed `required` by
   hand-added margin (A4); `need` is always `max(0, required − reserved)`
   (`capital_preview_need`).
2. `reserved` never claims money that is not there: `reserved <= held` always, and
   `reserved == min(held, max(required, isolatedWallet))` whenever a positionRisk row exists.
3. The entry margin is the margin a resting order really locks (`C`), so a pending order reserves
   exactly what it will occupy — and a partially filled order reserves the same, because the
   filled part's margin plus the locked remainder add up to that entry margin.
4. `filled_funded` and `partial_fill` are disjoint; a coin is only in `partial_fill` while
   `margin_funded = 0` and the entry is not fully filled. `funded_partial` ⊆ `filled_funded`.
5. No coin under cleanup (`order_status='closing'`) is reserved at all (A7).

## Error behaviour
* positionRisk failure → one `[CAPITAL] reserved fallback (positionRisk: …)` line and every
  committed symbol that is NOT filled+funded reserves its entry margin, never `0`.
  A filled+funded symbol reserves `required` (need 0) — the money is inside the position.
* Key-store failure → same fallback path, because the safe direction is "money is held".
* Non-finite exchange values are coerced to `0.0` (`_capital_num`).
* Unreadable ledger (`_capital_ledger_fill_states` returns three empty sets and
  `_capital_ledger_entry_margins` answers `{}`, e.g. missing column) → the configured capital is
  used as the entry margin, then `required / 1.8` — i.e. exactly the pre-existing behaviour at
  x20 (also the safe direction for a partial fill).

## Tests
`tests/test_capital_reserved.py` — `test_pending_entry_with_zero_isolated_wallet_falls_back_to_entry_margin`,
`test_position_risk_failure_never_frees_the_committed_symbol`,
`test_losing_position_reserves_the_lower_equity`,
`test_profitable_position_reserves_the_higher_equity`,
`test_filled_and_funded_position_reserves_its_equity`,
`test_filled_and_funded_position_without_position_risk_row_contributes_nothing`,
`test_filled_and_funded_position_survives_an_unreadable_position_risk`,
`test_filled_and_funded_position_found_under_the_exchange_ticker`,
`test_pending_limit_entry_still_reserves_the_entry_margin`,
`test_filled_but_not_topped_up_still_reserves_the_entry_margin`,
`test_partial_fill_reserves_the_whole_entry_margin`,
`test_partial_fill_without_position_risk_row_keeps_the_entry_margin`,
`test_partial_fill_manually_funded_contributes_nothing`,
`test_closing_plan_is_not_counted_as_committed`,
`test_a7_closing_writer_releases_the_coins_requirement`,
`test_saving_bobo_is_allowed_while_totos_btc_is_filled_and_funded`,
`test_filled_and_funded_total_is_the_same_in_save_enable_and_preflight`,
`test_margin_topup_marks_the_plan_funded_and_unblocks_the_next_agent`.

`tests/test_capital_invariant.py` — the `state × leverage × market` matrix (pending / partial /
filled_topped_loss at every leverage, **no xfail cell left**),
`test_ledger_entry_margin_is_the_reserve_at_every_leverage` (the persisted `entry_margin` column as
the primary source) and `test_spot_partial_fill_reserves_only_the_resting_quote` (HOLE 6, closed).
