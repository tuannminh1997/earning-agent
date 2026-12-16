"""Property-test matrix for the capital INVARIANT — `specifications/UD/capital_invariant.md`.

The owner's definition, for ONE commitment = one ``(user, market, symbol)``:

    required = required_balance_usdt(capital, leverage, market)   # what the commit must be worth
    held     = the amount the EXCHANGE really holds for that commit (mocked in every cell)
    reserved = min(held, required)                                # the part already funded
    need     = demand(max(0, required - held))                     # what the WALLET must still hold
    demand(x) = ceil(x × (1 + fee_rate) / step) × step             # R3: fee buffer + round UP

    INVARIANT (a):  reserved + need >= required                   (the demand covers the fee too)
    INVARIANT (b):  the code's implied reserve == held (capped at required)
    INVARIANT (c):  need >= 0, the gate blocks a wallet of `need - 1` and allows `need`

The cells that still violate it carry ``pytest.mark.xfail(strict=True)`` with the HOLE
name from the audit. A strict xfail turns into a failure the moment the hole is closed
— the marker then has to be removed, which is the signal the fix landed. HOLE 1 (the
`required / 1.4` divisor, wrong for every leverage but x20) and HOLE 2 (a funded
position at a loss clamped up to `required`) are closed: their 16 markers are gone and
those cells now assert the invariant. The six hole tests of the second pass
(HOLE 3, 4, 5, 9, 10, 11) are closed too — their markers are gone. HOLE 6
(`spot-partial`) is closed in the third pass. The fourth pass closed the last two,
R3: HOLE 7 (fee buffer) and HOLE 8 (stepSize round-up) — every layer now asks the
wallet for `demand(required − reserved)`, so the matrix has NO xfail cell left and the
two R3 pins assert the contract like every other test in this file.

Fixtures are the minimal copy of ``tests/test_capital_reserved.py`` (that file owns the
reserved-map contract; this one owns the invariant).
"""

import math
import sqlite3

import pytest

from core import analyze
from execution import executor as binance_executor

USER = 9
AGENT = "ToTo"          # first agent of api.server.AGENT_DEFAULTS["futures"]
SPOT_AGENT = "MiMi"     # first agent of api.server.AGENT_DEFAULTS["spot"]
SYMBOL = "BTCUSDT"
OTHER = "ETHUSDT"

CAPITAL = 100.0        # configured order size = the CAPITAL (margin) of the commit, in USDT
ENTRY = 100.0          # entry price of every seeded ledger row (`_plan`)
PROFIT = 20.0          # unrealised profit of a funded position
LOSS = 30.0            # unrealised loss of a funded position
FILL = 0.5             # fraction of the entry executed in the ``partial`` state
FEE_RATE = 0.001       # Binance taker fee (0.1%) the wallet must still be able to pay (R3)
STEP = 0.01            # quote quantum of the symbols used here (executor.demand_quantum): the
                       # demand is a USDT figure rounded UP to the symbol step (R3)

LEVERAGES = (1, 5, 10, 20, 50, 125)

FUTURES_STATES = (
    "none",
    "pending",
    "partial",
    "filled_not_topped",
    "filled_topped",
    "filled_topped_loss",
    "filled_topped_profit",
)
# Spot has no leverage and no isolated margin → only the three quote states exist.
SPOT_STATES = ("none", "pending", "partial")


# ─── fixtures (minimal copy of tests/test_capital_reserved.py) ─────────────────────────────


@pytest.fixture
def db(monkeypatch, tmp_path):
    """Clean DB for each test (auto_scan_signals + miniapp_agent_settings)."""
    path = str(tmp_path / "capital_invariant.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    return path


def _cfg(user_id, market, agent, symbol, qty, leverage, tp1=0.8):
    analyze.set_miniapp_agent_settings(user_id, market, agent, symbol, qty, leverage, tp1)


def _session(user_id, market, symbols, *, user_enabled=1):
    """``auto_scan_market_settings`` = tab intent + the coins of the TICKED agents."""
    text = ",".join(symbols) if not isinstance(symbols, str) else symbols
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO auto_scan_market_settings"
            "(user_id,market,chat_id,enabled,symbol,night_resume,qty,leverage,tp1_share,"
            " user_enabled,selection_epoch,updated_at) "
            "VALUES (?,?,?,?,?,0,'',0,0.8,?,1,'2026-11-01T00:00:00+00:00')",
            (user_id, market, user_id, 1 if user_enabled else 0, text, user_enabled),
        )
        conn.commit()


