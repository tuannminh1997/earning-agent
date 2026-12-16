#!/usr/bin/env python3
"""Replay the owner's pre-placement gates (A2, A4) over a JSON export of closed plans.

READ-ONLY and OFFLINE-CAPABLE. It answers one question the owner asks about every fix:
*"would the new gates have refused the plans we actually took — and what would the surviving
set have earned?"*

What it does
------------
1. Reads a JSON export of CLOSED plans (``--trades FILE``; when that flag is absent it uses
   ``scratchpad/closed_trades.json`` if it exists).
2. For every plan it reads the 4H / 1H / 1D candles **as of the plan's own timestamp** (never
   later — no look-ahead) through the public Binance klines endpoint, and caches the RAW candles
   to ``--cache klines.json`` so a second run needs no network at all (``--offline`` never
   fetches).
3. Runs the production maths (`trading.plan_gates`, the same module the scan uses) on each plan:
   the ``clamp(ATR7(4H)%, 3 %, 6 %)`` buffer with its 4 % unreadable-ATR fallback (A4) and the
   "only widen" SL (A2). A1/A3/C1/C3 no longer skip (they are telemetry), so the only refusal the
   replay can still reproduce is a malformed plan.
4. Prints one table row per plan (id, date, ATR, buffer, resulting ``SL_total`` or the SKIP
   reason), then the PnL of the surviving set using each plan's own recorded close.

What it must NEVER do
---------------------
* import or open the running bot's database (no ``core.analyze``/``core.analyze_store`` — the
  klines are fetched here with plain ``requests``, and ``trading.plan_gates`` is pure math),
* write anything except the kline cache file,
* place, cancel or modify anything: no signed request is ever built.

Usage
-----
    python scripts/replay_gates.py                       # default trades path if it exists
    python scripts/replay_gates.py --trades export.json --cache klines.json
    python scripts/replay_gates.py --offline             # cache only, never touch the network
    python scripts/replay_gates.py --verbose             # also print the gate log lines

Accepted JSON shapes
---------------------
A list of plans, or a dict holding them under ``trades`` / ``plans`` / ``signals`` / ``data`` /
``rows``. Field names may be the ledger columns (``plan_id``, ``exchange_symbol``, ``direction``,
``entry_price``, ``sl``, ``tp1``, ``tp2``, ``close_price``, ``closed_at``, ``realized_pnl``) or
their shorter aliases (``id``, ``symbol``, ``quyet_dinh``, ``entry``, ``exit``, ``date``,
``pnl``). See :func:`_plan_record` for the exact tolerance.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# The table speaks Vietnamese and carries `%`/`→`: a cp1252 console (plain `cmd.exe`) would
# otherwise raise UnicodeEncodeError while printing the very rows this script exists for.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

from trading import plan_gates  # noqa: E402  (path bootstrap must run first)

DEFAULT_TRADES = REPO_ROOT / "scratchpad" / "closed_trades.json"
DEFAULT_CACHE = Path("klines.json")
FUTURES_KLINES_URL = os.getenv("BINANCE_FUTURES_KLINES_URL", "https://fapi.binance.com/fapi/v1/klines")

# Candles per interval. The 4H frame needs >= 50 candles for EMA50 and >= 21 for the ATR14 /
# pivot window; the 1D frame needs 200 for the C1 LONG block's EMA200.
FRAME_LIMIT = {"4h": 400, "1h": 400, "1d": 300}
# Order the frame names the way `plan_gates` consumes them.
FRAME_KEYS = {"4h": "4H", "1h": "1H", "1d": "1D"}

# Extra decimals for the ATR column: a 0.03 % ATR difference is what decides a 5 % buffer skip.
ATR_DECIMALS = 2


# ─── the JSON export ──────────────────────────────────────────────────────────────────────
def _first(record: dict, *names):
    """The first non-empty value among ``names`` (the export is a copy of ledger rows)."""
    for name in names:
        if name in record:
            value = record[name]
            if value is not None and value != "":
                return value
    return None


def _number(record: dict, *names):
    value = _first(record, *names)
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _stamp(record: dict) -> datetime | None:
    """The moment the GATES ran = when the plan was written.

    ``created_at``/``sent_at`` first — gating on ``closed_at`` would read candles the planner
    never saw (look-ahead). ``closed_at``/``date`` are only the fallback of an export that
    carries nothing else.
    """
    raw = _first(record, "created_at", "sent_at", "opened_at", "date", "closed_at", "timestamp")
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        if value > 1e11:                     # epoch milliseconds
            value /= 1000.0
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
        else:
            return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _symbol(record: dict) -> str:
    """`exchange_symbol` when present, else the ticker with the quote asset completed."""
    raw = _first(record, "exchange_symbol", "symbol", "binance_symbol", "coin")
    symbol = str(raw or "").strip().upper()
    if not symbol:
        return ""
    if not any(symbol.endswith(quote) for quote in ("USDT", "USDC", "BUSD", "FDUSD", "TUSD")):
        symbol += "USDT"
    return symbol


def _direction(record: dict) -> str:
    return str(_first(record, "direction", "quyet_dinh", "side", "final_direction") or "").strip().upper()


def _plan_record(record: dict) -> dict:
    """Normalise one export row into the flat dict this script works with."""
    entry = _number(record, "entry_price", "entry", "entry_mid", "gia_vao")
    low = _number(record, "entry_thap", "entry_low")
    high = _number(record, "entry_cao", "entry_high")
    if entry is None and low is not None and high is not None:
        entry = (low + high) / 2.0
    if entry is None:
        entry = low if low is not None else high
    stamp = _stamp(record)
    return {
        "id": str(_first(record, "plan_id", "id", "session_id") or "?"),
        "symbol": _symbol(record),
        "mode": str(_first(record, "mode", "market") or "futures").strip().lower(),
        "direction": _direction(record),
        "entry": entry,
        "entry_low": low if low is not None else entry,
        "entry_high": high if high is not None else entry,
        "sl": _number(record, "sl", "sl_original", "stop_loss"),
        "tp1": _number(record, "tp1", "take_profit_1"),
        "tp2": _number(record, "tp2", "take_profit_2"),
        "close_price": _number(record, "close_price", "exit", "exit_price", "close"),
        "close_reason": _first(record, "close_reason", "reason"),
        "pnl": _number(record, "realized_pnl", "pnl", "profit", "pnl_usdt"),
        "qty": _number(record, "qty", "notional"),
        "stamp": stamp,
        "raw": record,
    }


def load_trades(path: Path) -> list[dict]:
    """Every plan of the export, normalised and sorted by (timestamp, id) — deterministic order."""
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict):
        rows = None
        for key in ("trades", "plans", "signals", "data", "rows", "items", "results"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
        if rows is None:
            rows = [payload]                       # a single plan exported as one object
    elif isinstance(payload, list):
        rows = payload
    else:
        raise SystemExit(f"[replay] {path}: không đọc được JSON (cần list hoặc object)")
    plans = [_plan_record(row) for row in rows if isinstance(row, dict)]
    plans.sort(key=lambda plan: (plan["stamp"] or datetime.min.replace(tzinfo=timezone.utc), plan["id"]))
    return plans


# ─── klines (public read + RAW cache, the only file this script writes) ───────────────────
class KlineCache:
    """``{ "SYMBOL|INTERVAL|YYYY-MM-DD": [[ts, open, high, low, close, volume], …] }``.

    The key carries the UTC DAY the plan was created on, and the fetch is pinned with
    ``endTime = end of that day``: the same plan therefore always replays against exactly the
    same candles, no matter when the script runs (a re-run is a byte-identical table).
    """

    def __init__(self, path: Path, offline: bool = False) -> None:
        self.path = path
        self.offline = offline
        self.data: dict[str, list] = {}
        self.fetched = 0
        self.hits = 0
        self.dirty = False
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    loaded = json.load(handle)
                if isinstance(loaded, dict):
                    self.data = {
                        str(key): value for key, value in loaded.items()
                        if isinstance(value, list) and value
                    }
            except (json.JSONDecodeError, OSError) as exc:
                print(f"[replay] cảnh báo: cache {path} không đọc được ({exc}) → bỏ qua", flush=True)

    def candles(self, symbol: str, interval: str, stamp: datetime) -> list | None:
        """The raw candles of ``interval`` for ``symbol`` as of ``stamp`` (cached)."""
        day = stamp.astimezone(timezone.utc).strftime("%Y-%m-%d")
        key = f"{symbol}|{interval}|{day}"
        if key in self.data:
            self.hits += 1
            return self.data[key]
        if self.offline:
            return None
        rows = self._fetch(symbol, interval, day)
        if rows is None:
            return None
        self.data[key] = rows
        self.fetched += 1
        self.dirty = True
        return rows

    def _fetch(self, symbol: str, interval: str, day: str) -> list | None:
        import requests

        end = datetime.strptime(day, "%Y-%m-%d").replace(hour=23, minute=59, second=59,
                                                         tzinfo=timezone.utc)
        params = {
            "symbol": symbol,
            "interval": interval,
            "limit": FRAME_LIMIT.get(interval, 400),
            "endTime": int(end.timestamp() * 1000),
        }
        try:
            response = requests.get(FUTURES_KLINES_URL, params=params, timeout=20)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - a replay row without klines is reported, not fatal
            print(f"[replay] {symbol} {interval} {day}: không lấy được klines "
                  f"({type(exc).__name__}: {str(exc)[:120]})", flush=True)
            return None
        if not isinstance(payload, list) or not payload:
            return None
        return [[int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]),
                 float(row[5])] for row in payload]

    def save(self) -> None:
        if not self.dirty:
            return
        payload = {key: self.data[key] for key in sorted(self.data)}
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"))
        print(f"[replay] cache: +{self.fetched} bộ klines → {self.path}", flush=True)


def _frame(rows: list | None, stamp: datetime):
    """Candles → the indicator frame `plan_gates` reads, cut at the plan's own timestamp."""
    if not rows:
        return None
    import pandas as pd

    from trading.engine_indicators import add_indicators_futures

    frame = pd.DataFrame([{"timestamp": row[0], "open": row[1], "high": row[2], "low": row[3],
                           "close": row[4], "volume": row[5]} for row in rows])
    # NO LOOK-AHEAD: only candles that had already closed when the plan was written.
    cutoff = int(stamp.astimezone(timezone.utc).timestamp() * 1000)
    frame = frame[frame["timestamp"] <= cutoff].reset_index(drop=True)
    if frame.empty:
        return None
    return add_indicators_futures(frame)


