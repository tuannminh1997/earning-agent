# AD — `core/analyze_llm.py`

## Purpose
All LLM transport over OpenRouter: single-attempt HTTP calls, supplier failover, deadline-aware
retries, optional continuation on token-limit stops, the **fail-closed** second-opinion plan
reviewer (`/api/alpha/decisions`), and the planner entry point (`request_json_analysis`).

## Public API / entry points
| Symbol | Role |
|---|---|
| `request_json_analysis(system_prompt, user_prompt)` | planner call (`allow_continuation=False`, `temperature=PLANNER_TEMPERATURE` default `0.2`, auto-fallback if provider rejects `response_format` or `temperature`) → raw JSON text |
| `create_with_continuation(...)` | retry loop over `llm_create_once` + optional `length` continuation (`PLANNER_MAX_CONTINUATIONS`, default `0`) |
| `llm_create_once(...)` | single logical attempt across `PLANNER_SUPPLIER` (if configured) within the remaining timeout budget |
| `_openrouter_create_once(...)` | raw `requests.post` to OpenRouter `/chat/completions` + error classification |
| `_review_plan_if_enabled(mode, symbol, market_packet, plan, roles=None)` | optional async reviewer gate (`PLAN_REVIEWER_ENABLED`); **fail-closed** on error |
| `_openrouter_review_plan(mode, symbol, market_packet, plan, roles=None)` / `_plan_reviewer_payload(...)` | synchronous OpenRouter `/api/alpha/decisions` call and dynamic-frame payload builder |
| `_review_verdict_answer(payload)` / `_review_verdict_fields(review)` / `_review_rejection_reason(review, after_repair=False)` | hard-rule veto extraction (`PASS`/`REJECT`) and DB ledger field/reason formatters |
| `_is_transient_llm_error(exc)` / `_is_supplier_retryable(exc)` / `_is_no_provider_error(exc)` / `_is_length_stop(stop_reason)` / `_remaining_llm_timeout(timeout, deadline)` | retry, supplier-failover and deadline helpers |
| `get_ai_model_name()` / `get_ai_provider_label()` / `ensure_ai_config()` | model/provider labels and startup/call-time `OPENROUTER_API_KEY` check |
| `build_local_reasoning_summary(full_response, limit=420)` | extracts `kich_hoat` / `ly_do` / `rui_ro` from JSON plans (or legacy headings) into a short summary |

## Inputs / outputs
* Input: system prompt, user prompt (market packet), env-configured model/timeout/reasoning/supplier,
  and optional `roles=(trigger, structure, context)` for the reviewer.
* Output:
  * Planner: raw model string (JSON object text).
  * Reviewer: `{enabled, scores, total, passed, verdict, veto, reason, model}` when enabled (or
    `{enabled: False, passed: True, verdict: "OFF", ...}` when `PLAN_REVIEWER=0`, or
    `{enabled: True, passed: False, verdict: "ERROR", failed_closed: True, ...}` on exception).
    The reviewer **never mutates** `plan["sl"]` or any price field.

## Data / state it owns
Stateless HTTP client logic reading module config from `core.analyze_config`. Ledger columns
(`reviewer_verdict`, `reviewer_reason`) are persisted by the Auto Scan callers.

## Dependencies
* **Depends on**: `requests` (direct HTTP calls — no `openai` SDK), `core.analyze_config`
  (`OPENROUTER_*`, `PLANNER_*`, `PLAN_REVIEWER_*`, `_REVIEW_SCORE_CRITERIA`,
  `_PLAN_REVIEW_QUESTIONS`), `core.analyze_prompts` (`_mode_frame_roles`, `sanitize_user_output`),
  `core.analyze_utils` (`_truncate_text`), and lazily `trading.engine_plan._extract_json_object`.
* **Depended on by**: `core/analyze_analysis.py`, `core/analyze.py`, `tests/test_plan_reviewer.py`,
  `tests/test_planner_supplier.py`.

## Failure modes
* Missing `OPENROUTER_API_KEY` → `ensure_ai_config()` raises `RuntimeError`; nothing is placed.
* Transient errors (`429`, `500`, `502`, `503`, `504`, timeouts, connection resets, empty content)
  are retried by `_is_transient_llm_error` inside `PLANNER_API_RETRIES` within the remaining
  deadline, and fail over across `PLANNER_SUPPLIER` when configured.
* If every configured `PLANNER_SUPPLIER` slug fails with "no endpoints/providers found", one
  unconstrained fallback call is attempted and logged (`[LLM_SUPPLIER]`, plain text without emoji).
* `request_json_analysis` runs with `allow_continuation=False` so a truncated planner response is
  rejected cleanly rather than hanging across multiple continuation rounds.
* **Fail-closed reviewer**: when `PLAN_REVIEWER=1`, any HTTP/timeout/schema error in
  `_openrouter_review_plan` returns `passed=False, verdict="ERROR", failed_closed=True` and blocks
  the plan rather than letting an unreviewed order through.
