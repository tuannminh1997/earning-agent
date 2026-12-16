# UD — agent wallet lock ("Tạm khóa" / on hold)

**AD refs**: [api_readers](../AD/api_readers.md), [agent_status_transitions](agent_status_transitions.md),
[capital_needs](capital_needs.md), [credentials](../AD/credentials.md)

## Signature
```python
_apply_agent_balance_lock(agents, balance: float | None, market="futures",
                          *, user_id: int | None = None) -> list[dict]
```
Defined in `api/readers.py`.

## Formula
For each agent whose `state == "Đang quét"`:
```
required      = required_balance_usdt(qty, leverage, market)      # _agent_required_usdt
total_need    = capital_needs(user_id, market, selected symbols)  # cached 3 s (_AGENT_NEED_TTL)
others_need   = max(0, total_need - required)
locked        = balance - others_need < required
```
Locked ⇒ `state = "Tạm khóa"`; otherwise the agent keeps `Đang quét`.

## Why `others_need` is subtracted
Each agent has its own order size; a larger agent must be able to rest while a smaller agent on
the same wallet keeps scanning. Subtracting the *other* agents' uncovered need matches the engine
preflight (`core/analyze.py::_autoscan_balance_preflight`), so the card never says `Đang quét` for
an agent whose scan would be refused.

## Postconditions / invariants (money)
1. `balance is None` (unreadable) ⇒ the list is returned **unchanged** and logged
   (`[MINIAPP] balance unreadable …`); the order gate stays fail-closed inside
   `verify_order_balance`.
2. Only agents in `Đang quét` may become `Tạm khóa` (never `Lệnh chờ`, `Long`, `Short`,
   `Nghỉ ngơi`).
3. Order of rows is preserved; each row is copied (`{**agent, "state": …}`) without mutating the
   input list.
4. A row whose qty/leverage cannot be read (`required is None` or an exception) is passed through
   untouched and logged — it cannot blank sibling cards.
5. `locked` is monotone in `balance`: depositing money clears the lock automatically without a
   manual toggle, and withdrawing money re-locks it.

## Error behaviour
* `_agent_required_usdt` raising → caught per row, row passed through.
* `capital_needs` raising → cached `None` for 3 s and `others_need = 0` (per-agent check only),
  logged `[MINIAPP] cross-agent capital read failed`.
* Balance read never raises: `_read_balance_cached` degrades to `(None, note)` with a **3 s TTL**
  (`_BALANCE_CACHE_TTL = 3.0`), so a dead exchange is not hammered.

## Call sites
`api/server.py` (`_safe_market_data` for `/api/market` and `_safe_agent_status` for the 3 s
`/api/agent-status` poll) — both apply the lock in the same order so the two payloads never
disagree.

## Tests
`tests/test_agent_wallet_resilience.py` (`test_withdraw_locks_the_card_and_deposit_wakes_it_without_a_toggle`,
`test_one_broken_agent_row_does_not_blank_the_other_cards`),
`tests/test_api_permissions.py::test_balance_lock_is_per_agent`.
