# Testing — end-to-end flows (mock exchange, real engine)

**Validates**: [UD futures_flow](../UD/futures_flow.md), [UD spot_flow](../UD/spot_flow.md),
[UD session_state](../UD/session_state.md), [UD entry_fill_detection](../UD/entry_fill_detection.md),
[AD analyze_scan](../AD/analyze_scan.md), [AD trading_recovery](../AD/trading_recovery.md)

## Covered
The behaviour most likely to lose money, exercised through the *real* engine functions with only
the HTTP layer faked: deferred protection, full pipelines, cancellation, plan isolation,
single-SL legacy plans, slot atomicity, prompt/validator invariants.

## Test files & cases
`tests/test_it_autoscan_order.py` (in-process "IT" harness: `env` + `http` fixtures)
| id | given → when → then |
|---|---|
| futures-defers-tpsl | configured futures agent → order placed → entry `NEW`, no TP/SL yet, `protection_pending=True` |
| futures-no-tp2 | plan without TP2 → TP1 and SL cover the full qty |
| single-tp | plan with `muc_tieu_chot` TP1/TP2 → one chosen TP leg covers the full qty (other leg not placed) |
| missing-qty-aborts | agent without qty → aborted, no signal-only fallback, no message with levels |
| spot-limit-waits | Spot LIMIT entry → `Lệnh chờ`, OCO attached only after fill |
| spot-two-ocos | legacy split (`0 < tp1_share < 1`) Spot with TP2 → two OCO lists after the fill |
| futures-full-pipeline | full Auto Scan cycle → ledger records the pending protection state |
| spot-full-pipeline | full cycle → records the waiting entry, then the OCO |
| cancel-pending-futures | disabling → the pending entry is cancelled with no orphan algos |
| cancel-pending-spot | a filled Spot market position is **not** cancelled |

`tests/test_v4_fixes.py` — regressions: network errors → `ExecutorError(-1000)`, partial fill
cancels the remainder before closing, orphan TP cancelled when SL fails, `post_oco` uses the new
endpoint and only falls back on 404, atomic slot claim, protection re-armed when the exchange lost
it, futures event cleanup per plan, Spot single-TP leg expectations.

`tests/test_futures.py` — prompt/packet/validator invariants: facts cover printed refs, two-state
prompts, SL buffer switch (disabled by default; widen-only when enabled), validator rejects a
wrong-side SL and a `muc_tieu_chot=TP2` without TP2.

`tests/test_flat_close_classification.py` — flat-close classification and real PnL (`MANUAL`,
`ORPHAN_TP`, own TP/SL) for futures and spot; stale futures algo / Spot OCO cleanup per symbol.

`tests/test_tp_choice_and_structure.py` / `tests/test_reviewer_and_tp2_policy.py` — single-TP
`muc_tieu_chot` rules, `plan_tp1_share`, prompt structure/forbidden-word contracts, Reviewer
dynamic roles + `invalid_level_geometry` hard rule + anti-lazy TP2 scoring.

`tests/test_agent_lifecycle_matrix.py` — session matrix: unchecking an agent releases open plans
without cancelling orders, automatic pauses never release plans, an auto-enable cannot override an
admin/user disable or a quota pause.

## Command
```bash
python -m pytest tests/test_it_autoscan_order.py tests/test_v4_fixes.py tests/test_futures.py \
                 tests/test_agent_lifecycle_matrix.py -q
```

## Execution flow
1. The `env` fixture builds a temp DB + config; `http` monkeypatches `executor.signed_request`
   with a stateful fake Binance (orders, algo orders, OCO lists, positionRisk).
2. `run_auto_scan_once` / `_auto_execute_plan` / the protection jobs run for real.
3. Assertions inspect the fake exchange's recorded state **and** the SQLite ledger
   (`intent_status`, `entry_order_id`, `tp_algo_id`, `list_client_order_id`, `qty`).
4. No network, no LLM: the planner is replaced by a fixed JSON plan.
