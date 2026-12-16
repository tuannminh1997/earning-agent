"""The owner's money rule: the isolated-margin top-up pumps EXACTLY ONCE, up to the target.

Production bug this file pins: a futures entry fills with ``C`` (100), the bot tops the margin
up by the reserve ``required − C`` (60) so the position holds ``required`` (160) — and then,
every time the position went into loss, ``reconcile_margin_funded_flags`` cleared
``margin_funded`` (because ``equity < target``) and ``_futures_topup_isolated_margin`` re-derived
a bigger shortfall from the new (lower) equity and pumped again: ``isolatedWallet`` climbed
the target in the owner's account (140 → 208 at the old 2 %/4 % settings). The owner rejects
    that "feed the loss" behaviour.

The contract now (``specifications/UD/margin_topup.md``):

    required = C × max(1, L × 9 %)                      # frozen at entry, `margin_target`
    pump     = max(0, required − isolatedWallet)        # MEASURED on every tick, never equity
    margin_funded = 1  after the ONE successful POST    # then the pump NEVER runs again
    margin_funded = 0  when the POST kept failing       # the reserve stays counted
    clear the flag ONLY when the position no longer exists (never because of PnL)

Money-critical hardening pinned here as well:

* **F1 — a lost response must never double the pump.** ``signed_request`` raises
  ``ExecutorError(-1000)`` AFTER the POST left the process, so Binance may have applied it.
  The outcome is AMBIGUOUS: one POST in that tick, ``[TOPUP_AMBIGUOUS]``, ``margin_funded=0``,
  and the NEXT tick's fresh ``isolatedWallet`` read decides (it latches without posting).
* **F2 — the target never comes from the mutable config.** The entry leverage is read from the
  ledger row (written once at placement); a row with ``margin_target=0`` AND no entry leverage
  refuses to pump (``[TOPUP_NO_TARGET]``) instead of inventing a target.
* **F3 — an already funded row latches without posting.**
* **F8 — a PARTIAL entry only targets the requirement of the FILLED size.**
* **F12 — at most 1 POST per plan per tick, with a persisted backoff (30 s → 2 min → 10 min),
  and no ``time.sleep`` anywhere in the protection path.**
"""

import math
import sqlite3
from datetime import datetime

import pytest

from core import analyze
from credentials import key_store
from execution import executor as binance_executor

USER = 9
AGENT = "ToTo"          # first agent of api.server.AGENT_DEFAULTS["futures"]
SYMBOL = "BTCUSDT"
OTHER = "ETHUSDT"

LEVERAGES = (1, 5, 10, 20, 30, 50, 125)
CAPITALS = (50.0, 100.0, 200.0)
# A reserve only exists when ``L × 5 % > 1`` — at x1/x5/x10/x20 the requirement IS the capital
# (``C × max(1, L × 5 %) = C``), so there is nothing to pump and no pump scenario to test.
PUMPING_LEVERAGES = (30, 50, 125)

FEE_RATE = 0.001     # taker fee every wallet demand carries (R3)
STEP = 0.01          # quote quantum of the symbols used here (executor.demand_quantum)
ENTRY = 100.0        # entry price of every seeded plan


# ─── fixtures ────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def db(monkeypatch, tmp_path):
    """Clean DB for each test (auto_scan_signals + miniapp_agent_settings)."""
    path = str(tmp_path / "margin_topup_once.db")
    monkeypatch.setattr(analyze, "DB_PATH", path)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    analyze.init_auto_scan_db()
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("DELETE FROM miniapp_agent_settings")
        conn.commit()
    return path


def _cfg(user_id, market, agent, symbol, qty, leverage):
    analyze.set_miniapp_agent_settings(user_id, market, agent, symbol, qty, leverage, 0.8)


def _required(capital, leverage, market="futures"):
    """The ONE formula, straight from the executor (never re-implemented here)."""
    return binance_executor.required_balance_usdt(capital, leverage, market)


