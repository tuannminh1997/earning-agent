# Testing — isolated margin top-up

**Validates**: [UD margin_topup](../UD/margin_topup.md), [AD trading_protection](../AD/trading_protection.md),
[AD execution_orders](../AD/execution_orders.md)

## Covered
The top-up target formula (capital, not notional), the single-POST rule, the "failure must not
kill the position" rule and the signature contract between the caller and the helper.

## Test cases (`tests/test_margin_topup.py`)
| id | given → when → then |
|---|---|
| hedge-detection-args | top-up runs → `_detect_hedge` is called with the API key **and** secret (positional order), not a single tuple |
| target-uses-capital | plan notional 3000 at x30 (capital 100) → target is `150` (`100 × max(1, 30×0.05)`), not `4500`; at x20 target is `100` |
| signature-contract | the helper's parameters match every call site (regression guard for refactors) |
| failure-keeps-position | `add_isolated_position_margin` fails (1 POST per tick, no `time.sleep`) → no TP/SL removal, no MARKET close, the position stays open with a `"thiếu tiền bơm"` reason |

## Command
```bash
python -m pytest tests/test_margin_topup.py tests/test_margin_topup_paths.py -q
```

## Execution flow
1. A temp DB holds one futures plan row (`qty` = notional, `symbol`, `direction`).
2. `monkeypatch` stubs `executor.get_futures_margin_type` → `"isolated"`, `signed_request` →
   positionRisk payload, and `add_isolated_position_margin` → success or failure.
3. `_futures_topup_isolated_margin(user_id, keys, plan_id)` runs.
4. Assertions check the recorded `amount` posted (must equal `target − wallet`), that at most one
   POST happened, and that no DELETE/close call was issued in the failure case.
5. `test_margin_topup_paths.py` additionally reads the `_repair_cancelled_futures_leg` source text
   out of `analyze.py`, protecting the "keep the leg repair in the facade" rule.