def _plan(user_id, symbol, market, plan_id, *, intent, qty, leverage, agent=AGENT,
          entry_filled=0, executed_qty=None, margin_funded=0, order_status="NEW",
          entry_margin=0.0):
    """One live ledger row (the plan the capital layer has to fund).

    ``entry_margin`` is the REAL initial margin of the entry order the production code
    persists at placement (``notional / max(1, leverage)``). It stays ``0`` in the matrix
    cells on purpose: that is the "row written before the column existed" case, where the
    reserve falls back to the configured capital — the same ``C`` by definition — so the
    matrix pins the leverage-independent amount through both sources.
    """
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_price,agent,tp1_share,qty,leverage,entry_filled,"
            "executed_qty,margin_funded,entry_margin) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, symbol, None, market, "LONG", "2026-11-01T00:00:00+00:00",
             plan_id, intent, order_status, ENTRY, agent, 0.8, qty, leverage,
             entry_filled, executed_qty, margin_funded, entry_margin),
        )
        conn.commit()


def _futures_keys(monkeypatch):
    from credentials import key_store

    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))


def _holdings(monkeypatch, rows):
    """positionRisk payload: ``{SYMBOL: {isolated_wallet, unrealized, has_position}}``."""
    monkeypatch.setattr(binance_executor, "futures_isolated_wallets",
                        lambda keys: {sym: dict(row) for sym, row in rows.items()})


def _wallet(monkeypatch, available):
    """Fake verify_order_balance: -2019 above ``available``; record what was asked for."""
    seen = {"total": None, "calls": 0}

    def check(base, keys, symbol, market, total, leverage=1, **kwargs):
        seen["calls"] += 1
        seen["total"] = total
        if total > available + 1e-9:
            raise binance_executor.ExecutorError(
                -2019, f"cần {total:.2f}, ví có {available:.2f}")
        return {"available": available}

    monkeypatch.setattr(binance_executor, "verify_order_balance", check)
    return seen


# ─── the model: what the exchange holds for each state ────────────────────────────────────


def _required(capital, leverage, market):
    """The app's own requirement formula, unchanged (executor.required_balance_usdt)."""
    return binance_executor.required_balance_usdt(
        capital, leverage if market == "futures" else 1, market)


def _demand(required):
    """R3 — what the WALLET must hold for an UNCOVERED requirement: fee buffer + round UP.

    ``demand = ceil(required × (1 + fee_rate) / step) × step`` — a wallet of exactly
    ``required`` cannot pay the taker fee of the entry it is funding, and the demand must be
    a whole step so the last fraction of a step is never lost.
    """
    if required <= 0:
        return 0.0
    # `round(..., 10)` mirrors `executor._ceil_to_quantum` (float noise would otherwise
    # make 140 × 1.001 round to 140.14000000000001 instead of 140.14).
    return round(math.ceil(round(required * (1.0 + FEE_RATE) / STEP, 9)) * STEP, 10)


def _model(state, leverage, market):
    """``(required, held)`` for one cell — ``held`` is what the exchange really holds.

    Futures, capital 100 (``required = 100 × max(1, L×7%)``); the entry ORDER always
    locks its initial margin, which is the capital itself (notional C×L ÷ L = C):

    ==============================  ==================================  ============
    state                           held by the exchange                need
    ==============================  ==================================  ============
    none                            nothing                             100%
    pending (LIMIT, nothing filled)  C (the resting order's margin)       required − C
    partial (50% executed)           C (filled part + still-locked rest)  required − C
    filled_not_topped                C (the entry margin inside position) required − C
    filled_topped                    required (top-up landed)             0
    filled_topped_loss               required − 30                        LOSS
    filled_topped_profit             required + 20                        0 (capped)
    ==============================  ==================================  ============

    Spot has no margin: the commit locks its quote (``required = C``); after a partial
    fill only the still-resting part is still quote — the rest has already been spent
    into base coins the capital layer cannot see (it compares against the USDT balance).
    """
    required = _required(CAPITAL, leverage, market)
    if state == "none":
        return required, 0.0
    if market == "spot":
        if state == "pending":
            return required, CAPITAL
        if state == "partial":
            return required, CAPITAL * (1.0 - FILL)
        raise AssertionError(f"spot state {state!r} not applicable")
    if state == "pending":
        return required, CAPITAL
    if state == "partial":
        return required, CAPITAL
    if state == "filled_not_topped":
        return required, CAPITAL
    if state == "filled_topped":
        return required, required
    if state == "filled_topped_loss":
        return required, required - LOSS
    if state == "filled_topped_profit":
        return required, required + PROFIT
    raise AssertionError(f"unknown state {state!r}")


