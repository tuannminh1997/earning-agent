# UD — `capital_needs`

**INVARIANT spec**: [capital_invariant](capital_invariant.md) — `reserved + need ≡ required`,
the state table, the three refinements (`R1`–`R3`) and all 11 audited holes closed and pinned by
`tests/test_capital_invariant.py`.

**AD refs**: [analyze_capital](../AD/analyze_capital.md), [execution_executor](../AD/execution_executor.md),
[analyze_agent](../AD/analyze_agent.md), [analyze_scan](../AD/analyze_scan.md)

## Signature
```python
capital_needs(user_id: int, market: str, symbols, overrides: dict | None = None,
              keys=None, always_count=None, detail: dict | None = None
              ) -> tuple[float, list[str], list[str]]
```
`core/analyze_capital.py`

## Inputs
* `symbols` — analysis symbols (`BTCUSDT`), de-duplicated and upper-cased.
* `overrides` — `{symbol: (qty, leverage)}` for a config that is **not yet persisted**
  (used by the edit popup); other symbols read the stored config.
* `keys` — optional decrypted API keys (avoids a second key read in hot paths).
* `always_count` — symbols the caller is explicitly evaluating (the agent it is enabling /
  saving). They are counted even while that agent is still OFF: "does the wallet cover this
  agent once it is switched on" is exactly the question being answered.
* `detail` (optional out-param) — a dict that is filled with
  `{SYMBOL: {"required", "reserved", "need"}}` for every VALID symbol, in the same order as
  `parts`. Those are the exact numbers the Config Drawer and `GET /api/capital-preview` print;
  `_capital_scope_totals(detail)` sums them back to `total` (A9/A11).

## Outputs
`(total, parts, invalid)`:
* `total` — USDT that must be **available** in the wallet now.
* `parts` — display fragments carrying their **cents**: `"BTCUSDT=40.04"` /
  `"BTCUSDT=đã có lệnh"` (`_capital_part_text` / `_capital_amount_text`).
* `invalid` — symbols dropped because the stored/override qty is unreadable (`<=0`, NaN, garbage).

## Formula
```
required(sym)  = required_balance_usdt(qty, leverage, market)        # executor.py
                 = qty * max(1, L * 0.05)      (futures, FUTURES_BALANCE_RISK_PCT = 0.05)
                 = qty                          (spot, L forced to 1)
entry_margin   = notional / max(1, L) = C      # the initial margin the entry ORDER locks,
                                               # for EVERY leverage — persisted per plan on
                                               # auto_scan_signals.entry_margin
reserved(sym)  = min(held, max(required, isolatedWallet))           # _capital_reserved_map
need(sym)      = capital_preview_need(required, reserved) = max(0, required - reserved)  #
demand(sym)    = ceil(need(sym) * (1 + taker_fee) / step) * step    # executor.required_with_fee (R3)
total          = Σ _capital_to_cent(demand(sym))                    # printed grid, sum(parts) == total
```
`required <= 0` ⇒ the symbol goes to `invalid` and contributes **nothing** (the caller must
report it; silently dropping it was the old under-count bug).

### Why 5 % of the notional (and the 4.5 % pre-placement SL guard)

`required = C × max(1, L × 5 %)` is the wallet demand:

* At `L ≤ 20`, `L × 5 % ≤ 1` so `required == C` (e.g. `100 @ x20 → 100`).
* At `L > 20`, `required = C × L × 5 % = notional × 5 %`, and the isolated-margin top-up pumps the
  position to `required` (`margin_target == required`, [margin_topup](margin_topup.md)). Funding a
  `notional` with `notional × 5 %` of margin is an **effective leverage of 20×**
  (`notional / required = 1 / 0.05`), i.e. isolated liquidation sits at **≈4.5–4.6 % of entry**
  after maintenance margin.
* Right before placing a Futures order, `_auto_execute_plan` (`core/analyze_scan.py`) and
  `place_futures_plan` (`execution/orders.py`) enforce **`|entry_price − sl| / entry_price ≤ 4.5 %`**
  (`FUTURES_MAX_SL_DISTANCE_PCT = 0.045`): any Futures plan whose SL sits `> 4.5 %` away from Entry
  is aborted before placement so SL triggers ahead of liquidation.
* The pump target is `required`: `pump = max(0, required − isolatedWallet)`, once per plan
  (`margin_funded=1`). When the wallet cannot cover `required`, the plan is **dropped instead of
  resized** (`B3`).

**One exception, and it is deliberate** (HOLE 5): a coin configured by **two** agents makes
`_auto_scan_order_cfg` answer `qty=""` (`agent_config_ambiguous` — the ORDER layer must never let
agent A spend agent B's size). `_capital_stored_cfg` used to read that as `required = 0`
→ `invalid` → the coin spent nothing. It now asks `_capital_duplicate_cfg` instead: the
owners' shared size when they agree, the **largest** requirement (plus a `[CAPITAL]` warning
naming the agents) when they disagree, and only "no readable size at all" stays `invalid`. A
committed coin never contributes `0`.

