# Testing — Mini App write-endpoint input validation & header-only credentials

**Validates**: [AD api_server](../AD/api_server.md), [UD capital_invariant](../UD/capital_invariant.md)
(B2 / B4), [UD config_save_validation](../UD/config_save_validation.md)

## Covered
Strict field allowlists and scalar-type validation on Mini App write endpoints
(`POST /api/agent-settings`, `POST /api/market-agents`, `POST /api/key`), plus the B2 guarantee that
`initData` and API credentials are never accepted in URL query strings.

## Test cases (`tests/test_miniapp_input_validation.py`)
| id | given → when → then |
|---|---|
| unknown-fields-rejected | extra/unknown keys in `/api/agent-settings` or `/api/market-agents` body → `400` `"Dữ liệu gửi lên không hợp lệ."` before any DB/exchange call |
| non-scalar-fields-rejected | list/dict/bool passed where a scalar field (`symbol`, `qty`, `leverage`, `tp1_percent`, `mode`) is expected → rejected |
| invalid-market-rejected | unknown `market` value → `"Market không hợp lệ."` |
| credentials-never-in-url | `initData` or key parameters in query string → ignored/rejected; auth reads `X-Telegram-Init-Data` header only |

## Command
```bash
python -m pytest tests/test_miniapp_input_validation.py -q
```
