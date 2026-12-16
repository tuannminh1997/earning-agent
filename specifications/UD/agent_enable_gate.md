# UD — agent enable gate

**AD refs**: [analyze_agent](../AD/analyze_agent.md), [capital_needs](capital_needs.md),
[credentials](../AD/credentials.md), [execution_executor](../AD/execution_executor.md)

## Signature
```python
set_auto_scan_market_enabled(user_id, chat_id, market, enabled, symbol,
                             qty="", leverage=None, tp1_share=None, source="user") -> dict
```
Defined in `core/analyze_agent.py`.

## Gate order (enabling only, `enabled=True`)
1. **Leverage range** — Futures with an explicit `leverage is not None` must be in `1..50`
   (including rejecting `leverage=0`), else `{"enabled": False, "leverage_invalid": True}`.
   (`leverage=None` preserves `0` on the session row so per-agent card leverage in
   `miniapp_agent_settings` governs.)
2. **Symbol normalisation** — `_parse_auto_scan_symbols_text` (normalises `USDT` suffix and
   market-specific `1000*` aliases).
3. `_agent_enable_block_reason`:
   * no API key → `"Chưa kết nối API key …"`;
   * key present but `validate_api_credentials` says `ok=False` → `"API key chưa bật quyền giao dịch {MARKET} trên Binance."`;
   * Futures only: every symbol must be on **ISOLATED** margin (`get_futures_margin_type`),
     otherwise `"Coin X cần đang ở chế độ ISOLATED …"`.
4. `_agent_enable_capital_block`:
   * over-quota symbols are dropped first (`_session_capital_symbols`), order kept;
   * `capital_needs` over those symbols with `always_count=<the symbols being enabled>` → the
     agents being enabled are counted even while they are still OFF in the DB, while coins of OTHER
     agents that are switched OFF are dropped inside `capital_needs`;
   * `invalid` qty blocks with `"Cấu hình X không hợp lệ — kiểm tra lại Khối lượng."`;
   * `total <= 0` → allowed;
   * `verify_order_balance(base, keys, symbol, market, total, leverage)` → any
     `ExecutorError` becomes `"Số dư không đủ: tổng vốn cần N USDT (…) — <binance msg>"`.
5. **`tp1_share` (legacy)** defaults to the stored value, else `0.8`; must be finite in `[0, 1]`
   (raises `ValueError` otherwise). The Mini App no longer sends or displays it — the model's
   `muc_tieu_chot` decides the single exit at placement (`core.tp_labels.plan_tp1_share`).
6. **Source guard** — a non-`"user"` source cannot enable an agent whose stored `user_enabled=0`
   → `{"enabled": False, "user_action_required": True}`.
7. **Idempotency** — enabling an already-enabled session with the *same* symbol set returns
   `{"enabled": True, "already_enabled": True, ...}` and writes nothing.

## Writes on success
`auto_scan_market_settings` UPSERT (`enabled=1, user_enabled=1, symbol, qty, leverage,
tp1_share, night_resume=0`, incrementing `selection_epoch` on update), an `auto_scan_sessions` row
when none is active, an `agent_state_audit` row when the before/after state differs, and a
balance-alert reset for every symbol.

## Disabling
`enabled=False` **keeps** `symbol`, `qty`, `leverage`; sets `enabled=0, user_enabled=0,
night_resume=0, last_disable_source, last_disable_reason='manual_disable'`, resets
`quota_resume/night_resume` in `auto_scan_settings`, and closes the active session
(`status='closed', ended_at=now`).

## Invariants (money)
* Enabling never places an order and never moves money — the balance is only *checked*.
* A blocked enable writes **nothing** (no partial row, no session).
* Sum invariant: after enabling, `capital_needs(session symbols) <= wallet balance` held at the
  moment of the check (re-checked before each order by preflight).

## Error behaviour
* Every gate returns a dict with `error` + a specific flag (`enable_blocked`, `leverage_invalid`,
  `user_action_required`) — no exception reaches the HTTP handler except an out-of-range
  `tp1_share` `ValueError`.
* A crashed balance check blocks the enable (no fail-open path).

## Tests
`tests/test_agent_guard.py`, `tests/test_capital_reserved.py`
(`test_invalid_qty_on_the_agent_being_enabled_is_blocked`,
`test_enable_gate_still_counts_the_agent_being_enabled`,
`test_symbols_of_agents_beyond_the_admin_count_are_not_summed`),
`tests/test_api_permissions.py::test_preflight_blocks_market_without_permission`.