def _plan(user_id, plan_id, *, capital, leverage, held, margin_target=None,
          margin_funded=0, intent="placed", order_status="FILLED", symbol=SYMBOL,
          executed_coins=None, entry_price=ENTRY):
    """One FILLED ledger row, written the way placement writes it.

    ``qty`` is NOTIONAL (capital × leverage), ``leverage`` is the ENTRY leverage (the column
    ``_upsert_intent(leverage=…)`` freezes at placement) and ``margin_target`` is the
    requirement frozen at entry. ``margin_target=None`` seeds the legacy row written before
    that column existed (0 → the top-up derives it once).

    ``executed_coins`` is the FILLED quantity in COINS (``auto_scan_signals.executed_qty``).
    It defaults to a FULL fill (``notional / entry_price``); pass a smaller number to seed a
    PARTIAL entry (F8).
    """
    notional = float(capital) * max(1, int(leverage or 1))
    target = _required(capital, leverage) if margin_target is None else float(margin_target)
    if executed_coins is None:
        executed_coins = notional / entry_price
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO auto_scan_signals"
            "(user_id,symbol,exchange_symbol,mode,direction,sent_at,plan_id,intent_status,"
            "order_status,entry_price,agent,tp1_share,qty,leverage,entry_filled,"
            "executed_qty,margin_funded,entry_margin,margin_target) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, symbol, symbol, "futures", "LONG", "2026-11-01T00:00:00+00:00",
             plan_id, intent, order_status, entry_price, AGENT, 0.8, notional, leverage,
             1, executed_coins, margin_funded, capital, target),
        )
        conn.commit()
    return target


def _flag(plan_id):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        return conn.execute(
            "SELECT margin_funded FROM auto_scan_signals WHERE plan_id=?", (plan_id,)
        ).fetchone()[0]


def _stored_target(plan_id):
    with sqlite3.connect(analyze.DB_PATH) as conn:
        return conn.execute(
            "SELECT margin_target FROM auto_scan_signals WHERE plan_id=?", (plan_id,)
        ).fetchone()[0]


def _topup_state(plan_id):
    """The persisted retry state (F12) of one plan."""
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT COALESCE(topup_attempts,0) AS topup_attempts, "
            "COALESCE(topup_last_error,'') AS topup_last_error, "
            "COALESCE(topup_next_at,'') AS topup_next_at "
            "FROM auto_scan_signals WHERE plan_id=?", (plan_id,)
        ).fetchone()
    return dict(row)


def _clear_backoff(plan_id):
    """Simulate "the backoff expired" (the test cannot wait 30 s)."""
    with sqlite3.connect(analyze.DB_PATH) as conn:
        conn.execute("UPDATE auto_scan_signals SET topup_next_at='' WHERE plan_id=?",
                     (plan_id,))
        conn.commit()


def _backoff_left(plan_id):
    """Seconds still left on ``topup_next_at`` (negative/0 = expired)."""
    stamp = _topup_state(plan_id)["topup_next_at"]
    if not stamp:
        return 0.0
    return (datetime.fromisoformat(stamp) - analyze.utc_now()).total_seconds()


def _futures_keys(monkeypatch):
    monkeypatch.setattr(key_store, "get_api_keys", lambda *a, **k: ("key", "secret"))


def _exchange(monkeypatch, wallet, unrealized=0.0, symbol=SYMBOL, list_other=False,
              position_amt="1"):
    """Fake positionRisk + the top-up POST recorder. Returns the list of posted amounts.

    ``list_other=True`` answers a payload that lists ANOTHER coin only — the "position gone"
    case a real read can prove. ``wallet=None`` makes the symbol absent from the payload.
    """
    rows = []
    if wallet is not None:
        rows.append({"symbol": symbol, "positionSide": "BOTH",
                     "isolatedWallet": f"{wallet:g}",
                     "unRealizedProfit": f"{unrealized:g}", "positionAmt": f"{position_amt}"})
    if list_other:
        rows.append({"symbol": OTHER, "positionSide": "BOTH", "isolatedWallet": "55",
                     "unRealizedProfit": "0", "positionAmt": "1"})
    monkeypatch.setattr(binance_executor, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a: False)
    monkeypatch.setattr(binance_executor, "signed_request", lambda *a, **k: [dict(r) for r in rows])
    monkeypatch.setattr(binance_executor, "futures_isolated_wallets",
                        lambda keys: {r["symbol"]: {"isolated_wallet": float(r["isolatedWallet"]),
                                                    "unrealized": float(r["unRealizedProfit"]),
                                                    "has_position": True}
                                      for r in rows})
    posts = []
    monkeypatch.setattr(
        binance_executor, "add_isolated_position_margin",
        lambda keys, sym, side, amount: (posts.append(amount), {"ok": True})[1])
    monkeypatch.setattr(analyze.time, "sleep", lambda *_: None)
    return posts


