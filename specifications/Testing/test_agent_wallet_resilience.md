# Testing — agent wallet resilience

**Validates**: [UD agent_wallet_lock](../UD/agent_wallet_lock.md),
[AD api_readers](../AD/api_readers.md), [AD api_server](../AD/api_server.md)

## Covered
Self-healing lock behaviour (withdraw → locked, deposit → scanning without a toggle), the "a
failed balance read must not kill the payload" contract, per-row exception isolation and the
guarantee that `/api/*` answers JSON `500` instead of dropping the socket.

## Test cases (`tests/test_agent_wallet_resilience.py`)
| id | given → when → then |
|---|---|
| withdraw-deposit-cycle | balance below the agent need → `Tạm khóa`; balance raised → back to `Đang quét` with **no** extra DB write or user action |
| balance-crash-keeps-payloads | `_read_balance` raises → `/api/market` and `/api/agent-status` still return 200, agents keep their previous state, `[MINIAPP] balance read crashed` logged |
| crash-no-sticky-lock | balance raises once, then a deposit is visible → the agent is not left locked |
| one-broken-row | one agent with an unreadable qty/leverage → logged, other cards keep their exact states |
| api-500-json | an unexpected exception inside a GET handler → response is JSON `500`, connection stays open |
| api-happy-path | normal GET → `200` with JSON |

## Command
```bash
python -m pytest tests/test_agent_wallet_resilience.py -q
```

## Execution flow
1. `db` fixture seeds `auto_scan_market_settings` + `miniapp_agent_settings`.
2. `monkeypatch` swaps `api.server._read_balance` / `api.readers._read_balance` for a stub that
   returns a value, `None`, or raises, and clears the 3 s `_BALANCE_CACHE` between calls.
3. `/api/market` and `/api/agent-status` are invoked through the same helper functions the HTTP
   handler uses (`_safe_market_data` / `_safe_agent_status`); the socket-level cases call the
   `Handler` with a fake request/response pair.
4. Assertions check `state` strings, HTTP status codes and `capsys` log lines.
