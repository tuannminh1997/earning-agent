# Testing — capital reserve & needs

**Validates**: [UD capital_needs](../UD/capital_needs.md),
[UD capital_reserved_fallback](../UD/capital_reserved_fallback.md),
[AD analyze_capital](../AD/analyze_capital.md), [UD agent_wallet_lock](../UD/agent_wallet_lock.md)

## Covered
`capital_needs` totals, the `reserved` map (equity vs entry-margin fallback, including the
PARTIAL-FILL row), the `capital`/`notional` distinction, invalid qty blocking, over-quota symbol
filtering, the closing and `user_controlled` exceptions, the disabled-agent exclusion
(`_enabled_agent_names` / `_disabled_agent_symbols` / `always_count`), and the card-level lock
with live orders.

## Test cases (`tests/test_capital_reserved.py`)
| id | given → when → then |
|---|---|
| pending-entry-reserve | A pending BTC order with no position → `capital_needs([BTC,ETH])` → BTC contributes `required − entry_margin` (persisted `auto_scan_signals.entry_margin`, falling back to stored `qty` then `required / CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR`), not `0` and not the full requirement |
| pending-covered | wallet ≥ total of pending + new agent → enable allowed |
| pending-zero-wallet | positionRisk row with `isolatedWallet=0`, order live → reserve falls back to `entry_margin` |
| positionrisk-failure | `/fapi/v2/positionRisk` raises → every committed symbol still reserves `entry_margin`, one `[CAPITAL] reserved fallback` log |
| filled-topped-up | filled position with `isolatedWallet == required` → contributes 0 |
| partial-fill-reserve | `executed_qty>0`, entry not fully filled, `margin_funded=0`, equity = the filled half → reserve floored at `entry_margin` (need 80 on `180`, not 130) |
| partial-fill-no-row | same partial fill with no positionRisk row → `entry_margin`, one positionRisk read |
| partial-fill-funded | partial fill but `margin_funded=1` (topped up by hand) → reserve `required`, need 0, no longer classified partial |
| no-live-orders | no committed intent → full requirement counted for every symbol |
| spot-plain-qty | Spot → `required == qty`, no leverage multiplier |
| save-blocked-by-reserve | saving BoBo while ToTo's pending reserve + BoBo need > wallet → blocked |
| save-allowed-total | wallet covers both → allowed |
| raise-qty-partial | raising qty on an agent with a live order only needs the uncovered part |
| preflight-reserve | `_autoscan_balance_preflight` uses the same reserved arithmetic |
| losing-position | position at a loss → equity (`wallet + negative uPnL`) is reserved, i.e. a *higher* need |
| profitable-position | position in profit → higher equity reserved, *lower* need |
| losing-blocks | a losing position blocks an agent the old wallet-only formula let through |
| invalid-qty-enabled | qty `0`/NaN/garbage on the agent being enabled → blocked with a quantity message |
| invalid-qty-saved | same for the save path |
| invalid-other-session | an unreadable qty of a *different* symbol stays non-blocking (logged) |
| closing-not-committed | `order_status='closing'` (`A7`, plus legacy `intent_status='closing'`) → margin is returning, not reserved |
| user-controlled-zero | `user_controlled` plan → contributes 0 (reserved = required) |
| over-quota-symbols | symbols of agents beyond `agent_count` are not summed |
| disabled-agent-save | Spot wallet 33, MiMi 30 XAUTUSDT, KiKi OFF with a live 10 USDT ETH plan → total 30 and the save is ALLOWED (the “40” message is gone) |
| disabled-agent-stale-session | MiMi ticked, KiKi unticked but her stale coin still passed by a caller → her coin is dropped, total 30 |
| enabled-agent-blocks | KiKi ticked too → total 40 > 33 → the save is BLOCKED quoting both coins |
| disabled-agent-futures | same pair on the Futures tab, agents OFF → total 30 (save allowed) / both ON → 40 (blocked) |
| disabled-agent-over-quota | `agent_count=1` → the ticked agent beyond the quota is excluded as well |
| disabled-agent-card-lock | `_apply_agent_balance_lock` inherits the exclusion (KiKi OFF → MiMi's 30 fits a 33 wallet) |
| enable-gate-counts-requested | enable path with every agent OFF → the coin being enabled is still counted (30) so a 20 USDT wallet is BLOCKED (the filter may never fail OPEN) |
| disabled-agent-preflight | `_autoscan_balance_preflight` does not reserve the disabled agent's plan |
| card-lock-others-first | `_apply_agent_balance_lock` subtracts the other agents' need first |
| fail-closed-save / fail-closed-preflight | an exception inside the balance check blocks the action |

## Command
```bash
python -m pytest tests/test_capital_reserved.py -q
```

## Execution flow
1. `conftest.py` fixture `db` points `DB_PATH`/`analyze.DB_PATH` at a temp SQLite file and calls
   `init_auto_scan_db()`.
2. Each test seeds `auto_scan_signals` (intent rows) and `miniapp_agent_settings` (qty/leverage);
   the disabled-agent cases also seed `auto_scan_market_settings` (`_session` helper) because the
   enabled roster is read from that row — a test that seeds no row exercises the “no-op” path.
3. `monkeypatch` replaces `executor.futures_isolated_wallets` / `verify_order_balance` with
   doubles — no network.
4. Assertions compare the returned `total`, `parts` or the `error` string of the gate function.
5. `capsys` is used where a log line is part of the contract (`[CAPITAL] …`).