def _live_exchange(monkeypatch, state):
    """positionRisk that re-reads ``state['wallet']`` on EVERY call + the POST recorder.

    ``state`` is the fake exchange side: ``{"wallet": float, "unrealized": float}``. The POST
    hook may mutate it, which is exactly how a transfer that LANDED but whose answer was lost
    is modelled (F1).
    """
    def _read(*a, **k):
        return [{"symbol": SYMBOL, "positionSide": "BOTH",
                 "isolatedWallet": f"{state['wallet']:g}",
                 "unRealizedProfit": f"{state.get('unrealized', 0.0):g}",
                 "positionAmt": "1"}]

    monkeypatch.setattr(binance_executor, "get_futures_margin_type", lambda *a: "isolated")
    monkeypatch.setattr(binance_executor, "_detect_hedge", lambda *a: False)
    monkeypatch.setattr(binance_executor, "signed_request", _read)
    posts = []
    state["posts"] = posts
    return posts


def _demand(amount):
    """R3 wallet demand: fee buffer + round UP to the quote step."""
    if amount <= 0:
        return 0.0
    return round(math.ceil(round(amount * (1.0 + FEE_RATE) / STEP, 9)) * STEP, 10)


def _topup(plan_id=SYMBOL, user_id=USER):
    return analyze._futures_topup_isolated_margin(user_id, ("key", "secret"), plan_id)


# ─── 1. the matrix: L × C × isolatedWallet at fill → ONE post of max(0, required − held) ──


@pytest.mark.parametrize("leverage", LEVERAGES)
@pytest.mark.parametrize("capital", CAPITALS)
@pytest.mark.parametrize("held_kind", ("C", "C/2", "C+10"))
def test_pump_is_required_minus_the_wallet_at_fill(db, monkeypatch, leverage, capital,
                                                   held_kind):
    """`L ∈ {1,5,10,20,50,125}` × `C ∈ {50,100,200}` × held ∈ {C, C/2, C+10}.

    required = C × max(1, L × 5 %) — at EVERY leverage — and the pump is
    ``max(0, required − isolatedWallet_at_first_fill)``, posted at most ONCE.
    """
    held = {"C": capital, "C/2": capital / 2.0, "C+10": capital + 10.0}[held_kind]
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = f"once-x{leverage}-c{capital:g}-{held_kind}"
    target = _plan(USER, plan_id, capital=capital, leverage=leverage, held=held)
    expected_required = capital * max(1.0, leverage * 0.05)
    expected_pump = round(max(0.0, expected_required - held), 8)
    posts = _exchange(monkeypatch, wallet=held)

    result = _topup(plan_id)

    assert target == pytest.approx(expected_required), (
        f"the stored target must be C × max(1, L × 5 %) = {expected_required}, got {target}")
    if expected_pump > 0:
        assert posts == [pytest.approx(expected_pump)], (
            f"x{leverage} C={capital:g} held={held:g}: expected ONE post of "
            f"{expected_pump} (= {expected_required} − {held}), got {posts}")
        assert result["topped"] == pytest.approx(expected_pump)
    else:
        assert posts == [], (
            f"x{leverage} C={capital:g} held={held:g}: the position already holds the target "
            f"({expected_required}) → nothing may be posted, got {posts}")
        assert result["topped"] == 0.0
    # One successful pump (or "already enough") latches the plan.
    assert _flag(plan_id) == 1
    # …and the target frozen at entry is never rewritten by the top-up.
    assert _stored_target(plan_id) == pytest.approx(expected_required)


