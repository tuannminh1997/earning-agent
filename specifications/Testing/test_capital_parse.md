# Testing — quantity parsing & leverage fallback

**Validates**: [UD capital_needs](../UD/capital_needs.md) (parser + leverage constants),
[UD config_save_validation](../UD/config_save_validation.md) (H13 shared parser),
[AD analyze_capital](../AD/analyze_capital.md)

## Covered
`_capital_parse_qty` separator rules, the same parser being used by every layer, and the
`_capital_leverage` default (Futures 20, Spot 1).

## Test cases (in `tests/test_capital_reserved.py`)
| id | given → when → then |
|---|---|
| parse-every-style (parametrized) | `"1000"`, `"1,000"`, `"1 000"`, `"1.000"`, `"1,000.50"`, `"1.000,50"` → parse to `1000 / 1000 / 1000 / 1 / 1000.5 / 1000.5`; empty/garbage → `0.0` |
| parse-both-markets | at `leverage=1`, the same stored qty string yields the same requirement on futures and spot |
| parse-shared-with-readers | `api.readers._required_order_usdt` uses `_capital_parse_qty` (one rule, no drift) |
| zero-qty-blocked | `"0"` → `invalid` and the enable/save is blocked |
| nan-qty-blocked | `"nan"` / `"inf"` → `invalid` |
| futures-no-leverage | stored leverage `0`/missing → assumes `20` and logs one `[CAPITAL] leverage fallback` line |
| futures-override-no-leverage | the not-yet-saved override without leverage → also `20` |
| spot-leverage-one | Spot → `_capital_leverage` returns 1 regardless of the stored value |
| card-lock-default | the Mini App card lock uses the server payload (`required`/`reserved`/`need`), never a client-side ratio; `requiredCapital` stays removed from `lib/futures.ts` |

## Command
```bash
python -m pytest tests/test_capital_reserved.py -q -k "parse or leverage or separator"
```

## Execution flow
1. The parametrized cases call `_capital_parse_qty` directly with no DB.
2. The leverage cases seed `miniapp_agent_settings` with `leverage = 0` (or omit the row) and read
   the resulting `required` from `capital_needs`.
3. `capsys` asserts the fallback log fires exactly once per unreadable leverage.
4. Spot cases pass `market="spot"` and assert the requirement equals the plain qty.