def _seed(monkeypatch, state, leverage, market):
    """Put the DB + the mocked exchange in exactly the state this cell describes."""
    lev = leverage if market == "futures" else 1
    agent = AGENT if market == "futures" else SPOT_AGENT
    _cfg(USER, market, agent, SYMBOL, f"{CAPITAL:g}", lev)
    _session(USER, market, [SYMBOL])
    _futures_keys(monkeypatch)
    required = _required(CAPITAL, lev, market)
    # `auto_scan_signals.qty` is the NOTIONAL of the order (core/analyze_scan.py:317).
    notional = f"{CAPITAL * lev:g}" if market == "futures" else f"{CAPITAL:g}"
    plan_id = f"inv-{market}-{state}-x{lev}"
    if state == "pending":
        _plan(USER, SYMBOL, market, plan_id, intent="entry_accepted", qty=notional,
              leverage=lev, agent=agent, entry_filled=0, executed_qty=None,
              order_status="NEW")
    elif state == "partial":
        # `executed_qty` is COINS, `entry_price` is ENTRY: the seeded fill must be the FILL of
        # the pin, otherwise the seeded state is not the state the model describes. Spot buys
        # `CAPITAL / ENTRY` = 1 coin for its 100 USDT quote, so a 50 % fill is 0.5 coins and
        # the quote still resting is 50 (HOLE 6). Futures only needs "some quantity executed"
        # (its reserve comes from the entry margin), so it keeps the small seed.
        executed = FILL * CAPITAL / ENTRY if market == "spot" else 0.05
        _plan(USER, SYMBOL, market, plan_id, intent="partially_filled", qty=notional,
              leverage=lev, agent=agent, entry_filled=0, executed_qty=executed,
              order_status="PARTIALLY_FILLED")
    elif state == "filled_not_topped":
        _plan(USER, SYMBOL, market, plan_id, intent="placed", qty=notional, leverage=lev,
              agent=agent, entry_filled=1, executed_qty=0.05, order_status="FILLED")
    elif state in ("filled_topped", "filled_topped_loss", "filled_topped_profit"):
        _plan(USER, SYMBOL, market, plan_id, intent="protected", qty=notional,
              leverage=lev, agent=agent, entry_filled=1, executed_qty=0.05,
              order_status="FILLED", margin_funded=1)
    elif state != "none":
        raise AssertionError(state)

    rows = {}
    if state == "partial":
        rows = {SYMBOL: {"isolated_wallet": CAPITAL * FILL, "unrealized": 0.0,
                         "has_position": True}}
    elif state == "filled_not_topped":
        rows = {SYMBOL: {"isolated_wallet": CAPITAL, "unrealized": 0.0,
                         "has_position": True}}
    elif state == "filled_topped":
        rows = {SYMBOL: {"isolated_wallet": required, "unrealized": 0.0,
                         "has_position": True}}
    elif state == "filled_topped_loss":
        rows = {SYMBOL: {"isolated_wallet": required, "unrealized": -LOSS,
                         "has_position": True}}
    elif state == "filled_topped_profit":
        rows = {SYMBOL: {"isolated_wallet": required, "unrealized": PROFIT,
                         "has_position": True}}
    _holdings(monkeypatch, rows)
    return plan_id


def _cases():
    out = []
    for leverage in LEVERAGES:
        for state in FUTURES_STATES:
            out.append(pytest.param(
                "futures", state, leverage,
                id=f"futures-{state}-x{leverage}",
            ))
    for state in SPOT_STATES:
        out.append(pytest.param(
            "spot", state, 1,
            id=f"spot-{state}-x1",
        ))
    return out