# ─── 2. funded + loss → ZERO further pump calls, and the reconcile keeps the flag ────────


@pytest.mark.parametrize("leverage", LEVERAGES)
@pytest.mark.parametrize("capital", CAPITALS)
def test_funded_position_in_loss_never_pumps_again(db, monkeypatch, leverage, capital):
    """Equity at 30 % of the target: zero top-up calls, flag stays 1 through the reconcile."""
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = f"once-loss-x{leverage}-c{capital:g}"
    target = _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital + 0.0,
                   margin_funded=1)
    _futures_keys(monkeypatch)
    # isolatedWallet = target, unrealised = −70 % of it → equity = 30 % of the target.
    posts = _exchange(monkeypatch, wallet=target, unrealized=-0.7 * target)

    result = _topup(plan_id)

    assert posts == [], f"a funded position at a loss must never be pumped again: {posts}"
    assert result["topped"] == 0.0
    assert _flag(plan_id) == 1

    # The reconcile tick that runs every protection cycle keeps the latch too.
    counts = analyze.reconcile_margin_funded_flags(USER)
    assert counts["cleared"] == 0 and counts["kept"] == 1, counts
    assert _flag(plan_id) == 1, "equity < target is NOT a reason to re-arm the pump"
    assert posts == [], f"the reconcile must not trigger a pump: {posts}"


# ─── 3. a failed pump: ONE post per tick, backoff, flag 0, reserve still counted ────────


