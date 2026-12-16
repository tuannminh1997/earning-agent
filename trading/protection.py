"""Futures/Spot protection + reconcile helpers extracted from analyze.py.

Pure move: every function body is byte-identical to its previous definition in
analyze.py except for the lazy ``from analyze import ...`` lines that resolve
names which still live in (or are re-exported by) the ``analyze`` module.

Those imports are deliberately INSIDE the function bodies: tests monkeypatch
``analyze.<name>`` (e.g. DB_PATH, init_auto_scan_db, _auto_scan_order_cfg,
_cleanup_futures_plan_algos, sqlite3/time), so every lookup has to go through
analyze's namespace at call time.  Never add a module-level ``import analyze``
here.

Kept in analyze.py on purpose:
- ``_repair_cancelled_futures_leg`` (tests/test_margin_topup_paths.py reads its
  source text out of analyze.py);
- ``_SPOT_SAFETY_LOCK`` / ``_serialized_spot_safety`` / ``ensure_spot_protection``
  (the lock+decorator are still applied to ``ensure_spot_recovery``, which stays).
"""


def _mark_margin_funded(user_id: int, plan_id: str) -> None:
    """Latch the plan as "isolated margin already pumped INTO the position" (``margin_funded=1``).

    This is a ONE-WAY latch for the life of the plan: the pump runs exactly once, up to the
    target frozen at entry (``auto_scan_signals.margin_target``), and the flag says "it already
    ran". Nothing re-pumps because of PnL — only ``reconcile_margin_funded_flags`` may take the
    flag back (position closed / gone), and ``_futures_topup_isolated_margin`` returns
    immediately while it is set.

    ``core/analyze_capital.py`` reads the flag: a plan that is FILLED **and** funded holds its
    whole requirement inside the position, so a capital check must never reserve the
    pending-order ``required / 1.8`` for it. Without the flag the reserved map could only guess
    "no position row yet" and blocked the next agent's save while the money was already inside
    the position (ToTo BTC filled+funded → BoBo rejected). The reserve itself is still the
    CURRENT equity of the position, so a losing position keeps reporting a bigger need.

    Best effort: a DB hiccup must never abort the top-up / recovery flow.
    """
    if not plan_id:
        return
    from core.analyze import DB_PATH, init_auto_scan_db, iso, sqlite3, utc_now

    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET margin_funded=1, updated_at=? "
                "WHERE user_id=? AND mode='futures' AND plan_id=?",
                (iso(utc_now()), user_id, plan_id),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - the marker is never worth a failed top-up
        print(f"[MARGIN_TOPUP] plan={plan_id} không ghi được margin_funded: "
              f"{type(exc).__name__}: {exc}", flush=True)


def _clear_margin_funded(user_id: int, plan_id: str, reason: str = "") -> None:
    """Reverse of ``_mark_margin_funded``: ``margin_funded`` goes back to 0.

    Only two callers exist, and neither is about PnL:
      * ``reconcile_margin_funded_flags`` — the position no longer exists (closed by hand /
        liquidated / isolated margin withdrawn), so the money is not inside it any more and every
        capital layer would reserve 0 for a commitment the exchange no longer holds (HOLE 3);
      * ``_futures_topup_isolated_margin`` — the pump FAILED (no free balance): the reserve is
        still sitting in the wallet, so it must keep being counted.

    Best effort: a DB hiccup must never abort the reconcile loop.
    """
    if not plan_id:
        return
    from core.analyze import DB_PATH, init_auto_scan_db, iso, sqlite3, utc_now

    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET margin_funded=0, updated_at=? "
                "WHERE user_id=? AND mode='futures' AND plan_id=?",
                (iso(utc_now()), user_id, plan_id),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - the marker is never worth a failed reconcile
        print(f"[MARGIN_TOPUP] plan={plan_id} không xoá được margin_funded: "
              f"{type(exc).__name__}: {exc}", flush=True)
        return
    print(f"[MARGIN_TOPUP] plan={plan_id} margin_funded -> 0 ({reason or 'reconcile'})",
          flush=True)


def reconcile_margin_funded_flags(user_id: int | None = None) -> dict:
    """Clear ``margin_funded`` on every plan whose live position no longer EXISTS.

    ``margin_funded=1`` is the "pumped once" latch (the owner's rule: pump exactly once, up to
    the target computed at entry, then never again). It does **not** promise "the position is
    still worth the target": a position going into loss is NORMAL and must never bring the pump
    back. Clearing the flag on ``equity < target`` made every protection tick re-arm the top-up
    and the bot fed the loss (production: ``isolatedWallet`` climbed 140 → 208).

    So this pass only takes the flag back when the commitment itself is over:

      * positionRisk unreadable → keep it (``capital_reserved_fallback``: never free money);
      * a readable payload that lists other coins but not this one, or an explicit row with
        ``has_position = false`` → the position is gone (closed / liquidated / withdrawn);
      * a position that still exists → KEEP the flag at ANY equity, loss included;
      * terminal plans are never scanned: the SQL only selects live ``intent_status`` values,
        so a closed plan is not in the set at all.

    The money side is unaffected: ``core/analyze_capital`` still reserves the CURRENT equity of
    a funded position, so a losing position keeps telling the truth in the capital drawer.

    Returns ``{"plans", "cleared", "kept", "skipped"}``.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, sqlite3
    from core.analyze_capital import (
        _CAPITAL_COMMITTED_INTENT_STATUSES,
        _capital_position_entry,
        capital_position_reserved,
    )
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    result = {"plans": 0, "cleared": 0, "kept": 0, "skipped": 0}
    live = tuple(_CAPITAL_COMMITTED_INTENT_STATUSES)
    sql = ("SELECT user_id, symbol, exchange_symbol, plan_id FROM auto_scan_signals "
           "WHERE mode='futures' AND COALESCE(margin_funded,0)=1 "
           "AND LOWER(COALESCE(intent_status,'')) IN "
           f"({','.join('?' for _ in live)})")
    params: list = list(sorted(live))
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        print(f"[MARGIN_TOPUP] reconcile margin_funded: không đọc được ledger: "
              f"{type(exc).__name__}: {exc}", flush=True)
        return result
    by_user: dict[int, list[tuple]] = {}
    for row in rows:
        by_user.setdefault(int(row[0]), []).append(tuple(row[1:]))

    for uid, plans in by_user.items():
        try:
            keys = get_api_keys(uid)
        except KeyError_:
            keys = None
        if not keys:
            result["skipped"] += len(plans)
            continue
        try:
            wallets = executor.futures_isolated_wallets(keys)
        except Exception as exc:  # noqa: BLE001 - unreadable never clears a flag
            print(f"[MARGIN_TOPUP] reconcile margin_funded user={uid}: không đọc được "
                  f"positionRisk ({type(exc).__name__}) -> giữ nguyên", flush=True)
            result["skipped"] += len(plans)
            continue
        if not isinstance(wallets, dict):
            result["skipped"] += len(plans)
            continue
        payload_readable = bool(wallets)
        for symbol, exchange_symbol, plan_id in plans:
            result["plans"] += 1
            name = str(exchange_symbol or symbol or "")
            entry = _capital_position_entry(wallets, name) or _capital_position_entry(
                wallets, str(symbol or ""))
            equity = 0.0
            has_position = False
            if isinstance(entry, dict):
                equity = capital_position_reserved(entry)
                has_position = bool(entry.get("has_position"))
            elif entry is not None:
                try:
                    equity = max(0.0, float(entry or 0))
                except (TypeError, ValueError):
                    equity = 0.0
            if has_position or equity > 0:
                # The position STILL EXISTS → the latch stays, at ANY equity. A loss is not a
                # reason to pump again (the owner's rule); the capital layer keeps reading the
                # real equity, so the drawer still tells the truth.
                result["kept"] += 1
                continue
            if isinstance(entry, dict) or (payload_readable and entry is None):
                # A READ THAT REALLY WORKED says there is no position for this coin any more
                # (closed by hand / liquidated / isolated margin withdrawn) → the money is no
                # longer inside it, so the flag goes back to 0.
                _clear_margin_funded(uid, plan_id, "vị thế đã đóng")
                result["cleared"] += 1
            else:
                result["kept"] += 1
    return result


def _set_plan_entry_margin(user_id: int, plan_id: str, margin: float) -> None:
    """Persist the REAL initial margin of the entry order on the ledger row.

    ``core/analyze_capital`` reserves this amount for a PENDING / PARTIALLY filled entry
    (it is what the exchange really locks: ``notional / leverage = C``, at every
    leverage), instead of the `required / 1.8` approximation that is only exact at x20.
    Written at placement by ``core/analyze_scan``; refreshed here on FILL from the
    position itself (the ``isolatedWallet`` read before the top-up) and zeroed by the
    cancel / expire / close paths in ``trading/recovery.py`` and
    ``core/analyze_protection.py``.

    Best effort: a DB hiccup must never abort the top-up / recovery flow.
    """
    if not plan_id:
        return
    try:
        value = float(margin or 0.0)
    except (TypeError, ValueError):
        return
    if not value > 0:
        return
    from core.analyze import DB_PATH, init_auto_scan_db, iso, sqlite3, utc_now

    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET entry_margin=?, updated_at=? "
                "WHERE user_id=? AND mode='futures' AND plan_id=?",
                (value, iso(utc_now()), user_id, plan_id),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - the marker is never worth a failed top-up
        print(f"[MARGIN_TOPUP] plan={plan_id} không ghi được entry_margin: "
              f"{type(exc).__name__}: {exc}", flush=True)


def _set_plan_margin_target(user_id: int, plan_id: str, target: float,
                            allow_lower: bool = False) -> None:
    """Persist the capital requirement of the plan AT ENTRY on the ledger row (``margin_target``).

    ``target = required_balance_usdt(C, L, mode) = C × max(1, L × 5 %)`` for futures, computed
    from the qty/leverage the plan was PLACED with — the same number the capital layer checks
    the wallet against (``core/analyze_capital``). It is the amount the isolated-margin top-up
    pumps to, and storing it makes the target immutable: a later config edit (qty 100 → 200) or
    a changed leverage can neither move it nor cause a second pump.

    Written ONCE. The normal writer is ``core/analyze_scan._auto_execute_plan`` at placement
    (``_upsert_intent(margin_target=…)``, write-once SQL); this helper only repairs a row
    written before the column existed (``margin_target = 0``) — hence the
    ``COALESCE(margin_target,0) <= 0`` guard, which can never overwrite a stored target.

    ``allow_lower=True`` is the PARTIAL-FILL repair (F8): a plan whose entry only filled
    ``executed_qty`` of the ordered size gets the requirement of the FILLED size, which is
    SMALLER than the target frozen at placement. The guard then allows the write only when the
    new value is strictly below the stored one, so the target can only ever be corrected
    DOWNWARDS by this path — it can never inflate.

    Best effort: a DB hiccup must never abort the top-up / recovery flow.
    """
    if not plan_id:
        return
    try:
        value = float(target or 0.0)
    except (TypeError, ValueError):
        return
    if not value > 0:
        return
    from core.analyze import DB_PATH, init_auto_scan_db, iso, sqlite3, utc_now

    guard = "COALESCE(margin_target, 0) <= 0"
    params: list = [value, iso(utc_now()), user_id, plan_id]
    if allow_lower:
        guard = "(COALESCE(margin_target, 0) <= 0 OR ? < COALESCE(margin_target, 0))"
        params.append(value)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET margin_target=?, updated_at=? "
                "WHERE user_id=? AND mode='futures' AND plan_id=? "
                f"AND {guard}",
                tuple(params),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - the marker is never worth a failed top-up
        print(f"[MARGIN_TOPUP] plan={plan_id} không ghi được margin_target: "
              f"{type(exc).__name__}: {exc}", flush=True)


# Top-up retry policy (F12). ONE POST per plan per protection tick, then a growing BACKOFF:
# 30 s → 2 min → 10 min (capped). Nothing sleeps inside the tick: the protection loop runs
# every 10 s for EVERY user, so a 5 × ``sleep(2)`` retry storm blocked all of them.
_TOPUP_BACKOFF_SECONDS: tuple[int, ...] = (30, 120, 600)
# A fill may lose up to one stepSize to the exchange's qty floor; anything bigger is a real
# PARTIAL fill (F8). 1 % cannot hide a half-filled entry and cannot mistake rounding for one.
_PARTIAL_FILL_TOLERANCE = 0.01


def _topup_backoff_seconds(attempts: int) -> int:
    """Seconds to wait AFTER the given number of failed POSTs: 30 s → 2 min → 10 min (cap)."""
    try:
        count = max(1, int(attempts))
    except (TypeError, ValueError):
        count = 1
    return _TOPUP_BACKOFF_SECONDS[min(count, len(_TOPUP_BACKOFF_SECONDS)) - 1]


def _topup_backoff_waiting(next_at) -> bool:
    """True while ``topup_next_at`` is still in the FUTURE → measurement only, no POST.

    The gate is applied to the POST, never to the position read: a tick that reads a wallet
    already at/over the target must still LATCH (that is how a lost response heals — F1).
    """
    from datetime import datetime, timezone

    if not next_at:
        return False
    try:
        parsed = datetime.fromisoformat(str(next_at))
    except (TypeError, ValueError):
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    from core.analyze import utc_now

    try:
        return parsed > utc_now()
    except Exception:  # noqa: BLE001 - an unusable clock never blocks a pump decision
        return False


def _set_plan_topup_state(user_id: int, plan_id: str, attempts: int, error: str,
                          next_at: str = "") -> str:
    """Persist the per-plan retry state: ``topup_attempts``/``topup_last_error``/``topup_next_at``.

    Returns the ``next_at`` value that was written (``""`` = no backoff: the plan may POST again
    on the next tick). Backoff is derived from ``attempts`` by ``_topup_backoff_seconds``.

    Best effort: a DB hiccup must never abort the top-up / recovery flow.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, iso, sqlite3, utc_now

    try:
        count = max(0, int(attempts))
    except (TypeError, ValueError):
        count = 0
    stamp = ""
    if count > 0:
        from datetime import timedelta

        stamp = str(next_at or iso(utc_now() + timedelta(seconds=_topup_backoff_seconds(count))))
    if not plan_id:
        return stamp
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE auto_scan_signals SET topup_attempts=?, topup_last_error=?, "
                "topup_next_at=?, updated_at=? "
                "WHERE user_id=? AND mode='futures' AND plan_id=?",
                (count, str(error or "")[:400], stamp, iso(utc_now()), user_id, plan_id),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - the marker is never worth a failed top-up
        print(f"[MARGIN_TOPUP] plan={plan_id} không ghi được topup state: "
              f"{type(exc).__name__}: {exc}", flush=True)
    return stamp