# ─── HOLE bookkeeping ────────────────────────────────────────────────────────────────────
#
# Every entry below is a cell the tree still gets wrong, i.e. a known hole from the
# audit that this matrix pins. Strict xfail: the day the code is fixed the cell XPASSes
# and the suite fails, which is exactly the reminder to delete the marker.
#
# See specifications/UD/capital_invariant.md § "Open holes" for the full list.
#
# CLOSED (markers removed, cells now assert the invariant):
#   * HOLE 1 — the `/1.4` divisor was only correct at x20. The real initial margin of a
#     resting entry is `notional / leverage = C` at EVERY leverage and is now persisted
#     on the ledger row (`auto_scan_signals.entry_margin`, written by
#     `core/analyze_scan`, read by `core/analyze_capital._capital_ledger_entry_margins`).
#     → `futures-pending × L` and `futures-partial × L` (10 cells).
#   * HOLE 2 — a funded position at a LOSS was clamped up to `required`, hiding the
#     shortfall. `reserved` is now `min(required, equity)`.
#     → `futures-filled_topped_loss × L` (6 cells).
#   * HOLE 3 — `margin_funded` was write-only. A readable positionRisk payload without a
#     row for the coin now means "the position is gone" (reserved 0), and
#     `trading/protection.reconcile_margin_funded_flags` puts the flag back to 0. A position
#     that still EXISTS never clears it (see the owner's "pump once" rule below).
#   * HOLE 4 — `margin_funded` latches after the ONE successful pump (`margin_funded=1`) and
#     the top-up never runs again for that plan, whatever the PnL.
#   * HOLE 5 — a duplicate coin uses its owners' shared size (or the largest one), never 0.
#   * HOLE 6 — `spot-partial`: the reserve is the quote STILL RESTING
#     (`qty − executed_qty × entry_price` in
#     `core/analyze_capital._spot_open_order_locked`) and the cell seeds the pin's 50 %
#     fill (`executed_qty = 0.5` of the 1 coin the 100 USDT quote buys at 100) instead of
#     the 5 % one that made the pin's numbers disagree with the state it described.
#     → `spot-partial × 1`.
#   * HOLE 9 — the isolated-margin top-up used to size by equity (`target − equity`), which
#     re-derived a bigger shortfall on every loss tick and re-pumped the position
#     (`isolatedWallet` 140 → 208 in production). It now pumps
#     `max(0, margin_target − isolatedWallet)` ONCE and latches `margin_funded=1`.
#   * HOLE 10 — a `user_controlled` coin being re-enabled reserves the live hold.
#   * HOLE 11 — the scan preflight blocks on another agent's unreadable requirement.
#   * HOLE 7 — the demand carries the account's TAKER fee (`required × (1 + fee_rate)`),
#     read once per account/market (`/fapi/v1/commissionRate`, spot `/api/v3/account/commission`
#     → `/api/v3/account` `commissionRates`) and cached 10 min, fallback 0.1 % with one
#     `[CAPITAL] fee fallback …` log. See `execution.executor.required_with_fee`.
#   * HOLE 8 — that demand is rounded UP to the symbol's quote step (`_market_filters`
#     `stepSize`, cached, fallback 1e-8 + one `[CAPITAL] step fallback …` log), so a wallet of
#     exactly `required` is never accepted when the real order needs one step more.
#     → `test_hole_no_fee_buffer`, `test_hole_no_step_round_up` and every matrix cell.
#
# No hole is left open: the file carries NO `xfail` marker.


# ─── the matrix ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("market,state,leverage", _cases())
def test_capital_invariant(db, monkeypatch, market, state, leverage):
    """One cell = one (state × leverage × market). Asserts (a), (b) and (c) of the spec."""
    _seed(monkeypatch, state, leverage, market)
    required, held = _model(state, leverage, market)
    reserved = min(held, required)
    # What the INVARIANT asks for, and what the WALLET must hold once R3 adds the fee + step.
    need_raw = max(0.0, required - held)
    need = _demand(need_raw)

    total, parts, invalid = analyze.capital_needs(
        USER, market, [SYMBOL], keys=("key", "secret"))

    assert invalid == [], f"the configured qty is valid, nothing may be dropped: {invalid}"
    assert parts, "every symbol contributes a message fragment"

    # (a) the demand covers the uncovered requirement (plus the fee, never less than it).
    assert reserved + need >= required - 1e-9
    assert total == pytest.approx(need, abs=1e-6), (
        f"{state} x{leverage} {market}: code asks the wallet for {total}, "
        f"the contract says {need} (required {required}, held {held}, "
        f"uncovered {need_raw} + {FEE_RATE:%} fee)")

    # (b) the code's implied reserve equals the amount the exchange really holds: taking the
    #     fee buffer back out of the demand must return `required − held` (never 0 while the
    #     exchange holds nothing, never the whole requirement while it holds the entry margin).
    implied_need = max(0.0, total) / (1.0 + FEE_RATE)
    assert required - implied_need == pytest.approx(reserved, abs=STEP), (
        f"{state} x{leverage} {market}: code reserves {required - implied_need}, "
        f"the exchange holds {held} (capped {reserved})")

    # (c) need >= 0 and the wallet gate agrees with the model.
    assert need >= 0.0
    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    if need > 0:
        _wallet(monkeypatch, need - 1.0)
        assert analyze._agent_enable_capital_block(
            USER, market, SYMBOL) is not None, (
            f"{state} x{leverage} {market}: a wallet of {need - 1.0} (< need {need}) "
            "must be blocked")
        _wallet(monkeypatch, need)
        assert analyze._agent_enable_capital_block(USER, market, SYMBOL) is None, (
            f"{state} x{leverage} {market}: a wallet of exactly need ({need}) must pass")
    else:
        _wallet(monkeypatch, 0.0)
        assert analyze._agent_enable_capital_block(USER, market, SYMBOL) is None, (
            f"{state} x{leverage} {market}: the commit is fully held → an empty wallet is enough")