@pytest.mark.parametrize("leverage", (30, 50))
@pytest.mark.parametrize("capital", CAPITALS)
def test_failed_pump_is_one_post_per_tick_with_backoff(db, monkeypatch, leverage, capital):
    """F12: 1 POST per tick (never 5), a growing ``topup_next_at``, NO ``time.sleep``.

    The reserve did NOT move into the position, so the capital layer must go on reserving it:
    a filled-but-not-funded plan still contributes ``required − equity`` to the wallet need.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = f"once-failed-x{leverage}-c{capital:g}"
    target = _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital,
                   margin_funded=0)
    posts = _exchange(monkeypatch, wallet=capital, unrealized=-0.7 * target)
    attempts = []
    monkeypatch.setattr(
        binance_executor, "add_isolated_position_margin",
        lambda keys, sym, side, amount: (attempts.append(amount),
                                         {"ok": False,
                                          "reason": "-4050: Cross balance insufficient"})[1])
    sleeps = []
    monkeypatch.setattr(analyze.time, "sleep", lambda *a, **k: sleeps.append(a))

    result = _topup(plan_id)

    assert len(attempts) == 1, f"at most ONE POST per tick, got {attempts}"
    # the loss is NOT funded: the post asks for target − isolatedWallet, never for the equity gap
    assert attempts == [pytest.approx(target - capital)], attempts
    assert sleeps == [], f"nothing may sleep inside the protection tick: {sleeps}"
    assert "thiếu tiền bơm" in result["reason"], result
    assert result.get("closed") is False
    assert _flag(plan_id) == 0, "a pump that never landed must NOT flag the plan as funded"
    first = _topup_state(plan_id)
    assert first["topup_attempts"] == 1
    assert "-4050" in first["topup_last_error"]
    assert 20 < _backoff_left(plan_id) <= 31, first       # 30 s

    total, parts, invalid = analyze.capital_needs(
        USER, "futures", [SYMBOL], keys=("key", "secret"))
    assert invalid == []
    # The capital layer keeps reading the CURRENT equity of the position (a losing position
    # reports a bigger need) — the POST above still asked for `target − isolatedWallet`, never
    # for that equity gap. The point here: the reserve is still counted as NOT funded.
    equity = max(0.0, capital - 0.7 * target)
    assert total == pytest.approx(_demand(target - equity)), (
        f"the reserve still sits in the wallet → demand {_demand(target - equity)}, "
        f"got {total} ({parts})")

    # Second tick INSIDE the backoff: measured, but no POST and still no sleep.
    waiting = _topup(plan_id)
    assert attempts == [pytest.approx(target - capital)], f"backoff must block the POST: {attempts}"
    assert "backoff" in waiting["reason"], waiting
    assert sleeps == []

    # The backoff grows: 30 s → 2 min → 10 min (cap) as the failures pile up.
    seen = [_backoff_left(plan_id)]
    for _ in range(3):
        _clear_backoff(plan_id)          # "the wait expired"
        _topup(plan_id)
        seen.append(_backoff_left(plan_id))
    assert len(attempts) == 4, f"one POST per tick, one tick per failure: {attempts}"
    assert 20 < seen[1] <= 121 and 110 < seen[2] <= 601, seen      # 30 s → 2 min → 10 min
    assert 590 < seen[3] <= 601, f"the backoff is capped at 10 min: {seen}"
    assert sleeps == [], "no sleep at any point"


# ─── 4. a config change after funding neither moves the target nor pumps again ──────────


def test_config_change_after_funding_does_not_move_the_target(db, monkeypatch):
    """qty 100 → 200 after the pump: ``margin_target`` stays 150 and no second pump happens.

    The target is the requirement of the plan AT ENTRY (``margin_target``), so a later config
    edit can only affect the NEXT plan. The write-once SQL of ``_upsert_intent`` is pinned
    here too: a replayed placement carrying 300 must not overwrite the stored 150.
    """
    capital, leverage = 100.0, 30
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = "once-cfg-change"
    target = _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital,
                   margin_funded=0)
    posts = _exchange(monkeypatch, wallet=capital)

    _topup(plan_id)
    assert posts == [pytest.approx(target - capital)]
    assert _flag(plan_id) == 1
    assert _stored_target(plan_id) == pytest.approx(target)          # 150

    # The owner doubles the agent's qty while the funded position is still open.
    _cfg(USER, "futures", AGENT, SYMBOL, "200", leverage)
    analyze._upsert_intent(
        USER, "futures", SYMBOL, SYMBOL, "LONG", plan_id, f"{plan_id}-e", None, None, None,
        qty=200.0 * leverage, entry_price=100.0, tp1=110.0, tp2=None, sl=96.0,
        intent_status="placed", entry_margin=200.0, margin_target=300.0,
    )

    assert _stored_target(plan_id) == pytest.approx(target), (
        "the target frozen at entry must not move with the config")

    assert _topup(plan_id)["topped"] == 0.0
    assert posts == [pytest.approx(target - capital)], (
        f"a funded plan must never be pumped again after a config edit: {posts}")


# ─── 5. closed position → the flag is cleared and nothing is pumped ─────────────────────


def test_closed_position_clears_the_flag_and_never_pumps(db, monkeypatch):
    """The position is gone (readable payload, other coins only) → flag 0, no POST."""
    capital, leverage = 100.0, 20
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = "once-closed"
    _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital, margin_funded=1)
    _futures_keys(monkeypatch)
    posts = _exchange(monkeypatch, wallet=None, list_other=True)

    counts = analyze.reconcile_margin_funded_flags(USER)

    assert counts == {"plans": 1, "cleared": 1, "kept": 0, "skipped": 0}, counts
    assert _flag(plan_id) == 0, "the exchange holds nothing for this coin any more"

    # The next protection tick calls the top-up: with no position to read there is nothing to
    # pump, and nothing is posted.
    result = _topup(plan_id)
    assert posts == [], f"no position → no pump, got {posts}"
    assert result["topped"] == 0.0
    assert "không thấy vị thế" in result["reason"], result


# ─── 6. the general case: the pump is measured from isolatedWallet, never from equity ────


def test_pump_amount_ignores_the_unrealised_profit(db, monkeypatch):
    """A position already in loss still asks for ``target − isolatedWallet`` — not the loss."""
    capital, leverage = 100.0, 30
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = "once-loss-before-pump"
    target = _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital,
                   margin_funded=0)
    posts = _exchange(monkeypatch, wallet=capital, unrealized=-40.0)   # equity 60

    _topup(plan_id)

    assert posts == [pytest.approx(target - capital)], (
        f"the loss (equity 60) must NOT be funded: expected {target - capital}, got {posts}")
    assert _flag(plan_id) == 1


def test_legacy_row_without_margin_target_derives_and_freezes_it(db, monkeypatch):
    """A row written before ``margin_target`` existed: derive it once, store it, then latch."""
    capital, leverage = 100.0, 30
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = "once-legacy"
    expected = _required(capital, leverage)                      # 150
    _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital,
          margin_target=0.0, margin_funded=0)
    assert _stored_target(plan_id) == 0.0
    posts = _exchange(monkeypatch, wallet=capital)

    _topup(plan_id)

    assert posts == [pytest.approx(expected - capital)]
    assert _stored_target(plan_id) == pytest.approx(expected), (
        "the derived target is persisted so it cannot move afterwards")
    assert _flag(plan_id) == 1


# ─── F1: a LOST RESPONSE after a POST Binance already applied ───────────────────────────


@pytest.mark.parametrize("leverage", PUMPING_LEVERAGES)
@pytest.mark.parametrize("capital", CAPITALS)
def test_lost_response_posts_once_and_the_next_tick_measures_and_latches(
        db, monkeypatch, leverage, capital):
    """`ExecutorError(-1000)` AFTER Binance applied the POST → ONE post, no double pump.

    Old behaviour: the same ``need`` was re-posted up to 5 times, so a 160 target with 60
    already applied became 300. Now the outcome is AMBIGUOUS: ``[TOPUP_AMBIGUOUS]``,
    ``margin_funded=0``, no second POST in that tick — and the next tick's fresh measurement of
    ``isolatedWallet`` (= 180) latches the plan WITHOUT posting.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = f"once-lost-x{leverage}-c{capital:g}"
    target = _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital,
                   margin_funded=0)
    state = {"wallet": float(capital)}
    posts = _live_exchange(monkeypatch, state)

    def _applied_but_lost(keys, sym, side, amount):
        # Binance APPLIED the transfer; the answer never reached us.
        posts.append(amount)
        state["wallet"] += amount
        raise binance_executor.ExecutorError(
            -1000, "lỗi mạng khi gọi /fapi/v1/positionMargin: ReadTimeout")

    monkeypatch.setattr(binance_executor, "add_isolated_position_margin", _applied_but_lost)

    first = _topup(plan_id)

    assert posts == [pytest.approx(target - capital)], (
        f"exactly ONE POST in the tick where the response was lost: {posts}")
    assert state["wallet"] == pytest.approx(target), "the money really moved"
    assert first["ambiguous"] is True, first
    assert first["topped"] == 0.0
    assert _flag(plan_id) == 0, "an AMBIGUOUS outcome must never latch the plan"
    assert _topup_state(plan_id)["topup_attempts"] == 1
    assert _topup_state(plan_id)["topup_next_at"], "the retry is postponed, never immediate"

    # NEXT tick: the measurement sees 160 and latches WITHOUT posting.
    second = _topup(plan_id)

    assert posts == [pytest.approx(target - capital)], (
        f"the next tick must MEASURE, not re-post: {posts}")
    assert _flag(plan_id) == 1
    assert second["topped"] == 0.0
    assert "đủ vốn" in second["reason"], second