def _topup_outcome_ambiguous(exc) -> bool:
    """True when a failed POST may still have been APPLIED by Binance (F1).

    ``signed_request`` wraps every ``requests.RequestException`` as ``ExecutorError(-1000)``
    *after* the request left the process (``execution/market.py:69-73``); the margin POST of
    ``add_isolated_position_margin`` (``execution/orders.py:48-50``) can therefore have moved
    the money while we never saw the answer. Such an outcome is AMBIGUOUS: the next POST must
    wait for a FRESH measurement instead of re-sending the same ``need``.
    """
    from execution.executor import ExecutorError

    if isinstance(exc, ExecutorError):
        return int(getattr(exc, "code", 0) or 0) == -1000
    try:
        import requests

        if isinstance(exc, requests.RequestException):
            return True
    except Exception:  # noqa: BLE001 - requests is a hard dependency, but never fail the pump on it
        pass
    return type(exc).__name__ in {"Timeout", "ConnectionError", "ReadTimeout"}


def _futures_topup_isolated_margin(user_id: int, keys: tuple[str, str],
                                   plan_id: str) -> dict:
    """After the entry fills: pump isolated margin EXACTLY ONCE, up to the target frozen at entry.

    The owner's intent, verbatim: the entry fills with ``C`` (e.g. 100), the bot adds the
    reserve ``required − C`` (e.g. 40) so the position holds ``required`` (140) — and that is
    the WHOLE job: pump once, then never again, however deep the position later goes into
    loss. The old code sized the shortfall by EQUITY (``isolatedWallet + unRealizedProfit``),
    so every protection tick re-derived a bigger ``need`` and re-armed the pump; together with
    ``reconcile_margin_funded_flags`` clearing the flag on ``equity < target`` the bot "fed the
    loss" (production: ``isolatedWallet`` climbed 140 → 208).

    The pump amount is measured on the FIRST successful positionRisk read after the fill:
    ``need = max(0, target − isolatedWallet)`` — for the common case ``isolatedWallet == C``
    this is ``target − C`` (140 − 100 = 40), and a position already in loss still asks for the
    same 40 instead of its ever-growing unrealised loss.

    * target — ``auto_scan_signals.margin_target`` (persisted at placement, immutable), or, for
      rows written before that column existed, ``required_balance_usdt(C, L, "futures") =
      C × max(1, L × 5 %)`` computed from the **ENTRY** leverage stored on the ledger row. The
      CURRENT agent config is never consulted: with a legacy row (stored qty = notional 2000,
      ``leverage = 0``) a config that now says x5 derived ``2000/5 × 1.35`` and pumped 300.
      When neither the stored target NOR the entry leverage is known the pump REFUSES to invent
      one: ``[TOPUP_NO_TARGET] plan=…`` is logged and ``margin_funded`` stays 0 (F2);
    * a PARTIAL entry (``executed_qty < ordered``) targets the requirement of the FILLED size
      only — ``required_balance_usdt(executed × price / L, L)`` — and freezes THAT as
      ``margin_target``, so the pump never pushes the full reserve into a half position (F8);
    * MEASURED transfer (F1): every tick re-reads ``isolatedWallet`` and recomputes
      ``target − held`` BEFORE any POST. A network error (``ExecutorError(-1000)``, raised by
      ``signed_request`` after the request left the process) is an AMBIGUOUS outcome — Binance
      may already have applied the POST — so it is logged as ``[TOPUP_AMBIGUOUS]``, nothing is
      re-posted in that tick and the next tick's measurement decides;
    * at most ONE POST per plan per tick (F12) with a persisted backoff
      (``topup_attempts``/``topup_last_error``/``topup_next_at``: 30 s → 2 min → 10 min cap).
      Nothing sleeps inside the protection tick: 5 × ``sleep(2)`` blocked every user's loop;
    * ONE successful POST per PLAN, ever — the row is flagged ``margin_funded=1`` immediately
      after it and every later call returns at once (``reconcile_margin_funded_flags`` only
      clears that flag when the position is gone, never because of PnL);
    * a POST that is definitively REJECTED (typically -4050 insufficient free balance) logs
      ``[TOPUP_FAILED] plan=… target=… held=…`` and leaves ``margin_funded`` at 0 so the capital
      layer keeps counting the reserve. The position and its TP/SL are NEVER removed and never
      market-closed here;
    * not isolated → skip (log).

    The flag keeps the money answer honest in both directions: ``margin_funded=1`` means "the
    pump already ran" (capital reserves the CURRENT equity, so a loss still shows up as a
    bigger need in the drawer), ``0`` means "the reserve still sits in the wallet".
    GATE BEFORE THE MONEY: if the FIRST read already shows ``held ≥ target`` the plan latches
    ``margin_funded=1`` WITHOUT a POST (F3) — a row that was funded before the columns existed,
    or by hand, must never be pumped again.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, sqlite3
    from execution import executor

    result = {"plan": plan_id, "topped": 0.0, "reason": "", "closed": False,
              "target": 0.0, "held": 0.0, "ambiguous": False}
    if not plan_id:
        return result
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT symbol, exchange_symbol, direction, qty, leverage, entry_price, "
            "COALESCE(intent_status, '') AS intent_status, "
            "COALESCE(order_status, '') AS order_status, "
            "COALESCE(executed_qty, 0) AS executed_qty, "
            "COALESCE(margin_target, 0) AS margin_target, "
            "COALESCE(margin_funded, 0) AS margin_funded, "
            "COALESCE(topup_attempts, 0) AS topup_attempts, "
            "COALESCE(topup_next_at, '') AS topup_next_at "
            "FROM auto_scan_signals WHERE user_id=? AND mode='futures' AND plan_id=? "
            "ORDER BY id DESC LIMIT 1",
            (user_id, plan_id)).fetchone()
    if row is None:
        result["reason"] = "không thấy plan"
        return result

    def _field(name, default=0):
        """Read a column defensively (legacy rows / test doubles may lack it)."""
        try:
            value = row[name]
        except (IndexError, KeyError, TypeError):
            return default
        return default if value is None else value

    if (
        str(_field("intent_status", "") or "").strip().lower() == "user_controlled"
        or str(_field("order_status", "") or "").strip().lower() == "user_controlled"
    ):
        result["reason"] = "plan do user tự quản lý (user_controlled) → không bơm margin"
        return result

    symbol = str(_field("exchange_symbol", "") or _field("symbol", "") or "")
    direction = str(_field("direction", "") or "").upper()
    if int(_field("margin_funded", 0) or 0) == 1:
        # HARD RULE (owner): the pump already ran for this plan → NEVER pump again. No exchange
        # read either: a position in loss must not even re-derive a shortfall.
        result["reason"] = "đã bơm đủ trước đó (margin_funded=1) → không bơm lại"
        return result
    # ── the ENTRY leverage of the LEDGER ROW — never the current agent config (F2) ──────────
    try:
        leverage = int(_field("leverage", 0) or 0)
    except (TypeError, ValueError):
        leverage = 0
    # `auto_scan_signals.qty` is NOTIONAL (capital × leverage) — e.g. 100 USDT x30
    # = 3000. The "Total required capital" formula works on the REAL capital (C), so it must
    # divide the ENTRY leverage out first: 100 × max(1, 30 × FUTURES_BALANCE_RISK_PCT) = 150
    # → pump 50 (150 − 100 there).
    try:
        notional = float(_field("qty", 0) or 0)
    except (TypeError, ValueError):
        notional = 0.0
    try:
        entry_price = float(_field("entry_price", 0) or 0)
    except (TypeError, ValueError):
        entry_price = 0.0
    try:
        executed_coins = float(_field("executed_qty", 0) or 0)
    except (TypeError, ValueError):
        executed_coins = 0.0
    capital = notional / leverage if leverage >= 1 else 0.0
    try:
        stored_target = float(_field("margin_target", 0) or 0)
    except (TypeError, ValueError):
        stored_target = 0.0
    # ── PARTIAL fill (F8): the target is the requirement of the FILLED size only ────────────
    partial_capital = 0.0
    if leverage >= 1 and entry_price > 0 and notional > 0 and executed_coins > 0:
        ordered_coins = notional / entry_price
        if ordered_coins > 0 and executed_coins < ordered_coins * (1.0 - _PARTIAL_FILL_TOLERANCE):
            partial_capital = executed_coins * entry_price / leverage
    target = 0.0
    if partial_capital > 0:
        target = executor.required_balance_usdt(partial_capital, leverage, "futures")
    elif stored_target > 0:
        target = stored_target
    elif leverage >= 1 and capital > 0:
        target = executor.required_balance_usdt(capital, leverage, "futures")
    if not symbol or target <= 0:
        # NO target → NO pump. Inventing one from the CURRENT config leverage is exactly the
        # 2000-notional × x5 bug (target 400 for a 140 plan) — refuse instead (F2).
        print(f"[TOPUP_NO_TARGET] plan={plan_id} {symbol or '-'} margin_target={stored_target:g} "
              f"leverage={leverage} qty={notional:g} → không bơm "
              f"(không suy ra mục tiêu từ config hiện tại)", flush=True)
        result["reason"] = ("không có mục tiêu vốn (margin_target=0 và đòn bẩy vào lệnh "
                            "không rõ) → không bơm")
        return result
    result["target"] = target
    if stored_target <= 0 or (partial_capital > 0 and target < stored_target - 1e-9):
        # Row written before `margin_target` existed — or a PARTIAL fill whose frozen target was
        # the requirement of the FULL order: freeze the measured target NOW (write-once; the
        # partial repair may only LOWER it), so the next attempt and any config edit can no
        # longer move it.
        _set_plan_margin_target(user_id, plan_id, target,
                                allow_lower=partial_capital > 0)
    if executor.get_futures_margin_type(keys, symbol) != "isolated":
        result["reason"] = "không phải ISOLATED → bỏ qua bơm vốn"
        return result
    last_err = ""

    def _read_position() -> tuple[float, float, float] | None:
        """(equity, isolatedWallet, |positionAmt|) of the position; None = read error.

        ``equity = isolatedWallet + unRealizedProfit`` is still returned because the capital
        layer answers with it, but the PUMP is sized on ``isolatedWallet`` only: equity moves
        with the PnL, and a target measured on it would grow every time the position loses.
        """
        try:
            data = executor.signed_request(
                executor.FUTURES_API_BASE, keys[0], keys[1], "GET",
                "/fapi/v2/positionRisk", {"symbol": symbol.upper()})
        except Exception as exc:
            nonlocal last_err
            last_err = f"đọc positionRisk lỗi: {exc}"
            return None
        rows_loc = []
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            rows_loc = data["data"]
        elif isinstance(data, list):
            rows_loc = data
        for pos in rows_loc:
            if str(pos.get("symbol") or "").upper() != symbol.upper():
                continue
            if str(pos.get("positionSide") or "BOTH").upper() not in (direction, "BOTH"):
                continue
            try:
                wallet_value = float(pos.get("isolatedWallet") or 0)
                unrealized = float(pos.get("unRealizedProfit") or 0)
                return (max(0.0, wallet_value + unrealized), wallet_value,
                        abs(float(pos.get("positionAmt") or 0)))
            except (TypeError, ValueError):
                continue
        return None

    initial = _read_position()
    if initial is None:
        result["reason"] = last_err or "không thấy vị thế"
        print(f"[MARGIN_TOPUP] plan={plan_id} {result['reason']}", flush=True)
        return result
    equity, wallet, position_amt = initial
    held = max(0.0, wallet)
    result["held"] = held
    # The entry has FILLED: refresh the persisted entry margin with the margin the
    # position really holds (what the exchange locked for this commitment), so the
    # capital layer keeps answering "how much is already held" from real money.
    _set_plan_entry_margin(user_id, plan_id, wallet)
    # THE pump amount, measured ONCE on the first successful read after the fill:
    #     need = max(0, target − isolatedWallet_at_first_fill)
    # (isolatedWallet == C in the normal case → need = target − C = 40 at 100 @ x20).
    need = round(max(0.0, target - held), 8)
    if need <= 0:
        # The position already holds the target — nothing to pump, but the plan IS funded, so
        # record it WITHOUT a POST (F3): a row funded before the columns existed, or funded by
        # hand, must never be pumped again. The target above was frozen before this return.
        _mark_margin_funded(user_id, plan_id)
        _set_plan_topup_state(user_id, plan_id, 0, "")
        result["reason"] = f"đủ vốn (giữ {held:.2f} ≥ mục tiêu {target:.2f})"
        print(f"[MARGIN_TOPUP] plan={plan_id} {symbol} đủ vốn "
              f"(giữ {held:.2f} / mục tiêu {target:.2f}, x{leverage}) — latch, không POST",
              flush=True)
        return result

    # ── backoff gate (F12): the POST — never the measurement — waits for `topup_next_at` ────
    try:
        attempts = int(_field("topup_attempts", 0) or 0)
    except (TypeError, ValueError):
        attempts = 0
    next_at = str(_field("topup_next_at", "") or "")
    if _topup_backoff_waiting(next_at):
        result["reason"] = f"chờ backoff (lần {attempts}, tới {next_at})"
        print(f"[MARGIN_TOPUP] plan={plan_id} đo được thiếu {need:.2f} nhưng còn backoff "
              f"(lần {attempts}, tới {next_at}) → chưa POST", flush=True)
        return result

    hedge = executor._detect_hedge(executor.FUTURES_API_BASE, keys[0], keys[1])
    pos_side = direction if hedge else "BOTH"

    # ── ONE POST per plan per tick (F12) — no retry loop, no sleep inside the protection tick ─
    ok = False
    ambiguous = False
    try:
        add = executor.add_isolated_position_margin(keys, symbol, pos_side, need)
        ok = bool(add.get("ok"))
        if not ok:
            last_err = str(add.get("reason") or "bơm vốn thất bại")
            # A wrapped network error carried through as a reason string is still ambiguous.
            ambiguous = "-1000" in last_err
    except Exception as exc:  # noqa: BLE001 - every failure is handled: never raise out of here
        ok = False
        last_err = str(exc)
        ambiguous = _topup_outcome_ambiguous(exc)

    if ok:
        # ONE successful POST for the life of this plan. The latch is written BEFORE the
        # confirmation read: the wallet number may lag, and a lag must never turn into a
        # second POST (that is exactly the 140 → 208 re-pump).
        _mark_margin_funded(user_id, plan_id)
        _set_plan_topup_state(user_id, plan_id, 0, "")
        result["topped"] = need
        result["reason"] = (f"bơm đủ {need:.2f} (giữ {held:.2f} → mục tiêu "
                            f"{target:.2f}, x{leverage})")
        print(f"[MARGIN_TOPUP] plan={plan_id} {symbol} bơm +{need:.2f} USDT "
              f"(giữ {held:.2f} → mục tiêu {target:.2f}, x{leverage}) — "
              "1 lần duy nhất, margin_funded=1", flush=True)
        # Re-read only to LOG the landed number — never to decide about another POST, and
        # never with a sleep (the protection tick runs for every user).
        chk = _read_position()
        if chk is not None:
            equity, wallet, position_amt = chk
        return result

    failures = attempts + 1
    stamp = _set_plan_topup_state(user_id, plan_id, failures, last_err)
    if ambiguous:
        # F1: `signed_request` raised AFTER the POST left the process (ExecutorError(-1000)) —
        # Binance may have APPLIED it. Re-posting the same `need` would double the pump
        # (40 + 40 = 300 on a 140 target). The outcome is AMBIGUOUS: no second POST in this
        # tick, `margin_funded` stays 0 (the reserve is still counted) and the NEXT tick's
        # fresh `isolatedWallet` read decides.
        print(f"[TOPUP_AMBIGUOUS] plan={plan_id} target={target:.2f} held={held:.2f} "
              f"need={need:.2f} lần {failures} ({last_err}) → KHÔNG gửi lại trong tick này; "
              f"tick sau ĐO LẠI (backoff tới {stamp or '-'})", flush=True)
        result["ambiguous"] = True
        result["reason"] = ("kết quả bơm KHÔNG XÁC ĐỊNH (lỗi mạng) → không gửi lại, "
                            "tick sau đo lại")
        return result

    # Definitive rejection (usually -4050: no free balance in the Futures wallet). Keep the
    # position AND its protection — the older "remove TP/SL + market close" behaviour killed
    # healthy orders over a budget shortfall — and keep `margin_funded=0` so the capital layer
    # goes on counting the reserve that is still sitting in the wallet.
    print(f"[TOPUP_FAILED] plan={plan_id} target={target:.2f} held={held:.2f} "
          f"(thiếu {need:.2f}, lần {failures}, backoff tới {stamp or '-'}: {last_err})",
          flush=True)
    _clear_margin_funded(user_id, plan_id, "topup failed")
    print(f"[MARGIN_TOPUP] plan={plan_id} THẤT BẠI (ví thiếu {need:.2f} USDT, "
          f"thử lại sau backoff) → GIỮ VỊ THẾ {symbol} {direction} "
          f"qty={position_amt}, không gỡ protection, không đóng", flush=True)
    result["reason"] = f"thiếu tiền bơm {need:.2f} USDT → giữ nguyên vị thế"
    return result


def _can_release_futures_protection(keys, symbol: str, entry_order_id) -> tuple[bool, str]:
    """True if the futures trade is already over → the still-resting SL/TP are orphan orders and must be cancelled.

    2 conditions must hold AT THE SAME TIME (no guessing with missing data):
    - the entry is NOT open anymore (if it is still NEW/PARTIALLY_FILLED the TP/SL are waiting to protect the new position);
    - the symbol has NO position left (if it does, the SL is protecting it and cancelling would remove the hedge).
    """
    from execution import executor

    base = executor.FUTURES_API_BASE
    try:
        state = executor.futures_entry_state(base, keys, symbol, entry_order_id)
    except executor.ExecutorError as exc:
        if exc.code != -2011:  # -2011 = entry khong con → tinh tiep duoc
            return False, f"khong doc duoc entry ({exc.code})"
    except Exception as exc:
        return False, f"khong doc duoc entry ({exc})"
    else:
        if state.get("status") in ("NEW", "PARTIALLY_FILLED"):
            return False, "entry dang cho khop"

    open_pos = executor.has_open_futures_position(keys, symbol)
    if open_pos is None:
        return False, "khong doc duoc vi the"
    if open_pos:
        return False, "van con vi the"
    return True, "giao dich da xong"


def reconcile_futures_plan_protection(user_id: int | None = None) -> dict:
    """Reconcile and repair TP/SL per plan, not by aggregate symbol position.

    Binance algo history distinguishes filled legs from user cancellations. Filled
    legs and their paired tranche stay terminal; confirmed cancellations are
    restored one leg at a time. Unknown state never cancels open siblings or closes
    a plan based only on aggregate symbol position.
    """
    from core.analyze import DB_PATH, _cleanup_futures_plan_algos, _mark_futures_plan_closing, _mark_signal_closed, _record_futures_funding_for_session, _record_futures_realized_pnl, _repair_cancelled_futures_leg, _update_signal_fields, init_auto_scan_db, sqlite3
    from execution import executor
    from credentials.key_store import KeyError_, get_api_keys

    init_auto_scan_db()
    sql = ("SELECT id, user_id, symbol, exchange_symbol, plan_id, entry_order_id, "
           "direction, tp1, tp2, sl, tp1_share, tp1_qty, tp2_qty, "
           "tp1_filled, tp2_filled, sl1_filled, sl2_filled, sl_after_tp1, "
           "tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id, "
           "tp_client_algo_id, tp2_client_algo_id, sl_client_algo_id, sl2_client_algo_id "
           "FROM auto_scan_signals "
           "WHERE mode='futures' AND COALESCE(order_status,'') IN ('placed','send_failed') "
           "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' "
           "AND LOWER(COALESCE(intent_status,'')) NOT IN ('manual_canceled','user_controlled') "
           "AND (COALESCE(tp_algo_id,'')<>'' OR COALESCE(tp2_algo_id,'')<>'' "
           "OR COALESCE(sl_algo_id,'')<>'' OR COALESCE(sl2_algo_id,'')<>'')")
    params: list = []
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    released = waiting = failed = triggered = 0
    key_cache: dict[int, tuple[str, str] | None] = {}
    for row in rows:
        uid = int(row["user_id"])
        if uid not in key_cache:
            try:
                key_cache[uid] = get_api_keys(uid)
            except KeyError_:
                key_cache[uid] = None
        keys = key_cache[uid]
        if keys is None:
            failed += 1
            continue
        try:
            from streams.futures_user_stream import ensure_futures_user_stream
            ensure_futures_user_stream(uid, keys)
        except Exception as exc:
            print(f"[FUTURES_STREAM] khong khoi dong duoc user={uid}: {exc}", flush=True)

        futu_symbol = row.get("exchange_symbol") or row["symbol"]
        try:
            entry = executor.futures_entry_state(executor.FUTURES_API_BASE, keys,
                                                 futu_symbol, row["entry_order_id"])
            if entry.get("status") in ("NEW", "PARTIALLY_FILLED"):
                waiting += 1
                continue
        except executor.ExecutorError as exc:
            if exc.code != -2011:
                failed += 1
                continue
        except Exception:
            failed += 1
            continue

        algo_ids = [row.get("tp_algo_id"), row.get("tp2_algo_id"),
                    row.get("sl_algo_id"), row.get("sl2_algo_id")]
        algo_ids = [str(x) for x in algo_ids if x not in (None, "")]
        missing = []
        triggered_ids: set[str] = set()
        actual_order_ids: dict[str, str] = {}
        history_by_id: dict[str, dict] = {}
        plan_flat = False
        open_orders = executor.open_futures_algo_orders(keys, futu_symbol)
        if open_orders is not None and executor.has_open_futures_position(keys, futu_symbol) is False:
            # A flat symbol is terminal for every plan on it. Do this before
            # interpreting missing legs as user cancellations; otherwise a
            # canceled TP/SL can be recreated for a position that has ended.
            cleanup = _cleanup_futures_plan_algos(keys, futu_symbol, row["plan_id"], algo_ids)
            if cleanup.get("confirmed"):
                from trading.pnl import resolve_futures_flat_close
                resolved = resolve_futures_flat_close(
                    uid, row["id"], futu_symbol, row.get("direction"), keys,
                    entry_order_id=row.get("entry_order_id"),
                    plan_id=row.get("plan_id"), algo_ids=algo_ids)
                _mark_signal_closed(
                    row["id"],
                    resolved.get("reason") or "RECOVERY_POSITION_FLAT",
                    resolved.get("close_price"))
                released += 1
            else:
                _mark_futures_plan_closing(uid, row["plan_id"], "PROTECTION_CLEANUP")
                failed += 1
            continue
        if open_orders is None:
            # A read error must not be treated as empty; the fallback only cleans up when the symbol really
            # has no position left, keeping the old safety behaviour.
            ok, reason = _can_release_futures_protection(keys, futu_symbol, row["entry_order_id"])
            if not ok:
                waiting += 1 if reason in ("entry dang cho khop", "van con vi the") else 0
                failed += 0 if reason in ("entry dang cho khop", "van con vi the") else 1
                continue
            cleanup = _cleanup_futures_plan_algos(keys, futu_symbol, row["plan_id"], algo_ids)
            if cleanup.get("confirmed"):
                from trading.pnl import resolve_futures_flat_close
                resolved = resolve_futures_flat_close(
                    uid, row["id"], futu_symbol, row.get("direction"), keys,
                    entry_order_id=row.get("entry_order_id"),
                    plan_id=row.get("plan_id"), algo_ids=algo_ids)
                _mark_signal_closed(
                    row["id"],
                    resolved.get("reason") or "RECOVERY_POSITION_FLAT",
                    resolved.get("close_price"))
                released += 1
            else:
                _mark_futures_plan_closing(uid, row["plan_id"], "PROTECTION_CLEANUP")
                failed += 1
            continue
        else:
            active_ids = {str(x.get("algoId")) for x in open_orders
                          if isinstance(x, dict) and x.get("algoId") is not None}
            missing = [x for x in algo_ids if x not in active_ids]
            if not missing:
                # No terminal event; only clean up when the symbol is really flat.
                if executor.has_open_futures_position(keys, futu_symbol) is not False:
                    waiting += 1
                    continue
                # DELETE all IDs that have disappeared too: Binance returns -2011 if already
                # triggered/cancelled, and the executor helper treats that as idempotent. This way
                # it still cleans up an old ledger without openAlgoOrders history.
                active_to_cancel = algo_ids
            else:
                # openAlgoOrders only shows what is still NEW. Once an algo has
                # triggered it disappears from this endpoint, but if the websocket
                # dropped we still have to tell FINISHED apart from a manual CANCELLED.
                # Binance keeps history through allAlgoOrders; only FINISHED/FILLED
                # with an actualOrderId counts as evidence of a fill.
                history = executor.futures_algo_order_history(keys, futu_symbol)
                if history is not None:
                    for item in history:
                        if not isinstance(item, dict):
                            continue
                        item_id = str(item.get("algoId") or "")
                        item_status = str(item.get("algoStatus") or item.get("status") or "").upper()
                        if item_id:
                            history_by_id[item_id] = item
                        if (item_id in missing and item_status in {"FINISHED", "FILLED"}
                                and (item.get("actualOrderId") or float(item.get("actualQty") or 0) > 0)):
                            triggered_ids.add(item_id)
                            if item.get("actualOrderId") not in (None, ""):
                                actual_order_ids[item_id] = str(item.get("actualOrderId"))

                # Persist exchange-confirmed fills before considering any
                # canceled sibling for repair. This is the key guard against
                # recreating TP1 after it already executed.
                tp1_id = str(row.get("tp_algo_id") or "")
                tp2_id = str(row.get("tp2_algo_id") or "")
                sl1_id = str(row.get("sl_algo_id") or "")
                sl2_id = str(row.get("sl2_algo_id") or "")
                fill_updates = {}
                if tp1_id in triggered_ids:
                    fill_updates["tp1_filled"] = 1
                if tp2_id in triggered_ids:
                    fill_updates["tp2_filled"] = 1
                if sl1_id in triggered_ids:
                    fill_updates.update(sl1_filled=1, sl_filled=1)
                if sl2_id in triggered_ids:
                    fill_updates.update(sl2_filled=1, sl_filled=1)
                if fill_updates:
                    _update_signal_fields(uid, "futures", row["plan_id"], **fill_updates)
                    row.update(fill_updates)

                # A CANCELED algo is restored only while this plan is bot-managed
                # and Binance history confirms cancellation (never on a read
                # failure). Filled legs and their paired orders remain terminal.
                repaired = []
                roles_by_id = {
                    str(row.get("tp_algo_id") or ""): "tp1",
                    str(row.get("tp2_algo_id") or ""): "tp2",
                    str(row.get("sl_algo_id") or ""): "sl1",
                    str(row.get("sl2_algo_id") or ""): "sl2",
                }
                for missing_id in missing:
                    item = history_by_id.get(missing_id) or {}
                    item_status = str(item.get("algoStatus") or item.get("status") or "").upper()
                    role = roles_by_id.get(missing_id)
                    if role and item_status == "CANCELED":
                        try:
                            new_id = _repair_cancelled_futures_leg(row, keys, role, missing_id)
                        except Exception as exc:
                            print(f"[FUTURES_LEG_REPAIR] plan={row['plan_id']} "
                                  f"leg={role} failed: {exc}", flush=True)
                            new_id = None
                        if new_id:
                            repaired.append({"leg": role, "old_algo_id": missing_id,
                                             "new_algo_id": new_id})
                if repaired:
                    print(f"[FUTURES_LEG_REPAIR] plan={row['plan_id']} restored={repaired}",
                          flush=True)
                    waiting += 1
                    continue

                # One leg of the plan is terminal/cancelled; cancel the remaining legs of
                # this exact plan. Do not touch the algo IDs of another plan on the same symbol.
                # TP1 is only part of the quantity when the plan has TP2. For newer plans,
                # sl_algo_id protects the TP1 part and sl2_algo_id protects the TP2 part.
                # If TP1 disappears only SL1 may disappear; TP2 + SL2 must stay.
                tp1_id = str(row.get("tp_algo_id") or "")
                tp2_id = str(row.get("tp2_algo_id") or "")
                sl_id = str(row.get("sl_algo_id") or "")
                sl2_id = str(row.get("sl2_algo_id") or "")
                if triggered_ids and (tp2_id in triggered_ids or sl2_id in triggered_ids):
                    # TP2/SL2 is the last leg of the plan: clean up every protection still
                    # open for THIS plan, regardless of whether the symbol's total position remains
                    # because of another plan or a position the user opened manually.
                    active_to_cancel = [x for x in algo_ids if x in active_ids]
                    triggered += 1
                elif triggered_ids and (tp1_id in triggered_ids or sl_id in triggered_ids):
                    # TP1/SL1 is only a partial exit: clean up the pair for that part, keep TP2/SL2.
                    active_to_cancel = [x for x in (tp1_id, sl_id) if x in active_ids]
                    triggered += 1
                elif (not sl2_id and sl_id in missing
                      and executor.has_open_futures_position(keys, futu_symbol) is False):
                    # Old plan with a single SL: the SL disappeared and the symbol is already flat, so
                    # this is orphan cleanup, not a manually opened position still live.
                    active_to_cancel = [x for x in algo_ids if x in active_ids] or algo_ids
                    plan_flat = True
                elif (tp1_id in missing and tp2_id in active_ids and
                        ((sl2_id and sl2_id in active_ids) or
                         (not sl2_id and sl_id in active_ids))):
                    waiting += 1
                    continue
                # If SL1 is gone but TP1 is still there, TP2/SL2 of the plan must not be removed.
                # Leave it as is so the stream/recovery reprocesses the protection.
                elif (sl_id and sl_id in missing and tp1_id in active_ids and
                        tp2_id in active_ids and sl2_id in active_ids):
                    waiting += 1
                    continue
                # If SL2 is gone but TP2 is still alive, never cancel TP2.
                # This is a state that needs recovery, not a finished trade.
                elif sl2_id and sl2_id in missing and tp2_id in active_ids:
                    waiting += 1
                    continue
                elif not active_ids:
                    # No algo left to tell which leg triggered. Only close the ledger
                    # when the symbol is already flat; if a position remains leave it as is, because
                    # the whole protection may have been cancelled manually.
                    if executor.has_open_futures_position(keys, futu_symbol) is not False:
                        waiting += 1
                        continue
                    active_to_cancel = algo_ids
                    plan_flat = True
                else:
                    # Unknown/missing is not proof of a fill. Preserve all still
                    # open sibling legs and retry reconciliation on the next tick.
                    waiting += 1
                    continue

        for algo_id, actual_order_id in actual_order_ids.items():
            _record_futures_realized_pnl(uid, row["id"], futu_symbol, actual_order_id, keys)
        # Funding is account income, not part of the closing order. Reconcile it
        # once into the owning session; the income table makes this idempotent.
        _record_futures_funding_for_session(uid, row["id"], futu_symbol, keys)

        terminal_plan = bool(
            plan_flat
            or (triggered_ids and (
                not row.get("tp2_algo_id")
                or str(row.get("tp2_algo_id") or "") in triggered_ids
                or str(row.get("sl2_algo_id") or "") in triggered_ids
            ))
        )
        if terminal_plan:
            cleanup = _cleanup_futures_plan_algos(
                keys, futu_symbol, row["plan_id"], algo_ids)
            cancelled = cleanup.get("canceled", [])
            cleanup_confirmed = bool(cleanup.get("confirmed"))
        else:
            cancelled = (executor.cancel_futures_algo_orders(keys, futu_symbol, active_to_cancel)
                         if active_to_cancel else [])
            cleanup_confirmed = False
        if (tp1_id in triggered_ids or sl_id in triggered_ids) and not (
                tp2_id in triggered_ids or sl2_id in triggered_ids):
            confirmed_cancel_ids = {
                str(item.get("algo_id")) for item in cancelled
                if isinstance(item, dict) and item.get("algo_id") is not None
            }
            confirmed_cancel_ids.update(
                missing_id for missing_id, item in history_by_id.items()
                if str(item.get("algoStatus") or item.get("status") or "").upper() == "CANCELED"
            )
            fields = {}
            if tp1_id in triggered_ids or tp1_id in confirmed_cancel_ids:
                fields.update(tp_algo_id="", tp_client_algo_id="")
            if sl_id in triggered_ids or sl_id in confirmed_cancel_ids:
                fields.update(sl_algo_id="", sl_client_algo_id="")
            if fields:
                _update_signal_fields(uid, "futures", row["plan_id"], **fields)
        if active_to_cancel and not cancelled and not terminal_plan:
            failed += 1
            continue
        if not active_to_cancel and not terminal_plan:
            failed += 1
            continue
        close_reason = "UNKNOWN"
        close_price = None
        closing_algo_id = None
        if sl2_id and sl2_id in triggered_ids:
            close_reason = "SL"
            closing_algo_id = sl2_id
        elif sl_id and sl_id in triggered_ids:
            close_reason = "SL"
            closing_algo_id = sl_id
        elif tp2_id and tp2_id in triggered_ids:
            close_reason = "TP2"
            closing_algo_id = tp2_id
        elif tp1_id and tp1_id in triggered_ids:
            close_reason = "TP1"
            closing_algo_id = tp1_id

        if closing_algo_id:
            actual_oid = actual_order_ids.get(closing_algo_id)
            if actual_oid not in (None, ""):
                try:
                    fills = executor.futures_user_trades(keys, futu_symbol, actual_oid) or []
                except Exception:
                    fills = []
                qty_sum = notional_sum = 0.0
                for fill in fills:
                    try:
                        q_val = float(fill.get("qty") or 0)
                        p_val = float(fill.get("price") or 0)
                    except (TypeError, ValueError):
                        continue
                    if q_val > 0 and p_val > 0:
                        qty_sum += q_val
                        notional_sum += q_val * p_val
                if qty_sum > 0:
                    close_price = notional_sum / qty_sum
            if close_price is None:
                hist_item = history_by_id.get(closing_algo_id) or {}
                for price_key in ("actualPrice", "avgPrice", "triggerPrice"):
                    try:
                        candidate = float(hist_item.get(price_key) or 0)
                    except (TypeError, ValueError):
                        candidate = 0.0
                    if candidate > 0:
                        close_price = candidate
                        break
        elif plan_flat:
            try:
                from trading.pnl import resolve_futures_flat_close
                resolved = resolve_futures_flat_close(
                    uid, row["id"], futu_symbol, row.get("direction"), keys,
                    entry_order_id=row.get("entry_order_id"),
                    plan_id=row.get("plan_id"), algo_ids=algo_ids)
                if resolved.get("reason"):
                    close_reason = str(resolved["reason"])
                if resolved.get("close_price") is not None:
                    close_price = resolved["close_price"]
            except Exception:
                pass

        if terminal_plan:
            if cleanup_confirmed:
                _mark_signal_closed(row["id"], close_reason, close_price)
                released += 1
            else:
                _mark_futures_plan_closing(uid, row["plan_id"], close_reason)
                failed += 1

    return {"candidates": len(rows), "released": released, "triggered": triggered,
            "waiting": waiting, "failed": failed}


def handle_futures_algo_update(user_id: int, keys: tuple[str, str], event: dict) -> dict:
    """Handle one Binance futures user-stream terminal event.

    Two event types have DIFFERENT FIELD SETS (checked against the derivatives user-data-stream docs):

    - `ORDER_TRADE_UPDATE`: the payload is in `o`, using `i` (orderId), `c` (clientOrderId),
      `X` is the order status (NEW/PARTIALLY_FILLED/FILLED/CANCELED/EXPIRED).
    - `ALGO_UPDATE`: the payload is also in `o`, but uses `aid` (algoId), `caid`
      (clientAlgoId), `X` is the algo status (NEW/TRIGGERING/TRIGGERED/FINISHED/CANCELED/
      EXPIRED/REJECTED). These are the STOP_MARKET / TAKE_PROFIT_MARKET events.

    Events are mapped to a plan by BOTH the numeric id and the stored client id. When a leg ends,
    only the legs OF THE SAME PLAN are cancelled — another plan on the same symbol is not touched.
    """
    from core.analyze import DB_PATH, _cleanup_futures_plan_algos, _mark_futures_plan_closing, _mark_signal_closed, _record_futures_funding_for_session, _record_futures_realized_pnl, _update_signal_fields, init_auto_scan_db, sqlite3
    from execution import executor

    if not isinstance(event, dict):
        return {"handled": False, "reason": "invalid event"}
    e_type = str(event.get("e") or "")
    payload = event.get("o") if isinstance(event.get("o"), dict) else None
    if payload is None:
        payload = event.get("a") if isinstance(event.get("a"), dict) else event
    if not isinstance(payload, dict):
        return {"handled": False, "reason": "invalid payload"}

    status = str(payload.get("X") or payload.get("algoStatus")
                 or payload.get("status") or "").upper()
    # ALGO_UPDATE and CONDITIONAL_ORDER_TRADE_UPDATE may both use aid/caid;
    # keep the i/c fallback because demo/live may emit different event shapes.
    if e_type in {"ALGO_UPDATE", "CONDITIONAL_ORDER_TRADE_UPDATE"}:
        terminal = {"FINISHED", "FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}
        algo_id = str(payload.get("aid") or payload.get("i") or "")
        client_id = str(payload.get("caid") or payload.get("c") or "")
    else:
        terminal = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH"}
        algo_id = str(payload.get("i") or "")
        client_id = str(payload.get("c") or "")
    if status not in terminal:
        if status == "TRIGGERED":
            # Binance may emit ALGO_UPDATE=TRIGGERED before the FILLED event of the
            # actual MARKET order. Do not cancel the sibling at this step: the position
            # may only be partially filled; the REST reconcile will confirm FINISHED.
            return {"handled": True, "reason": "algo_triggered_waiting_fill",
                    "event": algo_id or client_id, "status": status}
        return {"handled": False, "reason": f"non-terminal status {status}"}
    symbol = str(payload.get("s") or payload.get("symbol") or "")
    if not symbol or (not algo_id and not client_id):
        return {"handled": False, "reason": "missing symbol/algo identity"}

    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT id, symbol, plan_id, entry_order_id, tp_algo_id, tp2_algo_id, "
            "sl_algo_id, sl2_algo_id, tp_client_algo_id, tp2_client_algo_id, "
            "sl_client_algo_id, sl2_client_algo_id, sl, sl_original, qty, tp1_share, direction, "
             "entry_price, entry_filled, tp1_filled, tp2_filled, sl_filled, "
             "sl1_filled, sl2_filled, sl_after_tp1 "
            "FROM auto_scan_signals WHERE user_id=? AND mode='futures' "
            "AND COALESCE(order_status,'') IN ('placed','send_failed') "
            "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' "
            "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
            "AND (symbol=? OR exchange_symbol=?)",
            (user_id, symbol, symbol),
        ).fetchall()]

    matched = None
    for row in rows:
        ids = {str(row.get(k) or "") for k in
               ("tp_algo_id", "tp2_algo_id", "sl_algo_id", "sl2_algo_id",
                "tp_client_algo_id", "tp2_client_algo_id", "sl_client_algo_id",
                "sl2_client_algo_id")}
        if (algo_id and algo_id in ids) or (client_id and client_id in ids):
            matched = row
            break
    if matched is None:
        return {"handled": False, "reason": "event not mapped to a plan"}

    if status in {"CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"}:
        # A terminal cancellation is not evidence that the position exited.
        # REST reconciliation checks Binance history and repairs just this leg
        # if the agent still owns the plan.
        reconcile = reconcile_futures_plan_protection(user_id)
        return {"handled": True, "plan_id": matched["plan_id"],
                "event": algo_id or client_id, "status": status,
                "reason": "protection_leg_terminal_reconciled",
                "reconcile": reconcile}

    actual_order_id = (payload.get("actualOrderId") or payload.get("orderId")
                       if e_type in {"ALGO_UPDATE", "CONDITIONAL_ORDER_TRADE_UPDATE"}
                       else payload.get("i"))
    pnl_result = _record_futures_realized_pnl(
        user_id, matched["id"], symbol, actual_order_id, keys
    ) if status in {"FINISHED", "FILLED"} else {"recorded": False, "reason": "not_filled"}
    if status in {"FINISHED", "FILLED"}:
        _record_futures_funding_for_session(user_id, matched["id"], symbol, keys)

    def _payload_price():
        raw = payload.get("ap") or payload.get("L") or payload.get("p")
        try:
            return float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None

    event_price = _payload_price()

    # Each TP tranche has a matching SL tranche. Once one leg fills, its paired
    # order is obsolete; the other tranche remains protected at the buffered SL.
    tp1_ids = {str(matched.get("tp_algo_id") or ""),
               str(matched.get("tp_client_algo_id") or "")}
    # Empty fallback identities must never match the empty placeholder in the
    # set after TP1/SL1 were cleared by the first partial-exit event.
    if (((algo_id and algo_id in tp1_ids) or (client_id and client_id in tp1_ids))
            and status in {"FINISHED", "FILLED"}):
        _update_signal_fields(user_id, "futures", matched["plan_id"], tp1_filled=1)
        if not matched.get("tp2_algo_id"):
            cleanup_ids = tuple(
                value for value in (
                    matched.get("tp_algo_id"), matched.get("tp2_algo_id"),
                    matched.get("sl_algo_id"), matched.get("sl2_algo_id"),
                )
                if value not in (None, "") and str(value) not in {algo_id, client_id}
            )
            cleanup = _cleanup_futures_plan_algos(
                keys, symbol, matched["plan_id"], cleanup_ids)
            if cleanup.get("confirmed"):
                _mark_signal_closed(matched["id"], "TP1", event_price)
            else:
                _mark_futures_plan_closing(user_id, matched["plan_id"], "TP1")
            return {"handled": True, "plan_id": matched["plan_id"],
                    "event": algo_id or client_id, "status": status,
                    "canceled": cleanup.get("canceled", []),
                    "cleanup_confirmed": cleanup.get("confirmed"),
                    "reason": "tp1_full_exit", "pnl": pnl_result}
        if matched.get("sl2_algo_id"):
            # New plans already have SL2 covering the remaining tranche.
            canceled = executor.cancel_futures_algo_orders(
                keys, symbol, [matched.get("sl_algo_id")])
            if not matched.get("sl_algo_id") or canceled:
                _update_signal_fields(
                    user_id, "futures", matched["plan_id"],
                    tp_algo_id="", tp_client_algo_id="",
                    sl_algo_id="", sl_client_algo_id="",
                )
            return {"handled": True, "plan_id": matched["plan_id"],
                    "event": algo_id or client_id, "status": status,
                    "canceled": canceled, "deferred": "tp1_partial_exit",
                    "pnl": pnl_result}
        else:
            # Legacy plans had one SL covering the full entry size. Replace it
            # with a remaining-size SL at the stored (already buffered) price.
            direction = str(matched.get("direction") or "LONG")
            try:
                remaining = executor.futures_position_qty(keys, symbol, direction)
            except Exception:
                remaining = 0.0
            new_sl = None
            buffered_sl = matched.get("sl")
            if remaining > 0 and buffered_sl is not None:
                import hashlib
                revision = hashlib.sha1(
                    f"{matched['plan_id']}:legacy-sl:{matched.get('sl_algo_id')}".encode()
                ).hexdigest()[:8]
                client_id = f"{str(matched['plan_id'])[:14]}-sl-r{revision}"[:36]
                try:
                    new_sl = executor.place_futures_single_sl(
                        symbol, direction, float(buffered_sl), remaining, keys, client_id)
                except Exception as exc:
                    print(f"[TP1_RESL] user={user_id} plan={matched['plan_id']} "
                          f"place buffered SL failed: {exc}", flush=True)
            if new_sl:
                old_sl_id = matched.get("sl_algo_id")
                canceled = executor.cancel_futures_algo_orders(keys, symbol, [old_sl_id])
                if not old_sl_id or canceled:
                    _update_signal_fields(
                        user_id, "futures", matched["plan_id"],
                        sl_algo_id=new_sl, sl_client_algo_id=client_id,
                        sl_after_tp1=1, tp1_qty=remaining,
                        tp_algo_id="", tp_client_algo_id="",
                    )
                else:
                    # Keep the known-live old SL and roll back the replacement;
                    # never lose track of either protection during a failed swap.
                    executor.cancel_futures_algo_orders(keys, symbol, [new_sl])
                    _update_signal_fields(
                        user_id, "futures", matched["plan_id"],
                        sl_after_tp1=1, tp1_qty=remaining,
                        tp_algo_id="", tp_client_algo_id="",
                    )
            else:
                # Keep the original live SL if replacement could not be confirmed.
                canceled = []
                _update_signal_fields(
                    user_id, "futures", matched["plan_id"],
                    sl_after_tp1=1, tp1_qty=remaining,
                    tp_algo_id="", tp_client_algo_id="",
                )
            return {"handled": True, "plan_id": matched["plan_id"],
                    "event": algo_id or client_id, "status": status,
                "canceled": canceled, "deferred": "tp1_partial_exit",
                "pnl": pnl_result}

    event_id = algo_id or client_id
    tp2_ids = {str(matched.get("tp2_algo_id") or ""),
               str(matched.get("tp2_client_algo_id") or "")}
    sl1_ids = {str(matched.get("sl_algo_id") or ""),
               str(matched.get("sl_client_algo_id") or "")}
    sl2_ids = {str(matched.get("sl2_algo_id") or ""),
               str(matched.get("sl2_client_algo_id") or "")}
    if event_id in sl1_ids and matched.get("sl2_algo_id") and matched.get("tp2_algo_id"):
        # The SL of the TP1 part filled before TP1: the TP2 part is still there and still protected.
        _update_signal_fields(user_id, "futures", matched["plan_id"],
                              sl1_filled=1, sl_filled=1)
        sibling_ids = [matched.get("tp_algo_id")]
        canceled = executor.cancel_futures_algo_orders(keys, symbol, sibling_ids)
        if not matched.get("tp_algo_id") or canceled:
            _update_signal_fields(
                user_id, "futures", matched["plan_id"],
                sl_algo_id="", sl_client_algo_id="",
                tp_algo_id="", tp_client_algo_id="",
            )
        return {"handled": True, "plan_id": matched["plan_id"],
                "event": event_id, "status": status,
                "canceled": canceled, "deferred": "sl1_partial_exit", "pnl": pnl_result}
    terminal_plan_event = event_id in tp2_ids or event_id in sl2_ids
    if terminal_plan_event:
        # TP2 or SL2 is the last leg of the plan. Clean up the remaining TP1/TP2/SL1/SL2
        # of this exact plan; the SL2 branch used to miss TP2.
        sibling_ids = [matched.get("tp_algo_id"), matched.get("tp2_algo_id"),
                       matched.get("sl_algo_id"), matched.get("sl2_algo_id")]
        sibling_ids = [x for x in sibling_ids
                       if x not in (None, "") and str(x) not in {algo_id, client_id}]
    else:
        sibling_ids = [matched.get("tp_algo_id"), matched.get("tp2_algo_id"),
                       matched.get("sl_algo_id")]
        sibling_ids = [x for x in sibling_ids if str(x or "") and str(x) != event_id]
    if terminal_plan_event and status in {"FINISHED", "FILLED"}:
        cleanup = _cleanup_futures_plan_algos(
            keys, symbol, matched["plan_id"], tuple(sibling_ids))
        canceled = cleanup.get("canceled", [])
        cleanup_confirmed = bool(cleanup.get("confirmed"))
    else:
        canceled = executor.cancel_futures_algo_orders(keys, symbol, sibling_ids)
        cleanup_confirmed = False
    if canceled or (terminal_plan_event and status in {"FINISHED", "FILLED"}):
        event_price = payload.get("ap") or payload.get("L") or payload.get("p")
        try:
            event_price = float(event_price) if event_price not in (None, "") else None
        except (TypeError, ValueError):
            event_price = None
        tp2_ids = {str(matched.get("tp2_algo_id") or ""),
                   str(matched.get("tp2_client_algo_id") or "")}
        sl_ids = {str(matched.get("sl_algo_id") or ""),
                  str(matched.get("sl_client_algo_id") or ""),
                  str(matched.get("sl2_algo_id") or ""),
                  str(matched.get("sl2_client_algo_id") or "")}
        reason = ("TP2" if event_id in tp2_ids else
                  "SL" if event_id in sl_ids else
                  "TP1" if status in {"FINISHED", "FILLED"} else "UNKNOWN")
        if status in {"FINISHED", "FILLED"}:
            if reason == "TP2":
                _update_signal_fields(user_id, "futures", matched["plan_id"], tp2_filled=1)
            elif reason == "SL":
                _update_signal_fields(
                    user_id, "futures", matched["plan_id"],
                    sl_filled=1,
                    sl2_filled=(1 if event_id in sl2_ids else matched.get("sl2_filled", 0)),
                )
            if cleanup_confirmed:
                _mark_signal_closed(matched["id"], reason, event_price)
            else:
                _mark_futures_plan_closing(user_id, matched["plan_id"], reason)
    return {"handled": True, "plan_id": matched["plan_id"], "event": event_id,
            "status": status, "canceled": canceled,
            "cleanup_confirmed": cleanup_confirmed, "pnl": pnl_result}


def handle_spot_user_event(user_id: int, keys: tuple[str, str], event: dict) -> dict:
    """Handle one Binance Spot user-stream event (executionReport / listStatus).

    Spot specifics:
    - The OCO uses orderListId / listClientOrderId, not algoId/clientAlgoId.
    - One symbol may have several plans alive at once (Plan A, Plan B on the same BTCUSDT), so
      events MUST be mapped to a plan by clientOrderId/listClientOrderId. When one OCO fills,
      only the OCO OF THE SAME PLAN is cancelled — never another plan's OCO, and never the shared balance.
    """
    from core.analyze import DB_PATH, _mark_signal_closed, _record_spot_realized_pnl, init_auto_scan_db, sqlite3
    from execution import executor

    e_type = str(event.get("e") or "")
    # orderListId lives in field `g` for BOTH executionReport and listStatus
    # (Spot user-data-stream docs: `g` = OrderListId, -1 if not part of an OCO).
    list_id = event.get("g")
    if list_id in (-1, "-1", None, ""):
        list_id = None
    if e_type == "executionReport":
        status = str(event.get("X") or "").upper()  # NEW/PARTIALLY_FILLED/FILLED/CANCELED/...
        symbol = str(event.get("s") or "")
        client_id = str(event.get("c") or "")  # clientOrderId of the leg
        if not symbol or (not client_id and not list_id):
            return {"handled": False, "reason": "missing symbol/order identity"}
        terminal = status in {"FILLED", "CANCELED", "EXPIRED", "REJECTED"}
        if not terminal:
            return {"handled": False, "reason": f"non-terminal status {status}"}
    elif e_type == "listStatus":
        status = str(event.get("L") or "").upper()  # EXECUTING/ALL_DONE/REJECT
        symbol = str(event.get("s") or "")
        client_id = str(event.get("C") or "")  # listClientOrderId
        if not symbol or (not client_id and not list_id):
            return {"handled": False, "reason": "missing symbol/list identity"}
        terminal = status in {"ALL_DONE", "REJECT"}
        if not terminal:
            return {"handled": False, "reason": f"non-terminal list status {status}"}
    else:
        # outboundAccountPosition: only reconciliation needs the balance, no plan mapping.
        return {"handled": False, "reason": f"ignored event type {e_type}"}

    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute(
            "SELECT id, symbol, exchange_symbol, plan_id, entry_order_id, tp_algo_id, "
            "tp2_algo_id, tp_client_algo_id, tp2_client_algo_id, sl_client_algo_id, "
            "list_client_order_id, tp2_list_client_order_id, "
            "above_client_order_id, below_client_order_id, "
            "tp2_above_client_order_id, tp2_below_client_order_id, "
            "entry_new_client_order_id, tp2, tp1_share "
            "FROM auto_scan_signals WHERE user_id=? AND mode='spot' "
            "AND COALESCE(order_status,'') IN ('placed','send_failed') "
            "AND LOWER(COALESCE(order_status,'')) <> 'user_controlled' "
            "AND LOWER(COALESCE(intent_status,'')) <> 'user_controlled' "
            "AND (symbol=? OR exchange_symbol=?)",
            (user_id, symbol, symbol),
        ).fetchall()]

    # Map the event → the right plan. Only map when the event belongs to a TP/SL LEG or to the ORDER LIST;
    # the ENTRY clientOrderId (`{plan}-e`) is NOT part of the cancellation trigger set, because an entry
    # just filling is a NORMAL state (it must fill before the OCO is effective). Cancelling
    # the OCO at that moment would leave the position with no TP/SL — exactly the bug that happened before.
    matched = None
    for row in rows:
        ids = {str(row.get(k) or "") for k in
               ("tp_client_algo_id", "tp2_client_algo_id", "sl_client_algo_id",
                "list_client_order_id", "tp2_list_client_order_id",
                "above_client_order_id", "below_client_order_id",
                "tp2_above_client_order_id", "tp2_below_client_order_id")}
        if client_id and client_id in ids:
            matched = row
            break
    if matched is None and client_id and client_id.endswith("-e"):
        # The entry just filled → right plan, but protection must NOT be cancelled. Only record it.
        return {"handled": True, "reason": "entry_filled_protection_stays_armed",
                "event": client_id, "status": status, "canceled": []}
    # If the event cannot be mapped by clientOrderId, try orderListId (list number).
    if matched is None:
        event_list = str(list_id or "")
        if event_list:
            for row in rows:
                db_lists = {str(row.get(k) or "") for k in ("tp_algo_id", "tp2_algo_id")}
                if event_list and event_list in db_lists:
                    matched = row
                    break
    if matched is None:
        return {"handled": False, "reason": "event not mapped to a plan"}

    plan_id = matched.get("plan_id")
    base, (api_key, secret) = executor.SPOT_API_BASE, keys
    spot_pnl = {"recorded": False, "reason": "not_filled"}
    close_price = None
    resolved_leg = None
    if e_type == "executionReport" and status == "FILLED":
        spot_pnl = _record_spot_realized_pnl(
            user_id, matched["id"], symbol, matched.get("entry_order_id"),
            event.get("i"), keys)
        try:
            cum_qty = float(event.get("z") or 0)
            cum_quote = float(event.get("Z") or 0)
        except (TypeError, ValueError):
            cum_qty = cum_quote = 0.0
        if cum_qty > 0 and cum_quote > 0:
            close_price = cum_quote / cum_qty
        else:
            for price_key in ("L", "p"):
                try:
                    p_val = float(event.get(price_key) or 0)
                except (TypeError, ValueError):
                    p_val = 0.0
                if p_val > 0:
                    close_price = p_val
                    break
    elif e_type == "listStatus" and status == "ALL_DONE" and plan_id:
        try:
            raw_share = matched.get("tp1_share")
            share_val = float(raw_share) if raw_share is not None else 1.0
            has_tp2_val = matched.get("tp2") is not None and float(matched.get("tp2") or 0) > 0
            prot = executor.spot_protection_state(
                base, keys, symbol, str(plan_id),
                expect_tp1=(not has_tp2_val or share_val > 0),
                expect_tp2=(has_tp2_val and share_val < 1.0),
            )
            if isinstance(prot, dict) and not prot.get("unknown") and prot.get("filled_leg"):
                resolved_leg = str(prot["filled_leg"])
                close_price = prot.get("filled_price")
                filled_oid = prot.get("filled_order_id")
                if filled_oid not in (None, ""):
                    spot_pnl = _record_spot_realized_pnl(
                        user_id, matched["id"], symbol, matched.get("entry_order_id"),
                        filled_oid, keys)
        except Exception:
            pass

    # The plan has 2 OCOs: TP1 (OCO-A) takes profit per the session ratio; OCO-B keeps the rest with its own SL.
    # Cancelling OCO-B when OCO-A fills would leave the rest naked → leave it alone, do not touch.
    is_oco_a = (str(list_id or "") == str(matched.get("tp_algo_id") or "")
                or client_id in {str(matched.get(k) or "") for k in
                                 ("list_client_order_id", "above_client_order_id",
                                  "below_client_order_id", "tp_client_algo_id")})
    if is_oco_a and matched.get("tp2_algo_id"):
        return {"handled": True, "plan_id": plan_id,
                "event": client_id or list_id, "status": status,
                "canceled": [], "deferred": "tp1_partial_exit", "pnl": spot_pnl}

    # Work out which OCO has ended (list A or the TP2 list) and cancel only the list OF THE SAME PLAN.
    siblings: list[tuple] = []
    if matched.get("tp2_algo_id"):
        # 2 OCOs: in the end both lists of this plan must still be cleaned up.
        siblings = [(matched.get("tp_algo_id"), matched.get("list_client_order_id")),
                    (matched.get("tp2_algo_id"), matched.get("tp2_list_client_order_id"))]
    else:
        siblings = [(matched.get("tp_algo_id"), matched.get("list_client_order_id"))]

    canceled: list[dict] = []
    for list_id_val, list_coid in siblings:
        try:
            if list_id_val:
                executor.spot_cancel_oco(base, api_key, secret, symbol, order_list_id=list_id_val)
                canceled.append({"kind": "oco", "symbol": symbol, "list_id": list_id_val})
            elif list_coid:
                founder = executor.spot_find_oco(base, api_key, secret, symbol, list_coid)
                if founder:
                    executor.spot_cancel_oco(base, api_key, secret, symbol,
                                             order_list_id=founder.get("orderListId"))
                    canceled.append({"kind": "oco", "symbol": symbol,
                                     "list_id": founder.get("orderListId")})
        except Exception as exc:
            print(f"[SPOT_STREAM] khong huy duoc OCO cua plan {plan_id}: {exc}", flush=True)

    if status in {"FILLED", "ALL_DONE"}:
        if resolved_leg in {"sl", "sl1", "sl2"}:
            reason = "SL"
        elif resolved_leg == "tp2":
            reason = "TP2"
        elif resolved_leg in {"tp", "tp1"}:
            reason = "TP1"
        else:
            tp2_ids = {str(matched.get("tp2_algo_id") or ""),
                       str(matched.get("tp2_list_client_order_id") or ""),
                       str(matched.get("tp2_client_algo_id") or ""),
                       str(matched.get("tp2_above_client_order_id") or "")}
            sl_ids = {str(matched.get("below_client_order_id") or ""),
                      str(matched.get("tp2_below_client_order_id") or ""),
                      str(matched.get("sl_client_algo_id") or "")}
            event_id = str(client_id or list_id or "")
            reason = ("TP2" if event_id in tp2_ids else
                      "SL" if event_id in sl_ids else "TP1")
        _mark_signal_closed(matched["id"], reason, close_price)
    return {"handled": True, "plan_id": plan_id, "event": client_id or list_id,
            "status": status, "canceled": canceled, "pnl": spot_pnl}


def cancel_stale_futures_algos(user_id: int, symbol: str, keys: tuple[str, str],
                               keep_plan_ids=None) -> list[str]:
    """Cancel conditional TP/SL algos on ``symbol`` that belong to NO live plan.

    Binance keeps conditional orders armed after a plan ends (or after the ledger row is
    removed). A leftover ``...-tp2`` from an OLD plan then triggers against the NEXT position
    opened on the same symbol (``reduceOnly``) and closes it out of nowhere — this is what
    happened when plan #2 was killed by ``futu-btc-...-49-tp2``.

    Only bot-shaped ids (``futu-<plan>-tp|-tp2|-sl|-sl2``) are considered, and every algo of a
    live ledger plan (plus ``keep_plan_ids``) is preserved. ``openAlgoOrders`` unreadable → no-op.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, sqlite3
    from execution import executor

    keep_ids = {str(p) for p in (keep_plan_ids or ()) if p}
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT plan_id, tp_algo_id, tp2_algo_id, sl_algo_id, sl2_algo_id "
            "FROM auto_scan_signals WHERE user_id=? AND mode='futures' "
            "AND UPPER(COALESCE(exchange_symbol, symbol))=UPPER(?) "
            "AND COALESCE(intent_status,'') NOT IN ('closed','canceled','expired','failed','manual_canceled') "
            "AND COALESCE(order_status,'') NOT IN ('closed','canceled','expired','failed')",
            (user_id, symbol),
        ).fetchall()
    keep_algo_ids: set[str] = set()
    for plan_id, tp, tp2, sl, sl2 in rows:
        if plan_id:
            keep_ids.add(str(plan_id))
        for value in (tp, tp2, sl, sl2):
            if value not in (None, ""):
                keep_algo_ids.add(str(value))

    open_algos = executor.open_futures_algo_orders(keys, symbol)
    if open_algos is None:
        return []
    stale_ids: list[str] = []
    for item in open_algos:
        if not isinstance(item, dict):
            continue
        algo_id = str(item.get("algoId") or "")
        client_id = str(item.get("clientAlgoId") or "")
        if not algo_id or not client_id or algo_id in keep_algo_ids:
            continue
        suffix = None
        for candidate in ("-tp2", "-sl2", "-tp", "-sl"):
            if client_id.endswith(candidate):
                suffix = candidate
                break
        if suffix is None:
            continue
        owner_plan = client_id[: -len(suffix)]
        if not owner_plan.startswith("futu-"):
            continue  # not a bot-generated algo
        if owner_plan in keep_ids:
            continue
        stale_ids.append(algo_id)
    if not stale_ids:
        return []
    try:
        executor.cancel_futures_algo_orders(keys, symbol, stale_ids)
    except Exception:
        return []
    return stale_ids