# ─── HOLE 6: a partially filled Spot order reserves only the RESTING quote ───────────────


def test_spot_partial_fill_reserves_only_the_resting_quote(db, monkeypatch):
    """`qty − executed_qty × entry_price`: the spent quote is in base coins, not in the wallet.

    The row records a **5 %** fill — 0.05 of the 1 coin the 100 USDT quote buys at ``ENTRY``
    — so 5 USDT are already spent (invisible to a USDT-only comparison) and 95 are still
    locked by the resting remainder. Reserving the whole original ``qty`` reported the spent
    part as still held → ``need 0`` for a commitment that is only 95 % funded (HOLE 6).
    """
    _cfg(USER, "spot", SPOT_AGENT, SYMBOL, f"{CAPITAL:g}", 1)
    _session(USER, "spot", [SYMBOL])
    _futures_keys(monkeypatch)
    _plan(USER, SYMBOL, "spot", "inv-spot-resting", intent="partially_filled",
          qty=f"{CAPITAL:g}", leverage=1, agent=SPOT_AGENT, entry_filled=0,
          executed_qty=0.05, order_status="PARTIALLY_FILLED")
    _holdings(monkeypatch, {})

    total, parts, invalid = analyze.capital_needs(
        USER, "spot", [SYMBOL], keys=("key", "secret"))

    assert invalid == []
    assert total == pytest.approx(_demand(0.05 * ENTRY), abs=1e-6), (
        f"5 USDT đã tiêu, 95 vẫn bị khóa → ví còn phải có {_demand(0.05 * ENTRY)} "
        f"(5 + phí); code đòi {total} ({parts})")


# ─── HOLE 1 (primary source): the ledger's `entry_margin` wins at every leverage ────────


@pytest.mark.parametrize("leverage", LEVERAGES)
def test_ledger_entry_margin_is_the_reserve_at_every_leverage(db, monkeypatch, leverage):
    """A resting entry reserves the margin the exchange LOCKED, as persisted on the row.

    The agent config was edited after the order was placed (now 500 USDT at xL) while the
    ledger row still records the real initial margin of the resting order (100 = notional ÷
    leverage). The reserve must be that 100 — not `required / 1.4` (exact only at x20) and
    not the new config — so the need is `required(500) − 100` for EVERY leverage.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, "500", leverage)      # the NEW size
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _holdings(monkeypatch, {})                                 # PENDING: no position yet
    _plan(USER, SYMBOL, "futures", f"inv-margin-x{leverage}", intent="entry_accepted",
          qty=f"{CAPITAL * leverage:g}", leverage=leverage, agent=AGENT,
          order_status="NEW", entry_margin=CAPITAL)            # what the order really locks

    required = _required(500.0, leverage, "futures")
    total, parts, invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL], keys=("key", "secret"))

    assert invalid == []
    assert total == pytest.approx(_demand(required - CAPITAL), abs=1e-6), (
        f"x{leverage}: the resting entry holds {CAPITAL} of the {required} required "
        f"→ demand {_demand(required - CAPITAL)}, got {total} ({parts})")


# ─── holes that no (state × leverage × market) cell can express ──────────────────────────


def test_hole_margin_funded_never_cleared(db, monkeypatch):
    """FILLED + ``margin_funded=1`` and the exchange reports NO position any more.

    ``margin_funded`` is only ever written as 1 (``trading/protection.py:40``; nothing in
    the tree ever sets it back to 0), so a position that was closed by hand / liquidated /
    had its isolated margin withdrawn keeps contributing 0 need for the rest of the plan's
    life. The invariant says reserved == what the exchange holds (nothing) → need = required.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 20)
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _plan(USER, SYMBOL, "futures", "inv-sticky", intent="protected",
          qty=f"{CAPITAL * 20:g}", leverage=20, entry_filled=1, executed_qty=0.05,
          order_status="FILLED", margin_funded=1)
    # The read WORKS and answers rows — there is simply no position for our coin any more.
    _holdings(monkeypatch, {OTHER: {"isolated_wallet": 55.0, "unrealized": 0.0,
                                    "has_position": True}})

    total, _parts, invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL], keys=("key", "secret"))

    required = _required(CAPITAL, 20, "futures")          # 140
    assert invalid == []
    assert total == pytest.approx(_demand(required), abs=1e-6), (
        "the exchange holds nothing for this coin → the whole requirement (+ fee) is back "
        f"in the wallet: {_demand(required)}, got {total}")