# ─── F2: the target never comes from the mutable config ─────────────────────────────────


@pytest.mark.parametrize("cfg_leverage", LEVERAGES)
@pytest.mark.parametrize("capital", CAPITALS)
def test_legacy_row_without_entry_leverage_refuses_to_pump(db, monkeypatch, capsys,
                                                           cfg_leverage, capital):
    """``margin_target = 0`` AND entry leverage unknown → NO pump, NO invented target.

    The current agent config (here: every leverage in the preset list) must never be used to
    derive a target: that is how a 160 plan became a 400 (or 300) pump.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", cfg_leverage)
    plan_id = f"once-notarget-x{cfg_leverage}-c{capital:g}"
    _plan(USER, plan_id, capital=capital, leverage=0, held=capital,
          margin_target=0.0, margin_funded=0)
    posts = _exchange(monkeypatch, wallet=capital)

    result = _topup(plan_id)

    assert posts == [], f"no target → no pump (config x{cfg_leverage}): {posts}"
    assert _flag(plan_id) == 0, "the reserve is still in the wallet → keep counting it"
    assert _stored_target(plan_id) == 0.0, "nothing may be frozen without a target"
    assert "mục tiêu" in result["reason"], result
    assert f"[TOPUP_NO_TARGET] plan={plan_id}" in capsys.readouterr().out


@pytest.mark.parametrize("leverage", LEVERAGES)
@pytest.mark.parametrize("capital", CAPITALS)
def test_legacy_row_uses_the_entry_leverage_not_the_current_config(db, monkeypatch, leverage,
                                                                  capital):
    """Legacy row (``margin_target = 0``) with the LEDGER leverage → the ENTRY target.

    The owner's x5 preset is applied to the agent card AFTER the plan was created: the plan was
    placed at x20 with C = 100, so the requirement is 160 (not ``2000/5 × 1.35 = 540`` and not
    the 400 an x5 derivation would give) and the pump is 60.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", 5)      # the CURRENT config
    plan_id = f"once-legacy-lev-x{leverage}-c{capital:g}"
    expected = capital * max(1.0, leverage * 0.05)
    _plan(USER, plan_id, capital=capital, leverage=leverage, held=capital,
          margin_target=0.0, margin_funded=0)
    posts = _exchange(monkeypatch, wallet=capital)

    _topup(plan_id)

    expected_pump = round(max(0.0, expected - capital), 8)
    assert posts == ([pytest.approx(expected_pump)] if expected_pump > 0 else []), (
        f"x{leverage} C={capital:g}: the target must come from the ENTRY leverage "
        f"({expected}), not from the x5 config, got posts {posts}")
    assert _stored_target(plan_id) == pytest.approx(expected)
    assert _flag(plan_id) == 1


