# Testing — fail-closed regressions

**Validates**: [UD futures_flow](../UD/futures_flow.md),
[UD entry_fill_detection](../UD/entry_fill_detection.md),
[UD pnl_calculation](../UD/pnl_calculation.md), [AD trading_pnl](../AD/trading_pnl.md)

## Covered
The three "we could not read the truth, so do not guess" paths plus the API contract keys.

## Test cases (`tests/test_fail_closed_fixes.py`)
| id | given → when → then |
|---|---|
| pnl-refresh-db-scope | `refresh_auto_scan_futures_pnl` runs → `init_auto_scan_db` is in scope (no `NameError` on a cold DB) and the loop completes |
| entry-status-unreadable | `futures_entry_state` raises but `positionRisk` reports a quantity → the real position qty is used, no "flat" assumption |
| both-unreadable | both the entry read and `positionRisk` fail → the code refuses to call it flat (raises/logs the unknown state, never cancels silently) |
| api-contract-keys | every `/api/market` agent row carries the same key set as `/api/agent-status`, including `mark_price` (null when unknown) |

## Command
```bash
python -m pytest tests/test_fail_closed_fixes.py -q
```

## Execution flow
1. `db` fixture builds a temp DB with one futures plan.
2. `monkeypatch` makes `executor.futures_entry_state` / `futures_position_qty` raise or return a
   value.
3. The protection/recovery helper is called; the assertion inspects the raised `ExecutorError`
   message (must say the state is unknown) or the returned quantity.
4. The contract test compares `set(row.keys())` between `_read_agent_plans` and the
   `/api/agent-status` payload builder.
