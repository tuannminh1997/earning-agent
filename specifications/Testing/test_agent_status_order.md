# Testing — agent card status ordering

**Validates**: [UD agent_status_transitions](../UD/agent_status_transitions.md),
[UD agent_wallet_lock](../UD/agent_wallet_lock.md), [AD api_readers](../AD/api_readers.md)

## Covered
The card state machine: scan → pending order → position → scan again, the 2-minute "Completing"
hold, `user_controlled` invisibility, the balance lock only ever resting a scanning agent, and the
"newest closed plan must not hide the older live one" ordering rule.

## Test cases (`tests/test_agent_status_order.py`)
| id | given → when → then |
|---|---|
| scan-waiting-position-scan | agent row set to scanning → a `placed` plan appears → state `Lệnh chờ`; entry filled → `Long`; plan closed and `completed=1` → back to `Đang quét` |
| closing-hold-2min | closed row with `completed=0` and `updated_at` now → keeps the previous state; with `updated_at` 3 min old → releases to `Đang quét` |
| user-controlled-hidden | plan with `intent_status='user_controlled'` → never shows a position state (treated as terminal) |
| balance-lock-scanning-only | low balance → only `Đang quét` becomes `Tạm khóa`; `Lệnh chờ` / `Long` / `Short` unchanged |
| newer-closed-no-hide | a newer closed row and an older live row on the same symbol → the live plan still drives the state |

## Command
```bash
python -m pytest tests/test_agent_status_order.py -q
```

## Execution flow
1. `db` fixture creates a temp DB and `init_auto_scan_db()`.
2. The test inserts `auto_scan_market_settings` (`user_enabled=1`, `symbol=…`) and
   `auto_scan_signals` rows with the required `intent_status` / `order_status` / timestamps.
3. `api.readers._read_agent_plans` is called with `include_pnl=False` so no Binance call is made.
4. The assertion reads the `state` (and `slot`) of the returned row for that symbol.
5. The lock cases call `_apply_agent_balance_lock` directly with an explicit balance.
