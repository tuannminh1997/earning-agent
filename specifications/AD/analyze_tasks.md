# AD — `core/analyze_tasks.py`

## Purpose
Owns the process-wide **background task registry** (anti-GC) and the **agent-selection lock**
that serialises Mini App selection writes against the final order-placement check.

## Public API / entry points
| Symbol | Role |
|---|---|
| `agent_selection_lock()` | returns the shared re-entrant `threading.RLock` |
| `_spawn_background(coro, name=None)` | creates an `asyncio.Task`, keeps a reference until done, returns `None` when no loop runs |
| `shutdown_background_tasks()` | cancels + awaits every active background watcher, then calls `stop_all_user_streams()` on both `streams.futures_user_stream` and `streams.spot_user_stream` |
| `_RECOVERY_LOCKS` | `{"futures": Lock, "spot": Lock}` used by recovery entry points |

## Inputs / outputs
* `_spawn_background`: coroutine (or `Task`) → `asyncio.Task | None`.
* `shutdown_background_tasks`: no input, returns `None`; wired into Telegram `post_shutdown`.

## Data / state it owns
`_BACKGROUND_TASKS: set[asyncio.Task]` — tasks are automatically discarded on completion so the set
never leaks. Holds no DB state.

## Dependencies
* **Depends on**: `asyncio`, `importlib`, `threading`; lazily `streams.futures_user_stream` and
  `streams.spot_user_stream` (`stop_all_user_streams`).
* **Depended on by**: `bot.py` (`shutdown_bot`), `core/analyze_scan.py` (`agent_selection_lock`),
  `core/analyze.py` and `core/analyze_protection.py` (`_spawn_background`), `trading/recovery.py`
  (`_RECOVERY_LOCKS`).

## Failure modes
* No running event loop → coroutine is closed cleanly (no "never awaited" warning) and `None` is
  returned.
* Shutdown is idempotent: completed tasks and the current task are skipped, and any stream-stop
  exception is logged (`[SHUTDOWN] ... stop failed`) rather than aborting shutdown.
* The selection lock is re-entrant (`RLock`) so nested enable/placement checks never deadlock.
