"""Background task registry and the shared agent-selection lock.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import asyncio
import threading



# Serializes Mini App selection writes with the final order-placement check.
# user_enabled is the source of truth; an auto-enable/disable cannot race past it.
_AGENT_SELECTION_LOCK = threading.RLock()




def agent_selection_lock() -> threading.RLock:
    return _AGENT_SELECTION_LOCK



# Keep a reference to every background task. Python may GC a running task if nobody holds a
# reference (the docs say so explicitly), making the task die silently — e.g. the orphan TP/SL cleaner watcher.
_BACKGROUND_TASKS: set[asyncio.Task] = set()




def _spawn_background(coro, name: str | None = None) -> asyncio.Task | None:
    """Create a background task from a coroutine and keep a reference to it until it finishes (anti-GC).

    Python may GC a running task if nobody holds a reference (the docs say so explicitly),
    making the task die silently — e.g. the orphan TP/SL cleaner watcher. This function wraps `create_task` and
    drops the reference in the done-callback, so there is no memory leak.
    Returns None when no event loop is running (non-async context).
    """
    if coro is None:
        return None
    if isinstance(coro, asyncio.Task):
        task = coro
    else:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            # No running loop → close the coroutine to avoid the "never awaited" warning.
            try:
                coro.close()
            except Exception:
                pass
            return None
    if name:
        try:
            task.set_name(name)
        except Exception:
            pass
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task




async def shutdown_background_tasks() -> None:
    """Cancel and await all plan watchers before the Telegram loop closes."""
    import importlib

    tasks = [task for task in list(_BACKGROUND_TASKS)
             if not task.done() and task is not asyncio.current_task()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _BACKGROUND_TASKS.difference_update(tasks)
    for module_name in ("streams.futures_user_stream", "streams.spot_user_stream"):
        try:
            module = importlib.import_module(module_name)
            module.stop_all_user_streams()
        except Exception as exc:
            print(f"[SHUTDOWN] {module_name} stop failed: {exc}", flush=True)




_RECOVERY_LOCKS = {"futures": threading.Lock(), "spot": threading.Lock()}