def frames_for_plan(cache: KlineCache, plan: dict) -> tuple[dict, object]:
    """`(frames, frame_1d)` for one plan — the same inputs `evaluate_futures_plan` gets live."""
    stamp = plan["stamp"]
    if stamp is None or not plan["symbol"]:
        return {}, None
    frames = {}
    for interval, key in FRAME_KEYS.items():
        if interval == "1d":
            continue
        frames[key] = _frame(cache.candles(plan["symbol"], interval, stamp), stamp)
    frame_1d = _frame(cache.candles(plan["symbol"], "1d", stamp), stamp)
    return frames, frame_1d


# ─── the gates + the table ────────────────────────────────────────────────────────────────
def _usable(frame) -> bool:
    """A frame `plan_gates` can actually read (never a bare truth test: pandas raises on it)."""
    return frame is not None and not getattr(frame, "empty", True)


def replay_plan(cache: KlineCache, plan: dict) -> dict:
    """Run A2 + A4 (+ malformed-plan refusal) on one export row → the row this script prints."""
    row = dict(plan)
    if plan["mode"] not in ("futures", "perp", ""):
        row.update(verdict="n/a", detail="SPOT — gates (A/C) chỉ áp dụng cho Futures")
        return row
    if plan["direction"] not in ("LONG", "SHORT", "BUY", "SELL"):
        row.update(verdict="n/a", detail=f"hướng không hợp lệ: {plan['direction'] or '?'}")
        return row
    frames, frame_1d = frames_for_plan(cache, plan)
    if not _usable(frames.get("4H")) and not _usable(frames.get("1H")):
        row.update(verdict="n/a", detail="không có klines (offline + cache trống?)")
        return row
    gate_plan = {
        "quyet_dinh": plan["direction"],
        "entry_thap": plan["entry_low"],
        "entry_cao": plan["entry_high"],
        "sl": plan["sl"],
        "tp1": plan["tp1"],
        "tp2": plan["tp2"],
    }
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        verdict = plan_gates.evaluate_futures_plan(
            plan["direction"], gate_plan, frames, symbol=plan["symbol"], frame_1d=frame_1d)
    row.update(
        atr_pct=verdict.get("atr_pct"),
        buffer_pct=verdict.get("buffer_pct"),
        atr_fallback=verdict.get("atr_fallback"),
        sl_final=verdict.get("sl_final"),
        sl_total_pct=verdict.get("sl_total_pct"),
        structure_4h=verdict.get("structure_4h"),
        code=verdict.get("code"),
        reason=verdict.get("reason") or "",
        logs=log.getvalue().strip(),
        verdict="ok" if verdict.get("ok") else "SKIP",
        detail="" if verdict.get("ok") else _short_reason(verdict),
        plan=verdict.get("plan") or {},
    )
    return row