def cancel_stale_spot_ocos(user_id: int, symbol: str, keys: tuple[str, str],
                           keep_plan_ids=None) -> list[str]:
    """Cancel bot Spot OCO lists on ``symbol`` whose plan is no longer live.

    A leftover OCO from an old/deleted plan still owns a sell order on the symbol
    (and one of the exchange's OCO slots). Live ledger plans (plus ``keep_plan_ids``)
    keep both their plan id and list ids; non-bot OCOs are never touched.
    """
    from core.analyze import DB_PATH, init_auto_scan_db, sqlite3
    from execution import executor

    keep_ids = {str(p) for p in (keep_plan_ids or ()) if p}
    init_auto_scan_db()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT plan_id, list_client_order_id, tp2_list_client_order_id "
            "FROM auto_scan_signals WHERE user_id=? AND mode='spot' "
            "AND UPPER(COALESCE(exchange_symbol, symbol))=UPPER(?) "
            "AND COALESCE(intent_status,'') NOT IN ('closed','canceled','expired','failed','manual_canceled') "
            "AND COALESCE(order_status,'') NOT IN ('closed','canceled','expired','failed')",
            (user_id, symbol),
        ).fetchall()
    keep_lists: set[str] = set()
    for plan_id, list_id, list2_id in rows:
        if plan_id:
            keep_ids.add(str(plan_id))
        for value in (list_id, list2_id):
            if value not in (None, ""):
                keep_lists.add(str(value))

    open_lists = executor.open_spot_oco_lists(keys, symbol)
    if open_lists is None:
        return []
    stale: list[tuple[dict, str]] = []
    for item in open_lists:
        coid = str(item.get("listClientOrderId") or "")
        suffix = None
        for candidate in ("-list2", "-list"):
            if coid.endswith(candidate):
                suffix = candidate
                break
        if suffix is None:
            continue
        owner_plan = coid[: -len(suffix)]
        if not owner_plan.startswith("spot-"):
            continue  # not a bot-generated OCO
        if coid in keep_lists or owner_plan in keep_ids:
            continue
        stale.append((item, coid))
    if not stale:
        return []
    canceled: list[str] = []
    for item, coid in stale:
        try:
            executor.spot_cancel_oco(
                executor.SPOT_API_BASE, keys[0], keys[1], symbol,
                order_list_id=item.get("orderListId"),
                list_client_order_id=coid,
            )
            canceled.append(coid)
        except Exception:
            continue
    return canceled


