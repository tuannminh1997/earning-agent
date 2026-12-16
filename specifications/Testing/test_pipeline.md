# Testing — analysis & execution pipeline (mocked)

**Validates**: [AD analyze_analysis](../AD/analyze_analysis.md), [AD analyze_scan](../AD/analyze_scan.md),
[AD trading_plan_validator](../AD/trading_plan_validator.md), [UD spot_flow](../UD/spot_flow.md),
[UD futures_flow](../UD/futures_flow.md)

## Covered
Plan lifecycle from LLM text to a placed (or rejected) order with every external call mocked:
manual analysis, Auto Scan, repair, NO_TRADE, missing qty, entry price selection and the
"combo cannot be placed → nothing is saved" rule.

## Test cases (`tests/test_pipeline_mock.py`)
| id | given → when → then |
|---|---|
| manual-valid | valid JSON plan → `analyze_symbol` saves a prediction and returns the rendered text |
| manual-invalid-repair | geometrically invalid Futures plan → one repair attempt, still invalid → rendered as `NO_TRADE` and logged via `log_hidden_rejection`, nothing placed or saved as a trade |
| manual-repair-recovers | invalid plan whose repair returns a valid plan → the repaired plan is used |
| manual-no-trade | `quyet_dinh: NO_TRADE` → no prediction saved, no order |
| autoscan-valid | Auto Scan with a valid plan and a configured qty → the plan is sent and the order placed |
| autoscan-invalid | invalid plan under Auto Scan → rejected, no order |
| spot-buy-json | Spot mode returns `BUY` JSON and the plan is normalised |
| spot-missing-qty | Spot plan without qty config → aborted (no signal-only mode) |
| entry-short-zone-low | SHORT entry uses `entry_thap` (fastest fill edge) |
| price-outside-zone | real price already beyond SL/TP1 → plan aborted as stale |
| live-symbol-placement | futures placement uses production symbol directly and keeps plan Entry/TP/SL prices unchanged |
| combo-fail-not-saved | `place_plan` raises → the plan is not saved and not sent, the notice says so |

## Command
```bash
python -m pytest tests/test_pipeline_mock.py -q
```

## Execution flow
1. `monkeypatch` replaces `analyze.request_json_analysis`, the market-data readers and
   `executor.signed_request` / `place_plan` with deterministic doubles (no network, no LLM).
2. `tmp_path` + `monkeypatch` point `DB_PATH` at a fresh SQLite file; `init_*_db()` runs.
3. The pipeline entry point is awaited with `asyncio.run(...)` where needed.
4. Assertions inspect the returned text (contains/omits levels), the DB row count and the recorded
   order calls.