def _short_reason(verdict: dict) -> str:
    """One-line SKIP explanation (the `[SCAN_SKIP]` line without its prefix boilerplate)."""
    code = verdict.get("code")
    buffer_pct = verdict.get("buffer_pct")
    sl_total = verdict.get("sl_total_pct")
    if code == "sl_buffer":
        return (f"A1 bỏ slot: buffer {buffer_pct * 100:.2f}% >= "
                f"{plan_gates.SL_BUFFER_SKIP_PCT * 100:.0f}%"
                " (A1 đã bỏ — chỉ spot mới chặn theo buffer)")
    if code == "sl_total":
        return (f"A3 bỏ slot: SL_total {sl_total * 100:.2f}%"
                " (A3 đã bỏ — chỉ còn là telemetry)")
    if code == "entry_chase":
        return "C3 bỏ slot (C3 đã bỏ — chỉ còn telemetry)"
    if code == "trend":
        return f"C1 bỏ slot: {verdict.get('trend_line') or 'ngược xu hướng khung lớn'}"
    text = str(verdict.get("reason") or "").replace("[SCAN_SKIP]", "").strip()
    return f"{code}: {text}" if text else str(code or "?")


def _fmt_pct(value, decimals: int = 2) -> str:
    return "n/a" if value is None else f"{value * 100:.{decimals}f}%"