`entry_margin` is resolved per symbol, in this order of trust (`capital_needs`):

1. `auto_scan_signals.entry_margin` of the newest live committing plan
   (`_capital_ledger_entry_margins`) — written at placement by
   `core/analyze_scan._auto_execute_plan` as `notional / max(1, leverage)`, refreshed on fill
   from the position (`trading/protection._set_plan_entry_margin`) and zeroed on
   cancel/expire/close (`trading/recovery.py`, `core/analyze_protection.py`);
2. the STORED config's own capital `miniapp_agent_settings.qty` (= `C`, the margin) when the
   column is absent/0 — that config sized the resting order;
3. `required / CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR` (`max(1, 20 × 5 %) = 1.0`) when neither is
   readable → last resort, never the formula.

The reserved table this module consumes — **one** ledger read
(`_capital_ledger_fill_states(user_id, market) -> (funded, partial, funded_partial)`):

| state of the newest live plan (required 180 = 100 @ x36, entry margin 100) | reserved | need |
|---|---|---|
| no plan | `0` | 180 |
| LIMIT, nothing executed | entry margin `100` (ledger column / config capital) | 80 |
| **PARTIALLY filled** (`executed_qty > 0`, not fully filled, `margin_funded = 0`) → `partial` | `max(equity, entry margin)` | 80 |
| FILLED, top-up not done / failed | `equity` (≈100 at entry) | 80 |
| FILLED + `margin_funded = 1`, equity 180 → `funded` | `min(required, equity)` = 180 | 0 |
| FILLED + funded + equity 110 (**position at a loss of 70**) | `min(required, equity)` = 110 | **70** — the missing part is what the wallet must still hold |
| FILLED + funded, `positionRisk` **empty / unreadable** | `required` (the documented ticker-mismatch case) | 0 |
| FILLED + funded, `positionRisk` **readable but lists other coins only** (position closed / liquidated) | `0` (HOLE 3) | `required` |
| PARTIALLY filled + `margin_funded = 1` (funded by hand) → `funded_partial` | `required` (the position is smaller than the commit) | 0 |
| plan under CLEANUP (`order_status='closing'`, A7) | `0` — not committed at all | `required` |

The partial-fill row is the one that used to read as free money: the exchange holds the filled
part's margin **plus** the margin the unfilled remainder of the order still locks, so the reserve
is floored at the entry margin — see [capital_reserved_fallback](capital_reserved_fallback.md).

## Preconditions
`market ∈ {"futures","spot"}`; `symbols` may be empty (returns `(0.0, [], [])`).
`init_auto_scan_db()` runs inside the helpers that read the DB.

## Postconditions / invariants
* **Money invariant**: `total >= 0` and `need(sym) <= required(sym)` for every symbol —
  a committed symbol can never reduce the total below what the exchange does not hold.
* `reserved(sym) > 0` only for symbols with a live/committed intent
  (`_symbols_with_live_order` / `_symbols_user_controlled`).
* `invalid ⊆ symbols`, `len(parts) <= len(symbols)`.
* **A plan under cleanup is not committed (A7).** `intent_status='closing'` is never written:
  every closing writer sets `order_status='closing'` and keeps
  `intent_status='recovery_required'` (`trading/recovery._mark_futures_plan_closing`
  `trading/recovery.py`, and the ~10 `_set_status("recovery_required",
  order_status="closing", …)` calls in `core/analyze.py`). The intent must stay
  `recovery_required` (the recovery loop retries exactly that value), so the capital layer
  mirrors the ORDER marker — `_CAPITAL_NOT_CLOSING_SQL` is appended to every
  committed-plan query (`_symbols_with_live_order`, `_spot_open_order_locked` `_capital_ledger_fill_states` `_capital_ledger_entry_margins`). A closing coin
  therefore credits nothing and its whole `required` stays in the total.
  Pinned by `tests/test_capital_reserved.py::test_a7_closing_writer_releases_the_coins_requirement`
  (drives the REAL writer) next to `::test_closing_plan_is_not_counted_as_committed` (legacy
  `intent_status='closing'`).
* `user_controlled` plans count as `reserved = required` (contribute 0) — the bot never adds
  funds to a plan the user took over (L17). **Exception** (HOLE 10): a coin the caller is
  explicitly re-evaluating (`always_count`, i.e. the enable gate / save popup / preflight own-need
  for the very agent that was switched off) is passed to `_capital_reserved_map` as `released`:
  its own live order/position still holds real money, so `reserved = min(required_new, equity)` and
  `need = required_new − hold`. Reading the config being evaluated as "already held" reported a
  re-enable with a bigger size as "fully funded, 0 needed".