def test_reconcile_clears_margin_funded_when_the_position_is_gone(db, monkeypatch):
    """The WRITE side of HOLE 3: the flag goes back to 0 once the position vanished.

    ``reconcile_margin_funded_flags`` is the second direction of the top-up flag (the fast
    protection loop runs it): a readable positionRisk payload without a row for the coin, or an
    equity below the target, means the promise "the whole requirement is inside the position" no
    longer holds. An unreadable read keeps the flag (never free money).
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 20)
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _plan(USER, SYMBOL, "futures", "inv-reconcile", intent="protected",
          qty=f"{CAPITAL * 20:g}", leverage=20, entry_filled=1, executed_qty=0.05,
          order_status="FILLED", margin_funded=1)
    _holdings(monkeypatch, {OTHER: {"isolated_wallet": 55.0, "unrealized": 0.0,
                                    "has_position": True}})

    def _funded() -> int:
        with sqlite3.connect(analyze.DB_PATH) as conn:
            return conn.execute(
                "SELECT margin_funded FROM auto_scan_signals WHERE plan_id='inv-reconcile'"
            ).fetchone()[0]

    result = analyze.reconcile_margin_funded_flags(USER)
    assert result["cleared"] == 1, result
    assert _funded() == 0, "the exchange holds nothing → the plan is not funded any more"

    # …and an UNREADABLE positionRisk never takes the flag back.
    _plan(USER, SYMBOL, "futures", "inv-reconcile-2", intent="protected",
          qty=f"{CAPITAL * 20:g}", leverage=20, entry_filled=1, executed_qty=0.05,
          order_status="FILLED", margin_funded=1)

    def _boom(keys):
        raise RuntimeError("network down")

    monkeypatch.setattr(binance_executor, "futures_isolated_wallets", _boom)
    kept = analyze.reconcile_margin_funded_flags(USER)
    assert kept["cleared"] == 0 and kept["skipped"] == 1, kept
    with sqlite3.connect(analyze.DB_PATH) as conn:
        assert conn.execute(
            "SELECT margin_funded FROM auto_scan_signals WHERE plan_id='inv-reconcile-2'"
        ).fetchone()[0] == 1


def test_reconcile_keeps_margin_funded_when_the_position_is_in_loss(db, monkeypatch):
    """A funded position at a LOSS **keeps** the flag — the pump already ran (owner's rule).

    Clearing it on ``equity < target`` was the money bug: the protection loop re-armed
    ``_futures_topup_isolated_margin`` and the bot fed the loss (``isolatedWallet`` climbed
    140 → 208 in production). The flag now only dies with the POSITION; the capital layer
    still reads the CURRENT equity, so the drawer keeps telling the truth (`reserved` 110,
    `need` 30 — see `futures-filled_topped_loss × L`).
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 20)
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _plan(USER, SYMBOL, "futures", "inv-reconcile-loss", intent="protected",
          qty=f"{CAPITAL * 20:g}", leverage=20, entry_filled=1, executed_qty=0.05,
          order_status="FILLED", margin_funded=1)
    required = _required(CAPITAL, 20, "futures")          # 140
    _holdings(monkeypatch, {
        SYMBOL: {"isolated_wallet": required, "unrealized": -LOSS, "has_position": True}})

    result = analyze.reconcile_margin_funded_flags(USER)

    assert result["cleared"] == 0 and result["kept"] == 1, result
    with sqlite3.connect(analyze.DB_PATH) as conn:
        assert conn.execute(
            "SELECT margin_funded FROM auto_scan_signals WHERE plan_id='inv-reconcile-loss'"
        ).fetchone()[0] == 1, "a loss is NOT a reason to re-arm the pump"

    # …and the money answer still follows the equity (no re-pump needed to tell the truth).
    total, _parts, _invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL], keys=("key", "secret"))
    assert total == pytest.approx(_demand(required - (required - LOSS)), abs=1e-6)