def _fmt_num(value, decimals: int = 4) -> str:
    if value is None:
        return "n/a"
    text = f"{value:.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _fmt_pnl(value) -> str:
    return "n/a" if value is None else f"{value:+.2f}"


def _plan_pnl(plan: dict) -> float | None:
    """The plan's own recorded PnL (USDT); derived from the recorded close when absent."""
    if plan["pnl"] is not None:
        return plan["pnl"]
    if plan["close_price"] is None or plan["entry"] is None or plan["entry"] <= 0:
        return None
    direction = 1.0 if plan["direction"] in ("LONG", "BUY") else -1.0
    move = (plan["close_price"] - plan["entry"]) / plan["entry"] * direction
    notional = plan["qty"] if plan["qty"] else plan["entry"]
    return move * notional


def print_table(rows: list[dict], verbose: bool = False) -> None:
    header = (f"{'plan id':<26} {'date':<16} {'dir':<5} {'ATR14(4H)':>9} {'buffer':>7} "
              f"{'SL_total':>8}  {'verdict':<6} {'pnl':>9}  detail")
    print(header)
    print("-" * len(header))
    for row in rows:
        stamp = row["stamp"].strftime("%Y-%m-%d %H:%M") if row["stamp"] else "?"
        atr = (f"{row['atr_pct']:.{ATR_DECIMALS}f}%" if row.get("atr_pct") is not None
               else ("fallback" if row.get("atr_fallback") else "n/a"))
        print(f"{row['id'][:26]:<26} {stamp:<16} {row['direction'][:5]:<5} {atr:>9} "
              f"{_fmt_pct(row.get('buffer_pct')):>7} {_fmt_pct(row.get('sl_total_pct')):>8}  "
              f"{row['verdict']:<6} {_fmt_pnl(_plan_pnl(row)):>9}  {row.get('detail', '')}")
        if verbose and row.get("logs"):
            for line in row["logs"].splitlines():
                print(f"{'':<26} │ {line}")


