# AD — `streams/` (futures + spot user streams)

## Purpose
Two optional daemon supervisors that subscribe to Binance user-data streams and forward
terminal order events to `trading/protection.py`. They are an **acceleration path only** —
REST reconciliation stays authoritative after reconnects and restarts.

## Public API / entry points
`streams/futures_user_stream.py`: `ensure_futures_user_stream(user_id, keys)`,
`stop_futures_user_stream(user_id, keys=None)`, `stop_all_user_streams()`,
`_enabled()` (env `FUTURES_USER_STREAM_ENABLED`, default **off**), `_ws_base`
(`wss://fstream.binance.com/ws/`), `_dedup_key` (incorporates order/algo status and trade id across
`ORDER_TRADE_UPDATE`, `ALGO_UPDATE` and `CONDITIONAL_ORDER_TRADE_UPDATE`), `_DedupCache`.
`streams/spot_user_stream.py`: the same shape with `SPOT_USER_STREAM_ENABLED`,
`wss://stream.binance.com:9443/ws/`, status/trade-aware `_dedup_key`, and `executionReport` /
`listStatus` / `outboundAccountPosition` routed to `handle_spot_user_event`.

## Inputs / outputs
Input: `user_id` + decrypted `(api_key, secret)`. Output: handler calls only; logs
`[FUTURES_STREAM] user=… plan=… canceled=[…]` and `[SPOT_STREAM] …`.

## Data / state it owns
`_THREADS`, `_STOP_EVENTS`, `_LISTEN_KEYS` (per user, under `_LOCK`) and one module-level
`_DedupCache` (5 000 keys, 1 h TTL). A `listenKey` is created per connection and deleted on
`stop_*` when keys are supplied.

## Dependencies
* **Depends on**: `websocket-client` (lazy import), `requests`, `execution.executor` (hosts),
  `core.analyze` (`handle_futures_algo_update`, `handle_spot_user_event`).
* **Depended on by**: `core/analyze_scan.py` (after placing an order),
  `trading/protection.py` / `trading/recovery.py` (ensure a stream exists),
  `core/analyze_tasks.py::shutdown_background_tasks`, `api/server.py` (`_stop_user_streams`).

## Failure modes
* Disabled by default: `ensure_*` is a no-op, so the bot runs without `websocket-client`.
* `listenKeyExpired` → immediate reconnect with a fresh key.
* Reconnects use exponential backoff (1 s → 60 s) via `stop_event.wait`, so SIGTERM is
  honoured during a backoff.
* Duplicate frames (reconnect replays) are dropped by the dedup key; the key is **forgotten**
  when the handler raises, so a failed event can be retried.
* A stream failure never fails an order — the caller logs and REST reconciliation covers it.
* Only one thread per user can exist; a stale stop event is replaced.
