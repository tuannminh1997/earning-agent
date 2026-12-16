# Testing — API permissions model

**Validates**: [UD permissions_model](../UD/permissions_model.md),
[UD agent_wallet_lock](../UD/agent_wallet_lock.md), [AD api_readers](../AD/api_readers.md),
[AD execution_executor](../AD/execution_executor.md)

## Covered
The separation between "key exists" and "key may trade", the per-market permission gate for
scanning, and the per-agent balance lock exposed through both payloads.

## Test cases (`tests/test_api_permissions.py`)
| id | given → when → then |
|---|---|
| no-key-no-perms | no stored key → `permissions == {futures: False, spot: False}`, `local == "none"` |
| perms-follow-can-trade | validator returns `ok` per market → permissions mirror it exactly |
| validator-error | validator returns an error dict → both permissions False, errors populated |
| balance-lock-per-agent | two agents with different requirements, wallet covers only one → only the unaffordable scanning agent becomes `Tạm khóa` |
| status-carries-lock | `/api/agent-status` payload contains the same lock as `/api/market` |
| market-no-permission | Spot permission missing → every Spot agent forced to `Nghỉ ngơi` |
| market-with-permission | permission granted → engine states (`Đang quét`, `Long`, …) preserved |
| preflight-blocks | Auto Scan preflight refuses the cycle when the market permission is missing |
| preflight-runs-balance | permission ok → `verify_order_balance` is called exactly once with the capital requirement |

## Command
```bash
python -m pytest tests/test_api_permissions.py -q
```

## Execution flow
1. `monkeypatch` replaces `executor.validate_api_credentials` / `verify_order_balance` and
   `credentials.key_store.get_api_keys`.
2. `_read_api_check`, `_apply_agent_balance_lock`, `_safe_market_data` or the preflight helper is
   called directly (no HTTP socket needed).
3. Assertions compare the returned dicts and count the recorded exchange calls.