def test_topup_latches_after_the_one_pump_even_when_the_wallet_read_lags(db, monkeypatch):
    """ONE successful POST → ``margin_funded=1``, and a second call posts NOTHING.

    The latch is written right after the POST, before the confirmation read: the wallet number
    may lag by a tick, and a lagging read must never turn into a second pump (that is the
    production 140 → 208). The old code kept the flag at 0 while the re-read was short and
    every later tick posted again.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 30)
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    # `executed_qty` is in COINS and must describe the SAME plan as `qty` (notional USDT):
    # 3000 USDT at ENTRY 100 = 30 coins ordered, 30 coins filled. (A smaller number would be a
    # PARTIAL fill, and the top-up now only funds the filled size — F8.)
    _plan(USER, SYMBOL, "futures", "inv-short-topup", intent="placed",
          qty=f"{CAPITAL * 30:g}", leverage=30, entry_filled=1,
          executed_qty=CAPITAL * 30 / ENTRY,
          order_status="FILLED", margin_funded=0)
    position = {"symbol": SYMBOL, "positionSide": "BOTH",
                "isolatedWallet": "100", "positionAmt": "0.7"}
    monkeypatch.setattr(binance_executor, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a: False)
    monkeypatch.setattr(binance_executor, "signed_request", lambda *a, **k: [dict(position)])
    posted = []
    monkeypatch.setattr(
        binance_executor, "add_isolated_position_margin",
        lambda keys, symbol, side, amount: (posted.append(amount), {"ok": True})[1])
    monkeypatch.setattr(analyze.time, "sleep", lambda *_: None)

    result = analyze._futures_topup_isolated_margin(USER, ("key", "secret"), "inv-short-topup")
    assert result.get("closed") is False
    assert posted == [pytest.approx(_required(CAPITAL, 30, "futures") - CAPITAL)]  # +50, once

    with sqlite3.connect(analyze.DB_PATH) as conn:
        funded = conn.execute(
            "SELECT margin_funded FROM auto_scan_signals WHERE plan_id='inv-short-topup'"
        ).fetchone()[0]
    assert funded == 1, "the pump ran → the plan is funded (latched)"

    # Second pass (the protection loop calls this every tick): zero posts, flag stays 1.
    analyze._futures_topup_isolated_margin(USER, ("key", "secret"), "inv-short-topup")
    assert posted == [pytest.approx(_required(CAPITAL, 30, "futures") - CAPITAL)], posted


def test_topup_pumps_target_minus_wallet_not_equity(db, monkeypatch):
    """The pump amount is ``margin_target − isolatedWallet``, NOT ``target − equity``.

    A position at a LOSS must not be fed: wallet 100, P/L −30, target 150 → the bot posts the
    50 the entry was missing, never the 80 an equity-based reading asks for.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 30)
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _plan(USER, SYMBOL, "futures", "inv-eq-topup", intent="placed",
          qty=f"{CAPITAL * 30:g}", leverage=30, entry_filled=1,
          executed_qty=CAPITAL * 30 / ENTRY,
          order_status="FILLED", margin_funded=0)
    position = {"symbol": SYMBOL, "positionSide": "BOTH", "isolatedWallet": "100",
                "unRealizedProfit": "-30", "positionAmt": "0.7"}
    monkeypatch.setattr(binance_executor, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a: False)
    monkeypatch.setattr(binance_executor, "signed_request", lambda *a, **k: [dict(position)])
    posted = []
    monkeypatch.setattr(binance_executor, "add_isolated_position_margin",
                        lambda keys, symbol, side, amount: (posted.append(amount), {"ok": True})[1])
    monkeypatch.setattr(analyze.time, "sleep", lambda *_: None)

    analyze._futures_topup_isolated_margin(USER, ("key", "secret"), "inv-eq-topup")

    target = _required(CAPITAL, 30, "futures")            # 150
    assert posted == [pytest.approx(target - CAPITAL)], (
        f"isolatedWallet is 100 → {target - CAPITAL} must be posted exactly once, "
        f"not {posted}")


def test_hole_duplicate_coin_requirement_is_zero(db, monkeypatch):
    """Two agents configured on the SAME coin make ``_auto_scan_order_cfg`` ambiguous.

    It answers ``qty=""`` (``trading/autoscan.py:500``) → ``_capital_stored_cfg`` reads 0 →
    ``required`` is 0 and ``capital_needs`` drops the coin as "invalid", so the coin spends
    nothing in every layer that merely logs ``invalid`` (scan preflight, card lock).

    The triggers from ``core/analyze_store.py:400`` only guard NEW writes; a database that
    already carries a double assignment (created before the guard, or by a restored backup)
    keeps it, so the read path has to cope. The fixture drops them for this cell only.
    """
    _cfg(USER, "futures", "ToTo", SYMBOL, f"{CAPITAL:g}", 20)
    with sqlite3.connect(analyze.DB_PATH) as conn:      # legacy double assignment
        conn.execute("DROP TRIGGER IF EXISTS trg_miniapp_agent_symbol_unique_insert")
        conn.execute("DROP TRIGGER IF EXISTS trg_miniapp_agent_symbol_unique_update")
        conn.execute(
            "INSERT INTO miniapp_agent_settings"
            "(user_id,market,agent,symbol,qty,leverage,tp1_share,updated_at) "
            "VALUES (?,?,?,?,?,?,?,'2026-11-01T00:00:00+00:00')",
            (USER, "futures", "BoBo", SYMBOL, f"{CAPITAL:g}", 20, 0.8),
        )
        conn.commit()
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _holdings(monkeypatch, {})

    total, _parts, invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL], keys=("key", "secret"))

    assert invalid == [], "a coin owned by two agents still HAS a size, it is not invalid"
    assert total == pytest.approx(_demand(_required(CAPITAL, 20, "futures")), abs=1e-6)


