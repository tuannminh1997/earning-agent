# Testing — Mini App API key secrecy (backend + frontend)

**Validates**: [AD api_server](../AD/api_server.md), [AD credentials](../AD/credentials.md),
[AD fe_settings](../AD/fe_settings.md), [UD permissions_model](../UD/permissions_model.md),
[UD capital_invariant](../UD/capital_invariant.md) (B4)

## Covered
End-to-end guarantee that a user's Binance API key and secret never echo back in HTTP responses,
never leak into stdout/exception logs, never persist in browser storage/URLs/console, and are wiped
from React component state immediately after submission or modal close.

## Test files & cases
* `tests/test_miniapp_key_secrecy.py` & `tests/test_credential_redaction.py`:
  * `POST /api/key` rejects unknown fields, non-string/malformed credentials and oversized/short keys before any exchange call.
  * Unexpected exceptions in `POST /api/key` log only the exception class name — never `str(exc)` or request body fragments.
  * `GET /api/settings` returns status booleans/enums only, never key material.
* `miniapp/src/test/api-key-secrecy.test.tsx`:
  * `ApiKeyModal` never writes to `localStorage`, `sessionStorage`, `IndexedDB`, cookies, URL query strings or `console.*`, and clears `pubKey`/`secretKey` state on submit, error and close.

## Commands
```bash
python -m pytest tests/test_miniapp_key_secrecy.py tests/test_credential_redaction.py -q
cd miniapp && npx vitest run src/test/api-key-secrecy.test.tsx
```
