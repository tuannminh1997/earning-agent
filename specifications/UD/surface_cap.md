# UD — agent-count cap surfaced across layers

**AD refs**: [analyze_config](../AD/analyze_config.md), [api_server](../AD/api_server.md),
[analyze_store](../AD/analyze_store.md), [fe_settings](../AD/fe_settings.md)

## Purpose
One cap ("how many agents may be active in a tab") is enforced and surfaced consistently across
five layers: config constant, admin write, roster slice, capital filter, and the UI stepper.

## The cap
| Layer | Code | Behaviour |
|---|---|---|
| Config | `MINIAPP_AGENT_COUNT_MAX = 5` (`core/analyze_config.py`) | hard maximum |
| Persist | `set_agent_count(count)` (`core/analyze_store.py`) | clamps to `1..MINIAPP_AGENT_COUNT_MAX`, stores in `bot_settings` |
| Read | `get_agent_count()` (`core/analyze_store.py`) | returns stored value, default `5` on any error |
| API write | `POST /api/agent-count` (`api/server.py`) | admin only, then `_reset_locked_agent_configs(count)` |
| Roster & capital | `AGENT_DEFAULTS[market]` sliced by `_agents_allowed_by_admin` (`core/analyze_capital.py`) | agents beyond the cap are `locked` in the UI and excluded from capital totals |
| UI | `clampAgentCount` (`miniapp/src/lib/admin.ts`, `MIN/MAX_AGENT_COUNT = 1/5`) + `AgentActivationSheet` (`AdminSheets.tsx`) | read-only numeric input with `-` / `+` stepper buttons bounded to `1..5` |

## Reset semantics
`_reset_locked_agent_configs(count)` deletes `miniapp_agent_settings` rows for
`AGENT_DEFAULTS[market][count:]`, restoring unconfigured defaults without touching active agents or
cancelling open plans.

## Invariants
* Lowering the cap can only *reduce* the capital requirement of a session (`_session_capital_symbols`),
  never hide or orphan a live plan (`slot 1/1` continues reconciling).
* Unreadable `bot_settings` fails open to `MINIAPP_AGENT_COUNT_MAX = 5` (never `0`).

## Tests
`tests/test_agent_quota.py`,
`tests/test_capital_reserved.py::test_symbols_of_agents_beyond_the_admin_count_are_not_summed`,
`miniapp/src/test/admin.test.ts`, `miniapp/src/test/settings.test.tsx`,
`miniapp/src/test/agent-quota.test.ts`, `miniapp/src/test/agent-quota-counter.test.tsx`.