def test_hole_user_controlled_re_enable_double_counts(db, monkeypatch):
    """``user_controlled`` reserves ``required`` no matter what the exchange holds (L17).

    The reserve is taken from ``required_by_symbol`` — i.e. from the config being evaluated —
    so re-enabling the agent with a BIGGER size says "fully funded, 0 needed" although the
    old position only holds its own equity. The invariant is per commitment: held = equity.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 20)
    _session(USER, "futures", [SYMBOL], user_enabled=0)          # agent off → user_controlled
    _futures_keys(monkeypatch)
    _plan(USER, SYMBOL, "futures", "inv-user-controlled", intent="user_controlled",
          qty=f"{CAPITAL * 20:g}", leverage=20, entry_filled=1, executed_qty=0.05,
          order_status="FILLED", margin_funded=0)
    _holdings(monkeypatch, {SYMBOL: {"isolated_wallet": CAPITAL, "unrealized": 0.0,
                                     "has_position": True}})

    total, _parts, invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL],
        overrides={SYMBOL: (f"{CAPITAL * 2:g}", 20)},   # re-enable with double the size
        keys=("key", "secret"), always_count=[SYMBOL])

    required = _required(CAPITAL * 2, 20, "futures")     # 280
    held = CAPITAL                                        # 100 inside the old position
    assert invalid == []
    assert total == pytest.approx(_demand(required - held), abs=1e-6), (
        f"the exchange holds {held} of the {required} the re-enabled agent needs "
        f"→ demand {_demand(required - held)}, got {total}")


def test_hole_no_fee_buffer(db, monkeypatch):
    """R3: the demand must carry a fee buffer, otherwise "100%" cannot pay the taker fee."""
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 20)
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _holdings(monkeypatch, {})

    total, _parts, _invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL], keys=("key", "secret"))
    required = _required(CAPITAL, 20, "futures")          # 140

    assert total >= required * (1.0 + FEE_RATE) - 1e-9, (
        f"{total} == required leaves nothing for the {FEE_RATE:%} taker fee")

    monkeypatch.setattr(analyze, "_ENABLE_CHECKS", True)
    _wallet(monkeypatch, required)                         # exactly "100%"
    assert analyze._agent_enable_capital_block(USER, "futures", SYMBOL) is not None, (
        "a wallet of exactly required still cannot pay the fee → must be blocked")


def test_hole_no_step_round_up(db, monkeypatch):
    """R3: the wallet demand is rounded UP to the quote stepSize (never understated)."""
    _cfg(USER, "futures", AGENT, SYMBOL, f"{CAPITAL:g}", 20)
    _session(USER, "futures", [SYMBOL])
    _futures_keys(monkeypatch)
    _holdings(monkeypatch, {})

    total, _parts, _invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL], keys=("key", "secret"))
    required = _required(CAPITAL, 20, "futures")                    # 140
    expected = math.ceil(required * (1.0 + FEE_RATE) / STEP) * STEP  # 140.14

    assert total == pytest.approx(expected, abs=1e-9), (
        f"the demand must be `ceil(required × (1+fee) / step) × step`, got {total}")


def test_hole_preflight_fails_open_on_an_unreadable_requirement(db, monkeypatch):
    """An unreadable qty of ANOTHER enabled agent leaves its requirement out of the total.

    ``_autoscan_balance_preflight`` only prints ``[CAPITAL] skip … unreadable`` and carries
    on with the rest (``core/analyze.py:1128``) while the enable/save layers BLOCK on the
    same condition — a requirement that cannot be read is not a requirement of 0.
    """
    _cfg(USER, "futures", "ToTo", SYMBOL, "abc", 20)       # enabled, unreadable size
    _cfg(USER, "futures", "BoBo", OTHER, f"{CAPITAL:g}", 20)
    _session(USER, "futures", [SYMBOL, OTHER])
    _futures_keys(monkeypatch)
    _holdings(monkeypatch, {})
    monkeypatch.setattr(binance_executor, "validate_api_credentials",
                        lambda keys, markets: {x: {"ok": True} for x in markets})
    monkeypatch.setattr(binance_executor, "verify_order_balance",
                        lambda *a, **k: {"available": _required(CAPITAL, 20, "futures")})
    monkeypatch.setattr(analyze, "get_auto_scan_market_settings",
                        lambda uid, market: {"symbol": f"{SYMBOL},{OTHER}"})

    error = analyze._autoscan_balance_preflight(USER, "futures", OTHER)

    assert error is not None, (
        "another agent's requirement is unreadable → the scan must fail closed")
