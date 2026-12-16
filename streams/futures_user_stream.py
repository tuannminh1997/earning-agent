"""Small Binance USD-M Futures user-stream supervisor.

The stream is an acceleration path; REST reconciliation remains authoritative
after reconnects and process restarts. It is deliberately lazy-imported so the
bot can still run without websocket-client when user streams are disabled.

Improvements:
- Event deduplication using (event_type, orderId/algoId, event_time)
- listenKeyExpired handling with immediate reconnect
- Exponential backoff reconnect logic
- Daemon thread crash protection with auto-restart
- Proper handling of ORDER_TRADE_UPDATE, ALGO_UPDATE, CONDITIONAL_ORDER_TRADE_UPDATE
"""
from __future__ import annotations

import json
import os
import threading
import time

import requests

_LOCK = threading.Lock()
_THREADS: dict[int, threading.Thread] = {}
_STOP_EVENTS: dict[int, threading.Event] = {}
_LISTEN_KEYS: dict[int, str] = {}


def _enabled() -> bool:
    return (os.getenv("FUTURES_USER_STREAM_ENABLED", "0").strip().lower()
            in {"1", "true", "yes", "on"})


def _ws_base(api_base: str) -> str:
    """Base WebSocket URL for the Binance USD-M Futures user stream."""
    del api_base
    return "wss://fstream.binance.com/ws/"


