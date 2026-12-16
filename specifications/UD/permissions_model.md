# UD — Permissions model

**AD refs**: [credentials](../AD/credentials.md), [api_readers](../AD/api_readers.md),
[api_server](../AD/api_server.md), [execution_executor](../AD/execution_executor.md)

## Three independent axes
| Axis | Values | Source |
|---|---|---|
| Local key state | `none` (no row) / `ok` (decrypts) / `broken` (row but undecryptable) | `_local_key_state`, `api/readers.py` |
| Key validity on Binance | `True` when either market's signed read succeeds | `_read_api_check` |
| Per-market trade permission | `{futures: bool, spot: bool}` | `enableFutures` / `enableSpotAndMarginTrading` from `/sapi/v1/account/apiRestrictions` (`executor.py`) |

`api_status` (`_api_status_live`) reports **only** the key: `missing` / `broken` /
`invalid` / `ok`. A valid read-only key is `ok` with `permissions = {false, false}` — the two
messages the Settings tab shows are intentionally different.

## Why account-level `canTrade` is not enough
`/api/v3/account` and `/fapi/v2/account` return the **account** flag, which stays `true` for a
read-only API key. `validate_api_credentials` (`executor.py`) therefore:
1. requires a successful signed read (proves key/secret),
2. requires `canTrade is True`,
3. when `apiRestrictions` is readable, requires the per-key toggle for that market.
A payload that carries neither toggle is treated as unreadable → fall back to `canTrade`
instead of reporting a false "trading disabled".

## Enforcement points
| Action | Requires | Code |
|---|---|---|
| Enable an agent | key + trade permission for that market (+ ISOLATED on futures) | `core/analyze_agent.py` |
| Save an agent config | key + trade permission for that market | `api/server.py` |
| Place an order | `verify_order_balance` passes (signed read ⇒ key valid) | `execution/executor.py` |
| Show agents as `Đang quét` | market permission true, else all force `Nghỉ ngơi` | `api/server.py` |
| Admin endpoints | `is_admin(user_id)` from `ADMIN_USER_IDS` | `api/server.py` |
| Any `/api/*` | valid `initData` HMAC + not expired | `api/server.py` |

## Invariants
1. No order can be placed without a readable key: the balance check is signed and fails closed.
2. A market without permission never shows an agent as scanning, even if `user_enabled = 1`.
3. `broken` never silently becomes `none`: the user is told to re-enter the key
   (`KeyError_` message).
4. Errors shown to the user never contain key material, secrets or raw response bodies.
5. Removing a user deletes the key row, so the next request reports `missing` (fail closed).

## Error behaviour
* `validate_api_credentials` maps `-2014/-2015/-1022` → "API key/secret sai, thiếu quyền hoặc IP
  VPS chưa whitelist", `-1003/418/429` → rate limit, `-1000` → "không kết nối được Binance".
* An unreadable `apiRestrictions` degrades to the `canTrade` check (never a false negative).
* Key-store failures degrade to `broken` in the card payload rather than raising a 500.

## Tests
`tests/test_api_permissions.py` (`test_no_key_means_no_permissions`,
`test_permissions_follow_can_trade`, `test_validator_error_means_no_permissions`),
`tests/test_credential_redaction.py`, `tests/test_miniapp_key_api.py`.