def ensure_no_futures_orphan_protection(user_id: int | None = None) -> dict:
    """Huy TP/SL futures con treo khi giao dich da xong.

    Binance KHONG tu huy TP/SL khi position dong (han che noi bo san). De lai thi SL cu se
    dong luon vi the MOI user mo sau do tren cung symbol. Chay cung job auto-check 30 phut
    (song sot qua restart); task nen `_watch_futures_close_and_cleanup` xu ly kip hon.

    Reconcile theo PLAN (khong theo symbol) — huy TP/SL cua plan nay khong duoc cham plan
    khac dang bao ve position that tren cung symbol.
    """
    result = reconcile_futures_plan_protection(user_id)
    # Exchange-side sweep for algos whose ledger row no longer exists (deleted/reset DB):
    # the per-plan pass above cannot see them, but they stay armed and can close the next
    # position on the same symbol. Scoped per (user, symbol) — never touches another coin.
    try:
        from core.analyze import DB_PATH, init_auto_scan_db, sqlite3
        from credentials.key_store import get_api_keys

        init_auto_scan_db()
        params: list = []
        sql = (
            "SELECT user_id, UPPER(COALESCE(exchange_symbol, symbol)) FROM auto_scan_signals "
            "WHERE mode='futures'"
            + (" AND user_id=?" if user_id is not None else "")
            + " UNION SELECT user_id, UPPER(symbol) FROM miniapp_agent_settings WHERE market='futures'"
            + (" AND user_id=?" if user_id is not None else "")
        )
        if user_id is not None:
            params = [int(user_id), int(user_id)]
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        key_cache: dict[int, tuple[str, str] | None] = {}
        canceled_all: list[str] = []
        for uid, symbol in {(int(u), str(s or "").upper()) for u, s in rows if s}:
            if uid not in key_cache:
                try:
                    key_cache[uid] = get_api_keys(uid)
                except Exception:
                    key_cache[uid] = None
            keys = key_cache[uid]
            if not keys:
                continue
            stale = cancel_stale_futures_algos(uid, symbol, keys)
            if stale:
                canceled_all.extend(f"{symbol}:{algo}" for algo in stale)
        if canceled_all:
            print(f"[FUTURES_STALE_ALGO] periodic sweep canceled: {canceled_all}", flush=True)
    except Exception as exc:
        print(f"[FUTURES_STALE_ALGO] periodic sweep failed: {exc}", flush=True)
    return result