def _listen_key(api_base: str, api_key: str) -> str:
    response = requests.post(
        f"{api_base}/fapi/v1/listenKey",
        headers={"X-MBX-APIKEY": api_key}, timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    key = data.get("listenKey")
    if not key:
        raise RuntimeError("Binance không trả listenKey Futures")
    return str(key)


def _keepalive(api_base: str, api_key: str, listen_key: str) -> None:
    requests.put(
        f"{api_base}/fapi/v1/listenKey",
        headers={"X-MBX-APIKEY": api_key}, params={"listenKey": listen_key}, timeout=15,
    ).raise_for_status()


def _dedup_key(event: dict) -> str | None:
    """Build a dedup key for the event. Return None if it cannot be determined.

    ORDER_TRADE_UPDATE and ALGO_UPDATE both keep the payload in `o`, but the id fields DIFFER:
    - ORDER_TRADE_UPDATE: `i` = orderId, `c` = clientOrderId, `X`/`x` = status/execType, `t` = tradeId
    - ALGO_UPDATE / CONDITIONAL_ORDER_TRADE_UPDATE: `aid` = algoId, `caid` = clientAlgoId, `X` = algoStatus
    """
    e_type = str(event.get("e") or "")
    inner = event.get("o") if isinstance(event.get("o"), dict) else {}
    if not inner and isinstance(event.get("a"), dict):
        inner = event.get("a") or {}
    if e_type == "ORDER_TRADE_UPDATE":
        order_id = inner.get("i") or inner.get("c")
        event_time = event.get("E") or event.get("T") or inner.get("T")
        status = str(inner.get("X") or inner.get("x") or "")
        trade_id = str(inner.get("t") or "")
        if order_id and event_time:
            return f"order:{order_id}:{status}:{trade_id}:{event_time}"
    elif e_type in {"ALGO_UPDATE", "CONDITIONAL_ORDER_TRADE_UPDATE"}:
        algo_id = inner.get("aid") or inner.get("caid") or inner.get("i") or inner.get("c")
        event_time = event.get("E") or event.get("T") or inner.get("tt")
        status = str(inner.get("X") or inner.get("algoStatus") or "")
        if algo_id and event_time:
            return f"algo:{algo_id}:{status}:{event_time}"
    return None


class _DedupCache:
    """Simple dedup cache with a size limit and TTL."""

    def __init__(self, max_size: int = 5000, ttl_seconds: int = 3600):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self._data: dict[str, float] = {}

    def is_duplicate(self, key: str) -> bool:
        now = time.time()
        # Purge old cache entries
        if len(self._data) > self.max_size:
            self._data = {k: v for k, v in self._data.items() if now - v < self.ttl_seconds}
        if key in self._data:
            return True
        self._data[key] = now
        return False

    def forget(self, key: str) -> None:
        """Allow a retry when the event handler failed before completing."""
        self._data.pop(key, None)


_DEDUP = _DedupCache()


def _run(user_id: int, keys: tuple[str, str]) -> None:
    stop_event = _STOP_EVENTS.get(int(user_id))
    if not stop_event:
        stop_event = threading.Event()
        with _LOCK:
            _STOP_EVENTS[int(user_id)] = stop_event

    try:
        import websocket
    except ImportError:
        print("[FUTURES_STREAM] websocket-client missing; REST reconciliation remains active", flush=True)
        return

    from execution.executor import FUTURES_API_BASE

    api_key, _secret = keys
    reconnect_delay = 1.0
    max_reconnect_delay = 60.0

    while _enabled() and not stop_event.is_set():
        ws = None
        listen_key = None
        try:
            listen_key = _listen_key(FUTURES_API_BASE, api_key)
            with _LOCK:
                _LISTEN_KEYS[int(user_id)] = listen_key
            ws = websocket.create_connection(
                _ws_base(FUTURES_API_BASE) + listen_key,
                timeout=35,
                enableTrace=False,
            )
            ws.settimeout(30)
            last_keepalive = time.time()
            reconnect_delay = 1.0  # Reset delay on successful connect
            print(f"[FUTURES_STREAM] user={user_id} connected", flush=True)

            try:
                while _enabled() and not stop_event.is_set():
                    if time.time() - last_keepalive >= 25 * 60:
                        try:
                            _keepalive(FUTURES_API_BASE, api_key, listen_key)
                        except Exception as exc:
                            print(f"[FUTURES_STREAM] user={user_id} keepalive failed: {exc}", flush=True)
                            break  # Force reconnect
                        last_keepalive = time.time()

                    try:
                        raw = ws.recv()
                    except Exception as exc:
                        if "timed out" in str(exc).lower():
                            continue
                        raise

                    if not raw:
                        raise RuntimeError("empty Futures user-stream frame")

                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    event_type = str(event.get("e") or "")

                    # Handle listenKeyExpired - must reconnect immediately
                    if event_type == "listenKeyExpired":
                        print(f"[FUTURES_STREAM] user={user_id} listenKey expired, reconnecting...", flush=True)
                        break  # Force reconnect with new listenKey

                    # Deduplication
                    dedup_key = _dedup_key(event)
                    if dedup_key and _DEDUP.is_duplicate(f"{user_id}:{dedup_key}"):
                        continue

                    if event_type in {"ORDER_TRADE_UPDATE", "ALGO_UPDATE",
                                      "CONDITIONAL_ORDER_TRADE_UPDATE"}:
                        from core.analyze import handle_futures_algo_update
                        try:
                            result = handle_futures_algo_update(user_id, keys, event)
                            if result.get("canceled") or result.get("reason") == "algo_triggered_waiting_fill":
                                print(
                                    f"[FUTURES_STREAM] user={user_id} event={event_type} "
                                    f"plan={result.get('plan_id')} status={result.get('status')} "
                                    f"reason={result.get('reason')} canceled={result.get('canceled')}",
                                    flush=True,
                                )
                            elif not result.get("handled"):
                                print(
                                    f"[FUTURES_STREAM] user={user_id} ignored {event_type}: "
                                    f"{result.get('reason')}", flush=True,
                                )
                        except Exception as exc:
                            if dedup_key:
                                _DEDUP.forget(f"{user_id}:{dedup_key}")
                            print(f"[FUTURES_STREAM] user={user_id} handler error: {exc}", flush=True)
            finally:
                if ws:
                    try:
                        ws.close()
                    except Exception:
                        pass
        except Exception as exc:
            print(f"[FUTURES_STREAM] user={user_id} disconnected: {exc}", flush=True)

        # Exponential backoff with jitter
        if _enabled() and not stop_event.is_set():
            sleep_time = min(reconnect_delay, max_reconnect_delay)
            # An Event.wait is interruptible on service shutdown; plain
            # sleep() can keep the process in deactivating state during a
            # reconnect backoff.
            if stop_event.wait(sleep_time):
                break
            reconnect_delay = min(reconnect_delay * 1.5, max_reconnect_delay)


def ensure_futures_user_stream(user_id: int, keys: tuple[str, str]) -> None:
    """Start at most one daemon stream per user; no-op unless explicitly enabled."""
    if not _enabled():
        return
    with _LOCK:
        uid = int(user_id)
        thread = _THREADS.get(uid)
        stop_event = _STOP_EVENTS.get(uid)
        if thread and thread.is_alive() and stop_event and not stop_event.is_set():
            return
        # Cleanup old stop event
        if stop_event:
            stop_event.set()
        stop_event = threading.Event()
        _STOP_EVENTS[uid] = stop_event
        thread = threading.Thread(target=_run, args=(uid, keys),
                                  name=f"futures-stream-{uid}", daemon=True)
        _THREADS[uid] = thread
        thread.start()


def stop_futures_user_stream(user_id: int, keys: tuple[str, str] | None = None) -> None:
    """Stop the user stream for a specific user and drop the listenKey.

    Do NOT send the listenKey DELETE when `keys=None`; when a key is given, call DELETE
    `/fapi/v1/listenKey` so the listenKey does not leak after the user turns autoscan off.
    """
    uid = int(user_id)
    with _LOCK:
        stop_event = _STOP_EVENTS.get(uid)
        if stop_event:
            stop_event.set()
        thread = _THREADS.get(uid)
    if thread and thread.is_alive():
        thread.join(timeout=5)
    with _LOCK:
        # A recovery tick may have started a new worker while we were joining
        # the old one. Delete only the entries that still belong to this stop.
        listen_key = None
        if _THREADS.get(uid) is thread:
            _THREADS.pop(uid, None)
        if _STOP_EVENTS.get(uid) is stop_event:
            _STOP_EVENTS.pop(uid, None)
        if _THREADS.get(uid) is None:
            listen_key = _LISTEN_KEYS.pop(uid, None)
    if keys and listen_key:
        try:
            from execution.executor import FUTURES_API_BASE
            requests.delete(f"{FUTURES_API_BASE}/fapi/v1/listenKey",
                            headers={"X-MBX-APIKEY": keys[0]},
                            params={"listenKey": listen_key}, timeout=10)
        except Exception:
            pass


def stop_all_user_streams() -> None:
    """Stop all daemon stream workers without requiring API keys."""
    with _LOCK:
        events = list(_STOP_EVENTS.values())
        threads = list(_THREADS.values())
        _STOP_EVENTS.clear()
        _THREADS.clear()
        _LISTEN_KEYS.clear()
    for event in events:
        event.set()
    for thread in threads:
        if thread.is_alive():
            thread.join(timeout=5)