def print_summary(rows: list[dict]) -> None:
    scored = [row for row in rows if row["verdict"] in ("ok", "SKIP")]
    survived = [row for row in scored if row["verdict"] == "ok"]
    skipped = [row for row in scored if row["verdict"] == "SKIP"]
    ignored = [row for row in rows if row["verdict"] not in ("ok", "SKIP")]
    pnl_all = sum(_plan_pnl(row) or 0.0 for row in scored)
    pnl_ok = sum(_plan_pnl(row) or 0.0 for row in survived)
    pnl_skipped = sum(_plan_pnl(row) or 0.0 for row in skipped)
    known = [row for row in scored if _plan_pnl(row) is not None]

    print()
    print("── Tổng kết ─────────────────────────────────────────────────────────────")
    print(f"plans scored            : {len(scored)}"
          + (f"  (+{len(ignored)} không chấm được: spot / thiếu klines / hướng lạ)" if ignored else ""))
    print(f"survived (đặt được)     : {len(survived)}")
    print(f"skipped by the gates    : {len(skipped)}")
    for code, label in (("sl_buffer", "A1 buffer (đã bỏ)"), ("sl_total", "A3 SL_total (đã bỏ)"),
                        ("trend", "C1 (đã bỏ)"), ("entry_chase", "C3 (đã bỏ)")):
        count = sum(1 for row in skipped if row.get("code") == code)
        if count:
            print(f"  · {label:<22}: {count}")
    print(f"expected PnL — ALL      : {pnl_all:+.2f} USDT"
          + ("" if len(known) == len(scored) else f"  ({len(known)}/{len(scored)} có PnL)"))
    print(f"expected PnL — SURVIVING: {pnl_ok:+.2f} USDT")
    print(f"expected PnL — SKIPPED  : {pnl_skipped:+.2f} USDT")
    print(f"gates                   : buffer = clamp(ATR{plan_gates.SL_ATR_PERIOD}(4H)% "
          f"[{plan_gates.SL_BUFFER_FLOOR_PCT * 100:.0f}%, {plan_gates.SL_BUFFER_CAP_PCT * 100:.0f}%], "
          f"ATR unreadable → {plan_gates.SL_BUFFER_ATR_FALLBACK_PCT * 100:.0f}%), "
          f"A1/A3/C3 KHÔNG còn chặn, "
          f"C1 trend")


# ─── CLI ─────────────────────────────────────────────────────────────────────────────────
def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Replay the owner gates (A1–A4, C1, C3) over an export of closed plans. "
                    "Read-only: no DB, no order, only the kline cache file is written.")
    parser.add_argument("--trades", type=Path, default=None,
                        help=f"JSON export of the closed plans (default: {DEFAULT_TRADES} "
                             "when it exists)")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE,
                        help=f"kline cache file, read + written (default: {DEFAULT_CACHE})")
    parser.add_argument("--offline", action="store_true",
                        help="never fetch: use the cache only (a plan without cached klines is "
                             "reported as 'không có klines')")
    parser.add_argument("--limit", type=int, default=0,
                        help="score at most N plans (0 = all)")
    parser.add_argument("--verbose", action="store_true",
                        help="also print the gate log lines ([SL_BUFFER]/[SCAN_SKIP])")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    trades_path = args.trades or DEFAULT_TRADES
    if not trades_path.exists():
        print(f"[replay] không tìm thấy file export closed plans: {trades_path}")
        print("[replay] xuất JSON của các plan đã đóng rồi chạy lại với:")
        print("[replay]   python scripts/replay_gates.py --trades <file.json> [--cache klines.json]")
        print("[replay] (mỗi phần tử: plan_id, exchange_symbol/symbol, direction, entry_price, "
              "sl, tp1, tp2, close_price, closed_at, realized_pnl)")
        return 0

    plans = load_trades(trades_path)
    if args.limit and args.limit > 0:
        plans = plans[: args.limit]
    print(f"[replay] {trades_path} → {len(plans)} plan (futures only chấm gate)")
    if not plans:
        print("[replay] export rỗng — không có gì để chấm")
        return 0

    plan_gates.reset_caches()
    cache = KlineCache(args.cache, offline=args.offline)
    rows = []
    try:
        for plan in plans:
            rows.append(replay_plan(cache, plan))
    finally:
        cache.save()

    print()
    print_table(rows, verbose=args.verbose)
    print_summary(rows)
    print(f"\n[replay] cache: {cache.hits} lần dùng lại, {cache.fetched} lần fetch mới "
          f"→ {args.cache}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