def test_legacy_row_pins_the_x5_preset_scenario(db, monkeypatch):
    """The production scenario: notional 3000, stored qty x30, config now x5 → 150, not 600."""
    _cfg(USER, "futures", AGENT, SYMBOL, "100", 5)               # the owner's preset
    plan_id = "once-legacy-preset"
    target = _plan(USER, plan_id, capital=100.0, leverage=30, held=100.0,
                   margin_target=0.0, margin_funded=0, executed_coins=30.0)
    posts = _exchange(monkeypatch, wallet=100.0)

    _topup(plan_id)

    assert target == 0.0, "the seeded row is the legacy one (no frozen target)"
    assert posts == [pytest.approx(50.0)], (
        f"150 − 100 = 50; deriving from the x5 preset would pump 500: {posts}")
    assert _stored_target(plan_id) == pytest.approx(150.0)


# ─── F3: an already funded row latches WITHOUT posting ─────────────────────────────────


@pytest.mark.parametrize("leverage", LEVERAGES)
@pytest.mark.parametrize("capital", CAPITALS)
def test_already_funded_legacy_row_latches_without_posting(db, monkeypatch, leverage, capital):
    """``held ≥ target`` with ``margin_target = 0`` → latch + freeze, and NOT a single POST."""
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = f"once-funded-x{leverage}-c{capital:g}"
    expected = capital * max(1.0, leverage * 0.05)
    _plan(USER, plan_id, capital=capital, leverage=leverage, held=expected,
          margin_target=0.0, margin_funded=0)
    posts = _exchange(monkeypatch, wallet=expected)

    result = _topup(plan_id)

    assert posts == [], f"the position already holds {expected} → nothing to post: {posts}"
    assert _flag(plan_id) == 1, "a funded plan is latched WITHOUT a POST"
    assert _stored_target(plan_id) == pytest.approx(expected), (
        "the safe target is frozen on the same pass")
    assert "đủ vốn" in result["reason"], result


# ─── F8: a PARTIAL fill only targets the requirement of the FILLED size ─────────────────


