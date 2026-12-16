# UD — agent card status transitions

**AD refs**: [api_readers](../AD/api_readers.md), [api_server](../AD/api_server.md),
[fe_api_mapper](../AD/fe_api_mapper.md), [fe_agent_card](../AD/fe_agent_card.md)

## Signature
`_read_agent_plans(user_id, market, cfg, *, sleep_state, quota_paused, include_pnl, pnl_only)`
`api/readers.py` → one row per agent with `state`, `slot`, four legs and `has_plan`.
Post-processing: `_apply_agent_balance_lock` and the quota map.

## State set (exact strings)
| State | Meaning | Produced when |
|---|---|---|
| `Đang quét` | scanning | `user_enabled` and the symbol is in the selected set and no live plan |
| `Lệnh chờ` | pending order | newest non-terminal plan exists with `entry_filled = 0` |
| `Long` / `Short` | position open | plan filled (`entry_filled`, `order_status=FILLED` or `executed_qty > 0`) |
| `Nghỉ ngơi` | resting | agent not selected, market without trade permission, or agent quota paused |
| `Tạm khóa` | on hold | wallet cannot fund this agent (see [agent_wallet_lock](agent_wallet_lock.md)) |

## Transition rules
1. Default per symbol: `Đang quét` if `active and symbol in selected` else `Nghỉ ngơi`.
2. The **newest** non-terminal `auto_scan_signals` row wins (`ORDER BY id DESC`, first row per
   symbol). A terminal row (`AGENT_STATES` / `AGENT_ORDER_TERMINAL_STATES`) is skipped **before**
   marking the symbol seen, so a newer closed plan cannot hide an older live one.
3. `closing_pending`: a row that is `closed` (intent or order status) with `completed = 0` and
   `updated_at` within **120 s** keeps its previous label instead of snapping to `Đang quét`
   (the invisible "Completing" step).
4. Filled → `Long`/`Short` (Spot rows store `BUY` and map to `Long`); not filled → `Lệnh chờ`.
5. Unselected agent with an open plan → `Nghỉ ngơi` **and** `slot = "1/1"` so protection keeps
   being monitored.
6. Market without trade permission → every agent forced to `Nghỉ ngơi` (`api/server.py`).
7. Quota map (`get_agent_quota_paused_map`) downgrades `Đang quét` → `Nghỉ ngơi`.
8. Balance lock downgrades `Đang quét` → `Tạm khóa` and never touches any other state.

## Leg statuses (strings consumed by the UI)
`entry_status`: `Đã khớp` / `Chưa khớp`.
`tp1_status`: `Đã khớp`, `Đã hủy` (when the trade closed at SL/TP2), else `Chưa khớp`.
`tp2_status`: `-` when the plan has no TP2, else same rule.
`sl_status`: `Đã khớp`, or `Đã hủy` when closed by TP1/TP2.

## Pre/postconditions
* Pre: DB reachable; a `sqlite3.Error` leaves default states and logs
  `[MINIAPP] agent plan read failed …`.
* Post: `len(rows) == len(AGENT_DEFAULTS[market])`; every row has `has_plan: bool` and
  `mark_price: None | number` so `/api/market` and `/api/agent-status` share the same key set.

## Invariants
* A resting/on-hold agent never shows a stale `last_scan_at` (the UI blanks it, `lib/api.ts`).
* Balance-lock can only rest a **scanning** agent; a plan, a pending order or an unselected agent
  is never relabelled by money.
* States are recomputed on every request → self-healing after a deposit (no manual toggle).

## Tests
`tests/test_agent_status_order.py`, `tests/test_agent_wallet_resilience.py`,
`tests/test_api_permissions.py::test_market_with_permission_keeps_engine_states`.
