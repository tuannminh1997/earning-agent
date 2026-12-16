# Testing — PnL enrichment resilience

**Validates**: [UD pnl_calculation](../UD/pnl_calculation.md), [AD api_readers](../AD/api_readers.md),
[AD trading_pnl](../AD/trading_pnl.md), [UD chart_focus](../UD/chart_focus.md)

## Covered
The rule that live PnL is an **enrichment**: a dead exchange call or an unformattable number must
never blank a card or abort the row loop.

## Test cases (`tests/test_pnl_enrichment_resilience.py`)
| id | given → when → then |
|---|---|
| loop-survives-raise | `_read_futures_unrealized` raises for one plan → every agent row is still returned, states/legs intact, `pnl` stays `"-"`, `[PNL] enrichment failed` logged |
| loop-survives-bad-value | the unrealized value breaks formatting (e.g. not a number) → the row keeps its state, no exception escapes |
| live-pnl-works | the read returns a number → `pnl` is `"{realized - entry_commission + unreal:+.2f} USDT"` |
| agent-detail-survives | `/api/agent-pnl`-style detail payload also survives a raising PnL read |

## Command
```bash
python -m pytest tests/test_pnl_enrichment_resilience.py -q
```

## Execution flow
1. `db` fixture seeds one filled futures plan (`entry_filled=1`, `realized_pnl`, `entry_commission`).
2. `monkeypatch` replaces `api.readers._read_futures_unrealized` with a function that raises or
   returns a value.
3. `_read_agent_plans(..., include_pnl=True, pnl_only=<agent>)` is called.
4. Assertions: the row count equals the roster size, `state` is unchanged, `pnl == "-"` on failure
   and the exact formatted string on success; `capsys` checks the log line.