@pytest.mark.parametrize("leverage", LEVERAGES)
@pytest.mark.parametrize("capital", CAPITALS)
@pytest.mark.parametrize("filled", (0.5, 0.25))
def test_partial_fill_targets_only_the_filled_size(db, monkeypatch, leverage, capital, filled):
    """Entry 50 % / 25 % filled → target = requirement of the FILLED capital, one POST of it.

    The ledger keeps the requirement of the FULL order as ``margin_target`` (written at
    placement); after the remainder was cancelled the plan must be funded like the size it
    really holds — otherwise the whole reserve lands in a half position.
    """
    _cfg(USER, "futures", AGENT, SYMBOL, f"{capital:g}", leverage)
    plan_id = f"once-partial-x{leverage}-c{capital:g}-{filled:g}"
    notional = capital * max(1, leverage)
    ordered_coins = notional / ENTRY
    executed_coins = ordered_coins * filled
    filled_capital = executed_coins * ENTRY / max(1, leverage)
    full_target = _required(capital, leverage)
    expected_target = _required(filled_capital, leverage)
    expected_pump = round(max(0.0, expected_target - filled_capital), 8)
    _plan(USER, plan_id, capital=capital, leverage=leverage, held=filled_capital,
          margin_target=None, margin_funded=0, executed_coins=executed_coins)
    assert _stored_target(plan_id) == pytest.approx(full_target), "placement froze the FULL target"
    posts = _exchange(monkeypatch, wallet=filled_capital)

    result = _topup(plan_id)

    assert posts == ([pytest.approx(expected_pump)] if expected_pump > 0 else []), (
        f"x{leverage} C={capital:g} {filled:.0%} filled: target must be the requirement of the "
        f"filled {filled_capital:g} (= {expected_target}), never the full {full_target}; "
        f"got posts {posts}")
    assert _stored_target(plan_id) == pytest.approx(expected_target), (
        "the FILLED requirement is frozen as margin_target")
    assert _flag(plan_id) == 1
    assert result["target"] == pytest.approx(expected_target)


def test_full_fill_is_not_mistaken_for_a_partial_one(db, monkeypatch):
    """A stepSize floor (executed slightly below the computed coins) is NOT a partial fill."""
    _cfg(USER, "futures", AGENT, SYMBOL, "100", 30)
    plan_id = "once-floor"
    ordered_coins = (100.0 * 30) / ENTRY                        # 30 coins
    _plan(USER, plan_id, capital=100.0, leverage=30, held=100.0, margin_target=0.0,
          margin_funded=0, executed_coins=ordered_coins * 0.995)   # one step lost to the floor
    posts = _exchange(monkeypatch, wallet=100.0)

    _topup(plan_id)

    assert posts == [pytest.approx(50.0)], (
        f"a rounding loss is not a partial fill → the FULL 50 reserve is pumped: {posts}")
    assert _stored_target(plan_id) == pytest.approx(150.0)


# ─── F2: the entry leverage is written once, by placement ──────────────────────────────


def test_upsert_intent_persists_the_entry_leverage_once(db):
    """`_upsert_intent(leverage=…)` freezes the ENTRY leverage on the ledger row."""
    plan_id = "lev-plan"

    def _write(leverage, target, qty=2000.0):
        analyze._upsert_intent(
            USER, "futures", SYMBOL, SYMBOL, "LONG", plan_id, f"{plan_id}-e",
            None, None, None, qty=qty, entry_price=ENTRY, tp1=110.0, tp2=None, sl=95.0,
            intent_status="placed", entry_margin=100.0, margin_target=target,
            leverage=leverage,
        )

    def _stored_leverage():
        with sqlite3.connect(analyze.DB_PATH) as conn:
            return conn.execute(
                "SELECT leverage FROM auto_scan_signals WHERE plan_id=?", (plan_id,)
            ).fetchone()[0]

    _write(20, 160.0)
    assert _stored_leverage() == 20

    # A later write (placement replay / recovery / config edited to x5) keeps the entry value.
    _write(5, 540.0, qty=10000.0)
    assert _stored_leverage() == 20, "the leverage frozen at entry must not move"
    assert _stored_target(plan_id) == pytest.approx(160.0)
