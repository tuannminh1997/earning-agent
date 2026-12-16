# AD — `trading/protection.py`

## Purpose
Protection state machine for live plans: reconcile TP/SL per plan from exchange truth, react to
user-stream events, top up isolated margin **once** per plan, maintain the capital flags
(`margin_funded`, `entry_margin`, `margin_target`), classify flat closes, and clean up stale/orphan
bot algos and Spot OCO lists.

## Public API / entry points
| Symbol | Role |
|---|---|
| `reconcile_futures_plan_protection(user_id=None)` | REST reconcile per plan (`{candidates, released, triggered, waiting, failed}`); prioritizes `triggered_ids` (`SL` / `TP2` / `TP1`), extracts real exit `close_price` from `futures_user_trades` / `actualPrice`, and classifies flat closes via `resolve_futures_flat_close` |
| `handle_futures_algo_update(user_id, keys, event)` | Futures user-stream handler (`ORDER_TRADE_UPDATE`, `ALGO_UPDATE`, `CONDITIONAL_ORDER_TRADE_UPDATE`) |
| `handle_spot_user_event(user_id, keys, event)` | Spot user-stream handler (`executionReport`, `listStatus`, resolving `ALL_DONE` leg fills via `spot_protection_state` so SL/TP PnL and `close_price` are recorded) |
| `_futures_topup_isolated_margin(user_id, keys, plan_id)` | pumps ISOLATED margin **once** up to `margin_target` (`need = max(0, margin_target − isolatedWallet)`) |
| `_mark_margin_funded` / `_clear_margin_funded` / `reconcile_margin_funded_flags(user_id=None)` | latches `margin_funded=1` after the one pump (or when already ≥ target); clears **only** on definitive rejection or when the position no longer exists (never on `equity < target`) |
| `_set_plan_margin_target(user_id, plan_id, target, allow_lower=False)` / `_set_plan_entry_margin(user_id, plan_id, margin)` | write-once `margin_target` repair (`allow_lower=True` on partial fills) and `entry_margin` refresh on fill |
| `_set_plan_topup_state` / `_topup_backoff_seconds` / `_topup_backoff_waiting` / `_topup_outcome_ambiguous` | persisted non-blocking backoff (`30 s → 2 min → 10 min`) and network-ambiguity guard (`ExecutorError(-1000)` never double-posts) |
| `_can_release_futures_protection(keys, symbol, entry_order_id)` | confirms entry closed **and** flat position before releasing orphan algos |
| `cancel_stale_futures_algos` / `cancel_stale_spot_ocos` / `ensure_no_futures_orphan_protection(user_id=None)` | cancels bot-shaped algos/OCOs belonging to no live ledger plan while preserving live plans and user orders |

## Key invariants
* **Unknown never acts**: unreadable `openAlgoOrders`/history or `positionRisk` never cancels
  protection or clears `margin_funded`.
* **Single-TP new plans**: one chosen TP leg + one SL leg cover 100 % of qty (`muc_tieu_chot` →
  `tp1_share` `1.0` or `0.0`); legacy split plans (`0 < tp1_share < 1`) retain two-tranche handling.
* **Pump once, never feed losses**: `margin_target` (`C × max(1, L × 5 %)`) and entry `leverage` are
  frozen write-once on the ledger row (refuses with `[TOPUP_NO_TARGET]` if both are missing). One
  POST per tick max, zero `time.sleep`, and `margin_funded=1` stays latched even when equity drops
  in loss.

## Dependencies
* **Depends on**: `execution.executor`, `credentials.key_store`, `core.analyze_capital`,
  `core.analyze` / `trading.recovery` (`_mark_signal_closed`, `_update_signal_fields`,
  `_cleanup_futures_plan_algos`, `_mark_futures_plan_closing`), `streams.*`, `trading.pnl`.
* **Depended on by**: `streams/futures_user_stream.py`, `streams/spot_user_stream.py`,
  `scheduler/symbol_control.py`, `core/analyze_scan.py`, `core/analyze_protection.py`,
  `core/analyze.py`.

## Tests
`tests/test_margin_topup_once.py`, `tests/test_margin_topup.py`, `tests/test_capital_invariant.py`,
`tests/test_flat_close_classification.py`, `tests/test_protection_chaos.py`.