* `reserved = 0` for a FILLED + funded coin whose position the exchange no longer has when the
  positionRisk payload *is* readable and lists other coins (HOLE 3) — the money came back, so the
  whole requirement is needed again. An empty/unreadable payload keeps `required`.
* **FILLED + margin funded** (`_capital_ledger_fill_states` first element: `entry_filled` /
  `executed_qty` / `order_status='FILLED'` **and** `margin_funded=1`) → `reserved = required`
  when `positionRisk` cannot see the coin, and `min(required, equity)` when it can. A funded
  position at a **LOSS** (equity below `required`) therefore reserves only its equity and the
  remainder `required − equity` stays in `need` — never `max(equity, required)`
  (HOLE 2, closed). Never `required / 1.8` and never `0`-blocking: the money is already inside
  the position.
* **PARTIALLY filled and not funded** (`_capital_ledger_fill_states` second element,
  `partial`: `executed_qty > 0` but `entry_filled = 0` and `order_status != 'FILLED'`, so
  `margin_funded = 0` — the top-up only runs after a FULL fill) → `reserved = max(equity, entry
  margin)`, i.e. `need = 80` on a 180 requirement. A partially filled position is **never**
  treated as fully funded unless `margin_funded = 1`; the still-locked remainder of the order is
  not free money.
* **PARTIALLY filled + funded by hand** (`_capital_ledger_fill_states` third element,
  `funded_partial`: same partial entry, `margin_funded = 1`) → `reserved = required` (need 0). The
  position is *smaller* than the commitment, so its equity cannot be compared with the whole
  requirement — only a **fully filled** funded position is judged by its equity.

## The `{required, reserved, need}` triple (A9/A14/A18)
`capital_save_plan` is the ONE function behind both the save gate
(`api/server._save_agent_settings`) and `GET /api/capital-preview`. It scores the UNION of the
agent's own coins and the tab's ticked coins once and reports the additive triple of that scope
(`_capital_scope_totals`):

* `required` — Σ requirement of every coin in the scope,
* `reserved` — Σ money the exchange already holds for those coins,
* `need` — Σ wallet demand (taker fee + quote step, printed grid) — **the single amount the save
  gate compares** against the wallet.

The removed per-layer `shortfall` fields (`shortfall`, `shortfall_own`, `shortfall_total`) do not
exist anywhere any more: the drawer paints `need`, the sentence quotes `total, parts` of the same
row set, and `sum(parts.need) == need` to the cent. All three values are `None` (never `0`) when
the candidate cannot be scored — `blocked=True` with `reason` instead of a fake "0.00".

## Disabled agents are not counted
A plan placed while its agent was ON keeps `intent_status='placed'` after the user switches that
agent OFF, so the ledger alone cannot tell "money the bot must fund" from "money it has to
forget". `_disabled_agent_symbols` therefore resolves the ENABLED roster from the same
source the Auto Scan uses (`_enabled_agent_names`): `auto_scan_market_settings.user_enabled`
(the tab intent) + its `symbol` list (the coins of the agents ticked in the Mini App, the same
list `agent_selection_allows` guards every order with) + the admin `agent_count` quota.

* Owner sources: the agent card (`miniapp_agent_settings.symbol`) **and** the plan's own
  `auto_scan_signals.agent` (`_capital_live_plan_owners`). A coin is dropped only when **every**
  owner is OFF, so a coin re-assigned to a running agent is still counted.
* Symbols listed in `always_count` are exempt: the agent being enabled/saved is still OFF in the
  DB at that instant, and dropping it would answer "0 USDT needed" — a fail-OPEN gate.
* **No-op** when the roster cannot be judged: no `miniapp_agent_settings` row for that market,
  no `auto_scan_market_settings` row, or an unreadable DB → nothing is filtered and every symbol
  is counted exactly as before. One `[CAPITAL] skip … agent đang TẮT` line is logged (once per
  user/market/coin set) so a coin that stops spending money is never silent.

## Error behaviour
* Never raises on unreadable exchange state: falls back per symbol (see
  [capital_reserved_fallback](capital_reserved_fallback.md)).
* `get_api_keys` failures are contained inside `_capital_reserved_map`.
* A `sqlite3.Error` while listing intents degrades to "no committed symbols"
  (`_symbols_with_live_order` returns `set()`), i.e. the full requirement is counted — the
  conservative direction.
* `auto_scan_signals.entry_margin` unreadable (missing column, sqlite error) → the reserve falls
  back to the configured capital and finally to `required / 1.8`, never to `0`.

## Call sites
`core/analyze_capital.py` → `core/analyze_agent.py` (enable gate),
`api/server.py` (`capital_save_plan` in the save gate)
(`GET /api/capital-preview` — the same call, memoised for 1 s, see
[api_server](../AD/api_server.md)), `api/readers.py` (card lock total)
(`_agent_capital_map`, one `detail` read for every card),
`core/analyze.py` (`_autoscan_balance_preflight`, called before every scan cycle).
