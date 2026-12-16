"""Binance Spot user-stream supervisor.

The stream is an acceleration path; REST reconciliation remains authoritative
after reconnects and process restarts. It is deliberately lazy-imported so the
bot can still run without websocket-client when user streams are disabled.

Differences vs Futures stream:
- Events are REST-style: executionReport / listStatus / outboundAccountPosition
- OCO lists use orderListId/listClientOrderId instead of algoId/clientAlgoId
- A single symbol can hold several plans; events must be mapped by clientOrderId
  so one plan's cancel never touches another plan's protection

Improvements:
- Event deduplication using (event_type, clientOrderId/lastOrderId, event_time)
- listenKeyExpired handling with immediate reconnect
- Exponential backoff reconnect logic
- Daemon thread crash protection with auto-restart
- Stream failure never fails an order — REST reconciliation covers it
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
    return (os.getenv("SPOT_USER_STREAM_ENABLED", "0").strip().lower()
            in {"1", "true", "yes", "on"})


def _ws_base(api_base: str) -> str:
    del api_base
    return "wss://stream.binance.com:9443/ws/"


def _listen_key(api_base: str, api_key: str) -> str:
    response = requests.post(
        f"{api_base}/api/v3/userDataStream",
        headers={"X-MBX-APIKEY": api_key}, timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    key = data.get("listenKey")
    if not key:
        raise RuntimeError("Binance không trả listenKey Spot")
    return str(key)


def _keepalive(api_base: str, api_key: str, listen_key: str) -> None:
    requests.put(
        f"{api_base}/api/v3/userDataStream",
        headers={"X-MBX-APIKEY": api_key}, params={"listenKey": listen_key}, timeout=15,
    ).raise_for_status()


def _dedup_key(event: dict) -> str | None:
    """Build a dedup key for a Spot event. Return None if it cannot be determined.

    Per the Spot user-data-stream docs:
    - executionReport: `i` = orderId, `c` = clientOrderId, `E` = event time
    - listStatus: `g` = orderListId, `C` = listClientOrderId, `E` = event time
    - outboundAccountPosition: `E` = event time (no order id)
    """
    e_type = str(event.get("e") or "")
    event_time = event.get("E") or event.get("T")
    if e_type == "executionReport":
        order_id = event.get("i") or event.get("c")
        status = str(event.get("X") or event.get("x") or "")
        trade_id = str(event.get("t") or "")
        if order_id and event_time:
            return f"exec:{order_id}:{status}:{trade_id}:{event_time}"
    elif e_type == "listStatus":
        list_id = event.get("g") or event.get("C")
        status = str(event.get("L") or event.get("l") or "")
        if list_id and event_time:
            return f"list:{list_id}:{status}:{event_time}"
    elif e_type == "outboundAccountPosition":
        if event_time:
            return f"bal:{event_time}"
    return None


class _DedupCache:
    """Simple dedup cache with a size limit and TTL."""

    def __init__(self, max_size: int = 5000, ttl_seconds: int = 3600):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self._data: dict[str, float] = {}

    def is_duplicate(self, key: str) -> bool:
        now = time.time()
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
        print("[SPOT_STREAM] websocket-client missing; REST reconciliation remains active", flush=True)
        return

    from execution.executor import SPOT_API_BASE

    api_key, _secret = keys
    reconnect_delay = 1.0
    max_reconnect_delay = 60.0

    while _enabled() and not stop_event.is_set():
        ws = None
        listen_key = None
        try:
            listen_key = _listen_key(SPOT_API_BASE, api_key)
            with _LOCK:
                _LISTEN_KEYS[int(user_id)] = listen_key
            ws = websocket.create_connection(
                _ws_base(SPOT_API_BASE) + listen_key,
                timeout=35,
                enableTrace=False,
            )
            ws.settimeout(30)
            last_keepalive = time.time()
            reconnect_delay = 1.0  # Reset delay on successful connect
            print(f"[SPOT_STREAM] user={user_id} connected", flush=True)

            try:
                while _enabled() and not stop_event.is_set():
                    if time.time() - last_keepalive >= 25 * 60:
                        try:
                            _keepalive(SPOT_API_BASE, api_key, listen_key)
                        except Exception as exc:
                            print(f"[SPOT_STREAM] user={user_id} keepalive failed: {exc}", flush=True)
                            break  # Force reconnect
                        last_keepalive = time.time()

                    try:
                        raw = ws.recv()
                    except Exception as exc:
                        if "timed out" in str(exc).lower():
                            continue
                        raise

                    if not raw:
                        raise RuntimeError("empty Spot user-stream frame")

                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    event_type = str(event.get("e") or "")

                    # listenKeyExpired → reconnect immediately
                    if event_type == "listenKeyExpired":
                        print(f"[SPOT_STREAM] user={user_id} listenKey expired, reconnecting...", flush=True)
                        break

                    # Deduplication — a duplicate event (reconnect/network) must not be processed twice
                    dedup_key = _dedup_key(event)
                    if dedup_key and _DEDUP.is_duplicate(f"{user_id}:{dedup_key}"):
                        continue

                    if event_type in {"executionReport", "listStatus", "outboundAccountPosition"}:
                        from core.analyze import handle_spot_user_event
                        try:
                            handle_spot_user_event(user_id, keys, event)
                        except Exception as exc:
                            if dedup_key:
                                _DEDUP.forget(f"{user_id}:{dedup_key}")
                            print(f"[SPOT_STREAM] user={user_id} handler error: {exc}", flush=True)
            finally:
                if ws:
                    try:
                        ws.close()
                    except Exception:
                        pass
        except Exception as exc:
            print(f"[SPOT_STREAM] user={user_id} disconnected: {exc}", flush=True)

        # Exponential backoff with jitter
        if _enabled() and not stop_event.is_set():
            sleep_time = min(reconnect_delay, max_reconnect_delay)
            # Make SIGTERM shutdown interrupt reconnect backoff immediately.
            if stop_event.wait(sleep_time):
                break
            reconnect_delay = min(reconnect_delay * 1.5, max_reconnect_delay)


def ensure_spot_user_stream(user_id: int, keys: tuple[str, str]) -> None:
    """Start at most one daemon stream per user; no-op unless explicitly enabled."""
    if not _enabled():
        return
    with _LOCK:
        uid = int(user_id)
        thread = _THREADS.get(uid)
        stop_event = _STOP_EVENTS.get(uid)
        if thread and thread.is_alive() and stop_event and not stop_event.is_set():
            return
        if stop_event:
            stop_event.set()
        stop_event = threading.Event()
        _STOP_EVENTS[uid] = stop_event
        thread = threading.Thread(target=_run, args=(uid, keys),
                                  name=f"spot-stream-{uid}", daemon=True)
        _THREADS[uid] = thread
        thread.start()


def stop_spot_user_stream(user_id: int, keys: tuple[str, str] | None = None) -> None:
    """Stop the user stream for a specific user and drop the listenKey.

    Do NOT send the listenKey DELETE when `keys=None`; when a key is given, call DELETE
    `/api/v3/userDataStream` so the listenKey does not leak after the user turns autoscan off.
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
        # Keep the tracking of a worker that a recovery tick started meanwhile.
        listen_key = None
        if _THREADS.get(uid) is thread:
            _THREADS.pop(uid, None)
        if _STOP_EVENTS.get(uid) is stop_event:
            _STOP_EVENTS.pop(uid, None)
        if _THREADS.get(uid) is None:
            listen_key = _LISTEN_KEYS.pop(uid, None)
    if keys and listen_key:
        try:
            from execution.executor import SPOT_API_BASE
            requests.delete(f"{SPOT_API_BASE}/api/v3/userDataStream",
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
