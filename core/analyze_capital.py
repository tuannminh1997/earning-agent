"""Capital requirement maths: required, reserved, locked and per-symbol needs.

Split out of core/analyze.py; the public entry point re-exports every name below.
"""

import math
import re
import sqlite3
from trading.autoscan import (
    _auto_scan_order_cfg,
    get_agent_selection_state,
    get_auto_scan_market_settings,
    get_miniapp_agent_configs,
)
from core.analyze_config import DB_PATH, _parse_auto_scan_symbols_text
from core.analyze_store import (
    get_agent_count,
    init_auto_scan_db,
)
# The capital requirement lives in ONE place (`execution.executor`): this module reads the
# constant and the function from there instead of re-typing the number, so a change to
# FUTURES_BALANCE_RISK_PCT can never drift from the divisor / ranking below (execution/ has
# no import-time dependency on core/, so this cannot create a cycle).
from execution import executor
FUTURES_BALANCE_RISK_PCT = executor.FUTURES_BALANCE_RISK_PCT




# Terminal intent statuses (no further action needed)
_TERMINAL_INTENT_STATUSES = {
    "placed", "closed", "canceled", "expired", "failed",
    # User explicitly canceled the protection orders on Binance GUI. This is
    # terminal by design: do not silently recreate them on the next poll.
    "manual_canceled",
    # User unchecked the agent in the Mini App. Exchange orders stay untouched,
    # but Teopard no longer monitors, protects or records PNL for that plan.
    "user_controlled",
}




# Intent statuses that mean "an order/position is live on the exchange right now".
_CAPITAL_LIVE_INTENT_STATUSES = (
    "preparing", "entry_submitting", "entry_unknown", "entry_accepted",
    "partially_filled", "protection_submitting", "placed", "protected",
    "recovery_required", "closing",
)


# D7: ``closing`` means the position is being unwound — the money is coming BACK,
# so the requirement must not be treated as committed (it double-counted a plan
# that no longer needs the full margin).
_CAPITAL_COMMITTED_INTENT_STATUSES = tuple(
    status for status in _CAPITAL_LIVE_INTENT_STATUSES if status != "closing")


# A7 — the "being unwound" marker lives on ORDER_STATUS, not on the intent.
#
# ``intent_status='closing'`` is dead: EVERY closing writer records
# ``order_status='closing'`` and keeps ``intent_status='recovery_required'`` —
# ``trading/recovery._mark_futures_plan_closing`` (trading/recovery.py:688-689) and the ~10
# ``_set_status("recovery_required", order_status="closing", …)`` calls in core/analyze.py.
# The intent must stay ``recovery_required``: that value is what the recovery loop retries
# (``trading/recovery.py:1028`` scans the live intents, ``core/analyze.py:300`` re-checks the
# position of a ``recovery_required`` plan), so we cannot move the plan out of it.
#
# Therefore the capital layer MIRRORS the order marker instead of inventing a new writer state
# (least risky: a read-side-only change, the plan stays in every recovery query). The fragment
# below is appended to EVERY "is this coin committed?" query, so no reader can drift from the
# writers again, and BOTH spellings are honoured (the legacy ``intent_status='closing'`` via
# ``_CAPITAL_COMMITTED_INTENT_STATUSES`` and the real ``order_status='closing'``).
_CAPITAL_CLOSING_ORDER_STATUS = "closing"
_CAPITAL_NOT_CLOSING_SQL = (
    f"AND LOWER(COALESCE(order_status,'')) <> '{_CAPITAL_CLOSING_ORDER_STATUS}'")



# The app's default leverage for Futures when the config is missing/0 (G11/G12).
CAPITAL_DEFAULT_FUTURES_LEVERAGE = 20


# LAST-RESORT entry-margin divisor. The initial margin of a resting Futures entry is
# `notional / leverage = C` (the configured capital) at EVERY leverage, and
# `required = C × max(1, L × FUTURES_BALANCE_RISK_PCT)`, so the divisor below equals `C`
# only at L = 20 (8 % × 20 = 1.6). It is therefore NOT a formula for the entry margin any
# more: it is the final conservative value used only when neither the ledger column
# `auto_scan_signals.entry_margin` nor the configured capital can be read, so that a live
# order is never reserved as 0 money. Derived from the SAME constant the requirement uses,
# so it can never drift from `required_balance_usdt` again (it was a hand-typed 1.4).
# See specifications/UD/capital_reserved_fallback.md and `_capital_entry_margin`.
CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR = max(
    1.0, round(CAPITAL_DEFAULT_FUTURES_LEVERAGE * FUTURES_BALANCE_RISK_PCT, 10)
)


# Granularity of every amount this module PRINTS and ADDS UP (A9/A11): 0.01 USDT.
# Each coin's wallet demand is rounded UP to it and the scope total is the plain sum of those
# printed values, so `sum(parts) == total` and the sentence the drawer paints can never
# disagree with the number the save gate compares by a rounding cent.
CAPITAL_DISPLAY_QUANTUM = 0.01




# One-shot log guard: capital runs on the 3s agent-status poll, so an unreadable roster or a
# skipped symbol must be reported once instead of on every tick.
_CAPITAL_WARNED: set[tuple] = set()


# "not passed in" marker for helpers that accept an already-resolved value.
_UNSET = object()


def _capital_warn_once(key: tuple, message: str) -> None:
    """Print ``message`` once per ``key``."""
    if key in _CAPITAL_WARNED:
        return
    _CAPITAL_WARNED.add(key)
    print(message, flush=True)




def _enabled_agent_names(user_id: int, market: str) -> set[str] | None:
    """Agent names the user has ENABLED right now; ``None`` = the enabled state cannot be read.

    The enabled roster comes from the SAME source the Auto Scan uses to decide whether an
    agent may scan or place an order — it is not a new flag:
      * ``auto_scan_market_settings.user_enabled`` is the tab intent (``_read_agent_plans``
        paints every agent "Nghỉ ngơi" while it is0);
      * ``auto_scan_market_settings.symbol`` is the comma list of the coins whose agent is
        ticked in the Mini App ("Select employees") — the per-agent ON/OFF switch; un-ticking
        an agent removes its coin from it (``set_auto_scan_session_symbols``) and
        ``trading.autoscan.agent_selection_allows`` is the gate in front of every order;
      * the admin ``agent_count`` quota caps which agents may run at all
        (``_agents_allowed_by_admin``), so an agent beyond it is never enabled.
    """
    market = str(market or "futures").lower()
    try:
        state = get_agent_selection_state(user_id, market)
    except Exception as exc:  # noqa: BLE001 - unreadable → conservative "count everything"
        _capital_warn_once(
            ("roster-error", int(user_id), market),
            f"[CAPITAL] không đọc được danh sách agent đang bật user={user_id} "
            f"market={market} error={type(exc).__name__} -> vẫn tính mọi symbol",
        )
        return None
    if state is None:
        # No session row at all: there is no enabled roster to compare against (the caller may
        # be evaluating an agent that was never enabled) → do not filter.
        return None
    if not state.get("user_enabled"):
        # The whole tab is off → no agent of this market is enabled.
        return set()
    selected = set(_parse_auto_scan_symbols_text(state.get("symbol"), market))
    if not selected:
        # Tab ON but no coin is ticked: there is no selection to judge against (and no agent can
        # place an order either). Treat it as UNREADABLE instead of "everyone is off" — dropping
        # every coin here would report 0 USDT needed, i.e. fail OPEN on money.
        return None
    allowed = _agents_allowed_by_admin(market)   # None = quota unreadable → no quota filter
    try:
        configs = get_miniapp_agent_configs(user_id, market) or {}
    except Exception:  # noqa: BLE001 - no agent→coin map means no owner to judge
        return None
    names: set[str] = set()
    for name, agent_cfg in configs.items():
        symbol = str((agent_cfg or {}).get("symbol") or "").upper()
        if not symbol or symbol not in selected:
            continue
        if allowed is not None and str(name) not in allowed:
            continue
        names.add(str(name))
    return names




def _capital_live_plan_owners(user_id: int, mode: str) -> dict[str, set[str]]:
    """``{SYMBOL: {agent names}}`` from the ledger — every still-live plan knows its owner.

    Needed because the Mini App can re-assign an agent to another coin while its old plan is
    still live: that coin then has no card pointing at it, but ``auto_scan_signals.agent``
    still records which agent spent the money.
    """
    live = tuple(_CAPITAL_LIVE_INTENT_STATUSES) + ("user_controlled",)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT DISTINCT UPPER(symbol), TRIM(agent) FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? AND agent IS NOT NULL AND TRIM(agent)<>'' "
                "AND LOWER(COALESCE(intent_status,'')) IN "
                f"({','.join('?' for _ in live)})",
                (user_id, mode, *live),
            ).fetchall()
    except sqlite3.Error:
        return {}
    owners: dict[str, set[str]] = {}
    for symbol, agent in rows:
        if symbol and agent:
            owners.setdefault(str(symbol), set()).add(str(agent))
    return owners




def _disabled_agent_symbols(user_id: int, market: str) -> set[str] | None:
    """Symbols whose owning agent is NOT enabled right now; ``None`` = cannot tell.

    A plan placed while the agent was ON keeps ``intent_status='placed'`` after the user
    switches that agent OFF, so the ledger alone cannot tell a live commitment the bot must
    fund from one it must forget. Production bug (money): Spot wallet 33 USDT, MiMi buying
    30 XAUTUSDT was rejected with "30 + 10 ETH bên KiKi" while KiKi's agent was OFF.

    Both owner sources are used — the agent card (``miniapp_agent_settings``, the coin assigned
    to that agent) and the plan's own ``auto_scan_signals.agent``. A coin is excluded only when
    EVERY owner is disabled, so a coin re-assigned to a running agent is still counted.
    ``None`` (roster unreadable / DB error) keeps the old conservative behaviour: count it.
    """
    market = str(market or "futures").lower()
    try:
        configs = get_miniapp_agent_configs(user_id, market) or {}
    except Exception as exc:  # noqa: BLE001 - cannot read the owners → do not filter
        _capital_warn_once(
            ("owners-error", int(user_id), market),
            f"[CAPITAL] không đọc được cấu hình agent user={user_id} market={market} "
            f"error={type(exc).__name__} -> vẫn tính mọi symbol",
        )
        return None
    if not configs:
        # No roster to read: either the user never configured agents or the row is missing.
        # Filtering now would drop EVERY coin and fail open, so keep counting (fail-closed
        # on money).
        return None
    enabled = _enabled_agent_names(user_id, market)
    if enabled is None:
        return None
    owners: dict[str, set[str]] = {}
    for name, agent_cfg in configs.items():
        symbol = str((agent_cfg or {}).get("symbol") or "").upper()
        if symbol:
            owners.setdefault(symbol, set()).add(str(name))
    for symbol, plan_owners in _capital_live_plan_owners(user_id, market).items():
        owners.setdefault(symbol, set()).update(plan_owners)
    return {symbol for symbol, names in owners.items()
            if names and not (names & enabled)}




def _without_disabled_agents(user_id: int, market: str, symbols: set[str],
                             keep=None, disabled=_UNSET) -> set[str]:
    """Drop the symbols whose agent is switched OFF (``keep`` = symbols under evaluation).

    ``disabled`` may be passed in already resolved (``capital_needs`` computes it once per
    call); the default sentinel means "look it up now".
    """
    if not symbols:
        return symbols
    if disabled is _UNSET:
        disabled = _disabled_agent_symbols(user_id, market)
    if not disabled:
        return symbols
    kept = {str(raw or "").strip().upper() for raw in (keep or ()) if str(raw or "").strip()}
    dropped = sorted((symbols & disabled) - kept)
    if dropped:
        _capital_warn_once(
            ("skip", int(user_id), str(market).lower(), tuple(dropped)),
            f"[CAPITAL] skip {','.join(dropped)}: agent đang TẮT -> không tính vào tổng",
        )
    return symbols - set(dropped)




def _symbols_with_live_order(user_id: int, mode: str, keep=None,
                             disabled=_UNSET) -> set[str]:
    """Coins that already have an order/position on the exchange.

    Binance has already taken that margin out of the available balance, so
    counting the requirement a second time double-counts and blocks an agent
    that actually fits (ToTo160 in Pending order + BoBo160 must not read as320).

    ``closing`` is NOT committed: the plan is unwinding and its margin is being
    returned to the wallet, so reserving it again would over-count (D7). The marker is read
    from ``order_status`` as well, because that is where every closing writer puts it (A7,
    ``_CAPITAL_NOT_CLOSING_SQL``).

    A coin whose owning agent is switched OFF is NOT committed (``_without_disabled_agents``):
    the bot no longer sizes, tops up or protects that plan, so its leftover ledger row must
    neither reserve money nor read as a live commitment the other agents have to fund.
    ``keep`` exempts the symbols the caller is currently evaluating (enabling/saving that
    very agent, whose live order still holds real money).
    """
    live = set(_CAPITAL_COMMITTED_INTENT_STATUSES)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT DISTINCT UPPER(symbol) FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? "
                "AND LOWER(COALESCE(intent_status,'')) IN "
                f"({','.join('?' for _ in live)}) "
                f"{_CAPITAL_NOT_CLOSING_SQL}",
                (user_id, mode, *sorted(live)),
            ).fetchall()
    except sqlite3.Error:
        return set()
    symbols = {str(row[0]) for row in rows if row[0]}
    return _without_disabled_agents(user_id, mode, symbols, keep, disabled)




def _symbols_user_controlled(user_id: int, mode: str, keep=None,
                             disabled=_UNSET) -> set[str]:
    """Coins whose only plan is ``user_controlled`` (the user turned the agent off - L17).

    The order is still live on the exchange but the bot no longer sizes, tops up
    or protects it, so the plan can never ask for more than the config already
    committed: it is counted as committed with ``reserved = required`` (contributes
    0 need) instead of being summed again from scratch.

    Symbols of an agent that is switched OFF right now are excluded as well
    (``_without_disabled_agents``): a disabled agent's plan is no longer part of the total.
    """
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT DISTINCT UPPER(symbol) FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? "
                "AND LOWER(COALESCE(intent_status,'')) = 'user_controlled'",
                (user_id, mode),
            ).fetchall()
    except sqlite3.Error:
        return set()
    symbols = {str(row[0]) for row in rows if row[0]}
    return _without_disabled_agents(user_id, mode, symbols, keep, disabled)




# Only "," + exactly 3 digits at the end of the string is a thousands separator ("1,000" → 1000).
_QTY_THOUSANDS_SUFFIX = re.compile(r",\d{3}$")




def _capital_parse_qty(raw) -> float:
    """Configured quantity → float > 0; unreadable → 0.0.

    Users type all 3 forms: "1000", "1,000"/"1 000" (thousands separators) and
    "1.000"/"1,5" (decimal separators). Rule (H13):
      - BOTH ',' and '.' present → the mark appearing LAST is the decimal separator;
      - only ',' followed by exactly 3 digits at the end → thousands separator;
      - otherwise → decimal separator.
    Spaces are always thousands separators and are removed.
    """
    text = str(raw if raw is not None else "").strip()
    if not text:
        return 0.0
    text = text.replace("\u00a0", "").replace(" ", "").replace("_", "")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        text = (text.replace(",", "") if _QTY_THOUSANDS_SUFFIX.search(text)
                else text.replace(",", "."))
    try:
        value = float(text)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return value




def _capital_leverage(raw, market: str, symbol: str = "") -> int:
    """Leverage used to compute capital; Futures missing/0 → 20 (the app default).

    ``int(cfg.get("leverage") or 1)`` used to make Futures with missing leverage fall back to 1 →
    required = qty instead of qty × 1.6, i.e. UNDER-counting capital and letting the user save/enable when the wallet
    is short (G11/G12). Spot has no leverage → always 1.
    """
    if str(market).lower() != "futures":
        return 1
    try:
        leverage = int(float(raw))
    except (TypeError, ValueError):
        leverage = 0
    if leverage < 1:
        print(f"[CAPITAL] leverage fallback sym={symbol or '?'} "
              f"value={raw!r} -> {CAPITAL_DEFAULT_FUTURES_LEVERAGE}", flush=True)
        return CAPITAL_DEFAULT_FUTURES_LEVERAGE
    return leverage




def _capital_duplicate_cfg(user_id: int, market: str, symbol: str) -> tuple[float, int] | None:
    """(qty, leverage) of a coin that TWO agents configure; ``None`` = not readable at all.

    ``_auto_scan_order_cfg`` deliberately refuses to answer for a coin with more than one owner
    (``agent_config_ambiguous`` → ``qty=""``, ``trading/autoscan.py:499-510``) because the ORDER
    layer must never let agent A spend agent B's size. The capital layer asks a different
    question — "how much does this coin cost the wallet" — and a coin that exists in the ledger
    costs money whatever its owner is. Reading the ambiguity as "no size" turned the whole
    requirement into ``0`` and dropped the coin as ``invalid`` (HOLE 5): free money.

    A duplicate can only survive the unique trigger of ``core/analyze_store`` on a database that
    predates it (or came from a restored backup), so the read path has to cope:

      * every owner agrees → that size (one coin, one size; nothing is ambiguous about the money);
      * the owners disagree → the LARGEST requirement + a ``[CAPITAL]`` warning naming them: an
        ambiguity may never shrink the demand (fail closed on money);
      * no owner has a readable size → ``None`` → the caller keeps the old "invalid" BLOCK.
    """
    try:
        configs = get_miniapp_agent_configs(user_id, market) or {}
    except Exception as exc:  # noqa: BLE001 - caller reports the symbol as invalid
        print(f"[CAPITAL] duplicate read failed symbol={symbol} "
              f"error={type(exc).__name__}", flush=True)
        return None
    owners: list[tuple[str, float, int]] = []
    for name, agent_cfg in configs.items():
        if str((agent_cfg or {}).get("symbol") or "").strip().upper() != str(symbol).upper():
            continue
        qty = _capital_parse_qty((agent_cfg or {}).get("qty"))
        lev = _capital_leverage((agent_cfg or {}).get("leverage"), market, symbol)
        if qty > 0:
            owners.append((str(name), qty, lev))
    if not owners:
        return None
    names = ",".join(name for name, _qty, _lev in owners)
    if len({(qty, lev) for _name, qty, lev in owners}) == 1:
        qty, lev = owners[0][1], owners[0][2]
        _capital_warn_once(
            ("duplicate-same", int(user_id), str(market).lower(), symbol),
            f"[CAPITAL] {symbol} do {len(owners)} agent cùng đặt ({names}) nhưng cùng khối lượng "
            f"{qty:g}@x{lev} -> dùng chung, vẫn tính vốn",
        )
        return qty, lev
    # Owners disagree: keep the BIGGEST requirement, never 0 (fail closed on money). The
    # requirement is asked from the ONE formula (`executor.required_balance_usdt`, which is
    # `qty × max(1, L × FUTURES_BALANCE_RISK_PCT)` on Futures and the plain qty on Spot)
    # instead of re-typing the ratio here, so the ranking can never disagree with the gate
    # that sizes the order.
    qty, lev = max(
        owners,
        key=lambda item: executor.required_balance_usdt(item[1], item[2], market),
    )[1:]
    _capital_warn_once(
        ("duplicate-diff", int(user_id), str(market).lower(), symbol),
        f"[CAPITAL] {symbol} bị {len(owners)} agent đặt với khối lượng KHÁC nhau "
        f"({', '.join(f'{name}={q:g}@x{l}' for name, q, l in owners)}) -> tạm tính theo mức "
        f"lớn nhất {qty:g}@x{lev} để không thiếu vốn; sửa lại cấu hình agent",
    )
    return qty, lev


def _capital_stored_cfg(user_id: int, market: str, symbol: str) -> tuple[float, int]:
    """(qty, leverage) CURRENTLY stored for the symbol — the config the live order uses."""
    try:
        cfg = _auto_scan_order_cfg(user_id, market, symbol) or {}
    except Exception as exc:  # noqa: BLE001 - caller reports the symbol as invalid
        print(f"[CAPITAL] config read failed symbol={symbol} "
              f"error={type(exc).__name__} -> not counted", flush=True)
        return 0.0, _capital_leverage(None, market, symbol)
    if cfg.get("agent_config_ambiguous"):
        # HOLE 5: two agents on one coin is not "no size" — the money question still has an
        # answer (the owners' own config), and it must never become 0.
        duplicate = _capital_duplicate_cfg(user_id, market, symbol)
        if duplicate is not None:
            return duplicate
    qty = _capital_parse_qty(cfg.get("qty"))
    leverage = _capital_leverage(cfg.get("leverage"), market, symbol)
    return qty, leverage




def _spot_open_order_locked(user_id: int, symbol: str) -> float | None:
    """Quote value STILL locked by an open Spot order of ``symbol``.

    Spot has no margin: the quote part of an unfilled LIMIT entry is NOT in
    ``free`` of /api/v3/account. The bot's order book records exactly that part (the row's qty
    for Spot is USDT) → read the live row.

    A PARTIALLY filled Spot order has already SPENT part of that quote into base coins the
    capital layer cannot see (it compares against the USDT balance), so what the exchange
    still holds as quote is the RESTING remainder:

        resting = qty − executed_qty × entry_price

    (``auto_scan_signals.qty`` is the quote USDT of a Spot order, ``executed_qty`` is coins
    and ``entry_price`` the price they were bought at). Reserving the whole original ``qty``
    reported the already-spent quote as still locked, i.e. ``need 0`` for a commitment that is
    only partly funded (HOLE 6, matrix cell ``spot-partial``).

    No row / unreadable / nothing left resting → ``None`` so the caller falls back to
    ``required`` (conservative: the quote sits in base coins now, never counted as free).
    """
    statuses = _CAPITAL_COMMITTED_INTENT_STATUSES
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT qty, COALESCE(executed_qty,0), COALESCE(entry_price,0) "
                "FROM auto_scan_signals "
                "WHERE user_id=? AND mode='spot' AND UPPER(symbol)=? "
                "AND LOWER(COALESCE(intent_status,'')) IN "
                f"({','.join('?' for _ in statuses)}) "
                f"{_CAPITAL_NOT_CLOSING_SQL} "
                "ORDER BY id DESC LIMIT 1",
                (user_id, str(symbol).upper(), *statuses),
            ).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    locked = _capital_parse_qty(row[0])
    if locked <= 0:
        return None
    executed = _capital_parse_qty(row[1])
    price = _capital_parse_qty(row[2])
    if executed > 0 and price > 0:
        resting = locked - executed * price
        # Nothing left resting (fully executed, or the numbers disagree) → cannot tell how
        # much quote is still locked → conservative fallback in the caller.
        return resting if resting > 0 else None
    return locked




def _capital_ledger_fill_states(
        user_id: int, market: str) -> tuple[set[str], set[str], set[str]]:
    """``(filled_funded, partially_filled, funded_partial)`` — one ledger read for all three.

    Only the NEWEST live plan of a coin may decide (rows come back newest-first).

    ``filled_funded`` — FILLED **and** ``margin_funded=1``: the reserve was topped up
    INTO the position, so the coin holds its WHOLE ``required`` and must contribute
    ``0`` to the wallet need. "filled" = ``entry_filled`` / ``executed_qty > 0`` /
    ``order_status='FILLED'`` (the rule ``trading/recovery._plan_close_payload`` uses);
    "funded" = ``margin_funded``, written by
    ``trading/protection._futures_topup_isolated_margin`` once the position holds the
    full target.

    ``partially_filled`` — ``executed_qty > 0`` but the entry never reached "fully
    filled" (``entry_filled=0`` **and** ``order_status != 'FILLED'``), and the coin is
    not filled+funded. The top-up only runs after a FULL fill, so ``margin_funded``
    stays ``0`` for these and the exchange holds the filled part's margin **plus** the
    margin the unfilled remainder of the order still locks — the whole entry margin
    ``C``. Reserving only the filled half would free that locked remainder
    (``tests/test_capital_reserved.py::test_partial_fill_*``).

    ``funded_partial`` — the same "entry never fully filled" state **but** the user
    topped the partial position up by hand (``margin_funded=1``). It is a member of
    ``filled_funded`` too, and additionally tells ``_capital_reserved_map`` that the
    position is SMALLER than the commitment, so its equity cannot be compared with the
    full requirement and the reserve stays ``required``
    (``test_partial_fill_manually_funded_contributes_nothing``). A FULLY filled position
    is never in this set: there the equity is the truth, so a funded position at a loss
    reserves its (lower) equity (HOLE 2).

    The ledger CANNOT be asked "is executed < ordered?": ``auto_scan_signals.qty`` is
    NOTIONAL USDT (``qty × leverage``) while ``executed_qty`` is coins, so the two are
    never comparable. The fill flags above are the only reliable signal.

    Unreadable ledger (missing column / sqlite error) → three empty sets, i.e. the
    conservative entry-margin floor still applies.
    """
    live = set(_CAPITAL_COMMITTED_INTENT_STATUSES)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT UPPER(symbol), UPPER(COALESCE(exchange_symbol,'')), "
                "COALESCE(entry_filled,0), COALESCE(executed_qty,0), "
                "UPPER(COALESCE(order_status,'')), COALESCE(margin_funded,0) "
                "FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? "
                "AND LOWER(COALESCE(intent_status,'')) IN "
                f"({','.join('?' for _ in live)}) "
                f"{_CAPITAL_NOT_CLOSING_SQL} "
                "ORDER BY id DESC",
                (user_id, market, *sorted(live)),
            ).fetchall()
    except sqlite3.Error:
        return set(), set(), set()
    funded: set[str] = set()
    partial: set[str] = set()
    funded_partial: set[str] = set()
    seen: set[str] = set()
    for symbol, exchange_symbol, entry_filled, executed_qty, order_status, margin_funded in rows:
        status = str(order_status or "").upper()
        executed = _capital_parse_qty(executed_qty)
        filled = bool(entry_filled) or executed > 0 or status == "FILLED"
        # "Some quantity executed, but the entry was never marked FULLY filled."
        only_partially_filled = executed > 0 and not (bool(entry_filled) or status == "FILLED")
        for name in (str(symbol or ""), str(exchange_symbol or "")):
            if not name or name in seen:
                continue
            seen.add(name)
            if filled and margin_funded:
                # filled + topped up wins over partial: a partial position the user
                # funded by hand IS funded.
                funded.add(name)
                if only_partially_filled:
                    funded_partial.add(name)
            elif only_partially_filled:
                partial.add(name)
    return funded, partial, funded_partial


def _capital_ledger_entry_margins(user_id: int, market: str) -> dict[str, float]:
    """``{SYMBOL: entry_margin}`` — the REAL initial margin of each coin's live order.

    ``auto_scan_signals.entry_margin`` is written by ``core/analyze_scan`` at placement
    (``notional / max(1, leverage)`` = the configured capital ``C``, at EVERY leverage),
    refreshed on fill from the real position (``trading/protection``) and zeroed when the
    plan ends (cancel / expire / close). It is the amount the exchange really locks for a
    resting entry, which is why it — and not ``required / 1.8``, exact only at x20 —
    answers "how much does the exchange already hold" for a pending or partially filled
    order (specifications/UD/capital_invariant.md, HOLE 1).

    Only the NEWEST live committing plan of a coin may decide (rows come back
    newest-first); ``closing`` is not committed (``_CAPITAL_NOT_CLOSING_SQL``, A7). Values
    ``<= 0`` (column absent, row
    written before the migration, plan already unwinding) are left out, so the caller
    falls back to the configured capital and finally to
    ``CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR``.

    Unreadable ledger (missing column / sqlite error) → ``{}`` (never raises).
    """
    live = set(_CAPITAL_COMMITTED_INTENT_STATUSES)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT UPPER(symbol), UPPER(COALESCE(exchange_symbol,'')), "
                "COALESCE(entry_margin,0) "
                "FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? "
                "AND LOWER(COALESCE(intent_status,'')) IN "
                f"({','.join('?' for _ in live)}) "
                f"{_CAPITAL_NOT_CLOSING_SQL} "
                "ORDER BY id DESC",
                (user_id, market, *sorted(live)),
            ).fetchall()
    except sqlite3.Error:
        return {}
    margins: dict[str, float] = {}
    seen: set[str] = set()
    for symbol, exchange_symbol, entry_margin in rows:
        names = [name for name in (str(symbol or ""), str(exchange_symbol or ""))
                 if name and name not in seen]
        if not names:
            continue
        try:
            value = float(entry_margin or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if not math.isfinite(value) or value <= 0:
            value = 0.0
        for name in names:
            seen.add(name)
            if value > 0:
                margins[name] = value
    return margins


def _capital_position_entry(wallets, symbol):
    """positionRisk row for ``symbol`` — ``None`` when the payload has no row for it.

    Exact key first, then the BASE ⇄ BASEUSDT spelling: the agent config/session
    list can hold ``BTC`` (or the demo ticker stored in ``exchange_symbol``) while
    ``/fapi/v2/positionRisk`` answers ``BTCUSDT``. A bare ``wallets.get(symbol)``
    missed that row and silently downgraded a FILLED position to the pending-order
    fallback ``required / 1.8``.
    """
    if not isinstance(wallets, dict) or not wallets:
        return None
    entry = wallets.get(symbol)
    if entry is not None:
        return entry
    want = str(symbol or "").upper()
    if not want:
        return None
    variants = {want, f"{want}USDT"}
    if want.endswith("USDT"):
        variants.add(want[:-4])
    for key, value in wallets.items():
        if str(key or "").upper() in variants:
            return value
    return None


def _capital_num(raw) -> float:
    """Finite float or ``0.0`` — ONE numeric reader for every positionRisk field."""
    try:
        value = float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _capital_position_wallet(entry) -> tuple[float, float]:
    """``(isolatedWallet, unRealizedProfit)`` of one positionRisk entry.

    Reads the INTERNAL shape built by ``executor.futures_position_holdings``
    (``isolated_wallet`` / ``unrealized``) AND a RAW ``/fapi/v2/positionRisk`` row
    (``isolatedWallet`` / ``unRealizedProfit`` — ``unrealizedProfit`` in the newer
    payloads). Both spellings are accepted so no layer can silently read ``0`` because it
    guessed the wrong field name, and a bare number keeps the legacy
    "isolatedWallet only" doubles working.
    """
    if not isinstance(entry, dict):
        return _capital_num(entry), 0.0
    wallet = entry.get("isolated_wallet")
    if wallet is None:
        wallet = entry.get("isolatedWallet")
    profit = entry.get("unrealized")
    if profit is None:
        profit = entry.get("unRealizedProfit")
    if profit is None:
        profit = entry.get("unrealizedProfit")
    return _capital_num(wallet), _capital_num(profit)


def capital_position_reserved(entry, required=None) -> float:
    """``reserved`` for ONE position row — THE definition, no layer may re-derive it.

    ``held = max(0, isolatedWallet + unRealizedProfit)`` is the money the exchange really
    holds (equity). A position in LOSS holds ``isolatedWallet + negative P/L`` — LESS than
    the wallet — so the wallet must cover MORE (wallet 160, uPnL −100 → the exchange holds
    60, the wallet still owes 260 of a 320 requirement, i.e. ``C = 200`` @ x20). Using
    ``isolatedWallet`` alone (160 → need 160) over-states the hold; using the configured
    volume under-states it.

    ``required`` (optional) applies the RESERVE cap (A4)::

        reserved = min(held, max(required, isolatedWallet))

    * **loss** → ``held`` (equity, below both the wallet and the requirement);
    * **funded at target** (wallet 160, uPnL 0, required 160) → ``160``;
    * **extra manual margin** (wallet 400, required 160) → ``400``: the exchange really
      holds 400 for this coin, so those 240 must NEVER be reported as free money (the old
      ``min(held, required)`` cap hid them and another agent's save then died on −2019 at
      order time). This is the ONLY way ``reserved`` can exceed ``required``;
    * **big profit** (wallet 160, uPnL +500, required 160) → ``160``: profit above the
      plan is not reserve.

    Without ``required`` the plain equity (``held``) is returned — that is what a caller
    that only wants "what the exchange holds" asks for.
    """
    wallet, profit = _capital_position_wallet(entry)
    held = max(0.0, wallet + profit)
    requirement = _capital_num(required)
    if requirement <= 0:
        return held
    return min(held, max(requirement, wallet))


def capital_preview_need(required, reserved) -> float:
    """``need = max(0, required − reserved)`` — THE arithmetic behind every text/number.

    Shared by ``capital_needs`` (the per-coin row), ``capital_save_plan`` (the
    ``/api/capital-preview`` payload and its sentence) and the save gate, so the drawer's
    red line is literally ``required − reserved`` of the numbers it prints, never a second
    formula and never the fee-buffered demand of another coin.
    """
    return max(0.0, _capital_num(required) - _capital_num(reserved))


def _capital_reserved_map(user_id: int, market: str, committed: set[str],
                          required_by_symbol: dict[str, float],
                          entry_margin_by_symbol: dict[str, float],
                          keys=None,
                          fully_reserved: set[str] | None = None,
                          filled_funded: set[str] | None = None,
                          partial_fill: set[str] | None = None,
                          funded_partial: set[str] | None = None,
                          released: set[str] | None = None) -> dict[str, float]:
    """Amount the exchange ACTUALLY HOLDS per symbol that has an order (never 0 by mistake).

    ``entry_margin_by_symbol`` is the REAL initial margin of that symbol's live entry
    order — ``notional / leverage = C``, the configured capital, at EVERY leverage. It
    is built by ``capital_needs`` from, in this order of trust:
      1. ``auto_scan_signals.entry_margin`` of the newest live committing plan (written
         at placement, refreshed on fill, zeroed when the plan ends);
      2. the STORED config's own capital (``miniapp_agent_settings.qty``) when the
         ledger value is absent/0 — the config that sized the resting order IS its
         initial margin;
      3. ``required / 1.8`` (``CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR``) when neither
         is readable. That divisor is exact only at x20 (``8 % × 20 = 1.6``) — it is a
         last resort so a live order is never reserved as 0 money, never the formula.
    It answers "how much is locked" for a PENDING entry (nothing filled), for a
    PARTIALLY filled one (filled margin + the still-locked remainder = the whole entry
    margin) and when positionRisk cannot be read.

    Futures GAP1: ``reserved = max(0, isolatedWallet + unRealizedProfit)``. A
    position in LOSS has equity = isolatedWallet + negative P/L → LOWER than the wallet, so the wallet must
    cover MORE; using isolatedWallet alone under-counts (wallet 100 loss 30 → exchange only
    holds 70 → need 90 more, not 60).

    ``fully_reserved`` = symbols the bot treats as holding the FULL ``required`` (plan
    ``user_controlled`` — L17): contribute0 and positionRisk need not be read.

    THE CAP (A4): ``reserved = min(held, max(required, isolatedWallet))`` — never
    ``min(held, required)``. Money the user put INTO the position above the requirement (a
    manual margin add, or a position sized before the exchange leverage was lowered) is real
    money the exchange holds: reporting only ``required`` hid the excess and the next
    save/order of ANOTHER agent was rejected by the exchange (−2019) after the gate had
    passed. ``reserved`` may therefore exceed ``required`` (need0), and
    ``reserved + need ≡ max(required, reserved)`` — with ``reserved + need = required``
    exactly whenever the exchange holds no more than the requirement. Profit above
    ``max(required, isolatedWallet)`` is still NOT reserve.

    The full futures truth table (``required = 180``, entry margin ``C = 100``):

    ===============================  =========================  =======
    ledger / positionRisk state      reserved                   need
    ===============================  =========================  =======
    no plan                          0                          160
    LIMIT, nothing executed          entry margin C = 100       60
    PARTIALLY filled                 max(equity, C) = 100       60
    FILLED, top-up not done          equity (= 100 at entry)    60
    FILLED + ``margin_funded=1``     equity, capped at the      0 at equity 160
                                     requirement as long as    50 at equity 110
                                     the wallet is ≤ required  (a LOSS reserves less)
    funded, wallet 400 (manual add)  400 (= the money held)     0   (A4 — was 160)
    funded, wallet 160 + uPnL +500   160 (= required)           0   (profit is not reserve)
    filled+funded, no positionRisk   required = 180             0
    ===============================  =========================  =======

    ``filled_funded`` = symbols whose newest live plan is FILLED and already topped
    up (``_capital_ledger_fill_states``). The ledger says the money is inside the
    position, so a plan whose positionRisk row is MISSING reserves ``required``
    (need0). When positionRisk DOES report the position, its equity is used as is
    (capped by ``max(required, isolatedWallet)``): a funded position at a loss holds less
    than the requirement, and the shortfall is exactly what the wallet must still hold
    (HOLE 2 — ``max(equity, required)`` used to hide it), while a hand-funded position
    holds MORE (A4).

    ``funded_partial`` = the subset of ``filled_funded`` whose ENTRY never fully filled
    (``_capital_ledger_fill_states`` third element). The position is smaller than the
    commitment, so equity cannot be compared with the whole ``required``: those keep
    ``reserved = required`` (need0), as before.

    ``partial_fill`` = symbols whose newest live plan is only PARTIALLY filled
    (``_capital_ledger_fill_states`` second element, ``executed_qty > 0`` and not fully
    filled, so ``margin_funded`` is still0 because the top-up only runs after a FULL fill).
    The exchange holds the filled part's margin AND still locks the remainder of the
    order → ``reserved = max(equity, entry margin)``. Reserving the filled half
    alone would report the locked remainder as free money.

    ``released`` = ``user_controlled`` symbols the caller is RE-EVALUATING right now
    (enable / save / preflight own-need). Their plan is no longer bot-managed (L17), but the
    order/position is still live and holds real money: the reserve is that live hold
    (the position's equity, capped like every other row), not the new ``required`` — reading
    the config being evaluated as "already held" reported a re-enabled agent with a bigger
    size as "fully funded, 0 needed" while the old position only held its own equity (HOLE 10).

    A funded plan whose coin the positionRisk payload does NOT contain while the payload does
    contain OTHER coins is a **closed position** (manual close, liquidation, withdrawn margin),
    not a ticker mismatch: the read worked and the exchange holds nothing → ``reserved = 0``
    (HOLE 3). An EMPTY/unreadable payload keeps ``required`` — the documented ticker-mismatch
    case (``test_filled_and_funded_position_without_position_risk_row_contributes_nothing``).
    """
    reserved: dict[str, float] = {}
    if not committed:
        return reserved
    fully = set(fully_reserved or ())
    for sym in committed & fully:
        reserved[sym] = max(0.0, required_by_symbol.get(sym, 0.0))
    pending: set[str] = committed - fully
    if not pending:
        return reserved
    if str(market).lower() != "futures":
        for sym in pending:
            locked = _spot_open_order_locked(user_id, sym)
            # The locked quote part is unreadable → fall back to required (conservative).
            reserved[sym] = locked if locked and locked > 0 else required_by_symbol.get(sym, 0.0)
        return reserved
    funded = set(filled_funded or ())
    partial = set(partial_fill or ())
    funded_partial = set(funded_partial or ())
    released = set(released or ())
    wallets: dict | None = None
    try:
        from execution import executor
        if not keys:
            # Callers that only need the total must not explode when the
            # encryption key / API keys are unavailable (tests, fresh install):
            # fall back to the conservative entry margin below instead.
            try:
                from credentials.key_store import get_api_keys
                keys = get_api_keys(user_id)
            except Exception:  # noqa: BLE001 - fallback is the safe direction
                keys = None
        if keys:
            wallets = executor.futures_isolated_wallets(keys)
    except Exception as exc:  # noqa: BLE001 - fallback below, never free money
        print(f"[CAPITAL] reserved fallback (positionRisk: "
              f"{type(exc).__name__}: {str(exc)[:120]})", flush=True)
        wallets = None

    # Did the positionRisk read really answer? A non-empty payload proves the read worked and
    # lists what the account holds; an empty/failed one cannot tell "no position" from
    # "the coin is spelled differently" (documented ticker mismatch).
    payload_readable = isinstance(wallets, dict) and bool(wallets)

    for sym in pending:
        entry = _capital_position_entry(wallets, sym)
        amount = 0.0
        has_position = False
        # The MARGIN the user actually deposited into this position (never the P/L). It is what
        # lifts the A4 cap: money put in above the requirement is still money the exchange
        # holds, while profit above it is not.
        wallet, _profit = _capital_position_wallet(entry)
        if isinstance(entry, dict):
            # Wallet + unrealised P/L = the REAL equity the exchange still holds for the
            # position: `max(0, isolatedWallet + unRealizedProfit)`, computed by the ONE
            # shared definition (`capital_position_reserved`) so no layer can disagree.
            amount = capital_position_reserved(entry)
            has_position = bool(entry.get("has_position"))
        else:
            # Bare numeric value (old callers/tests return only isolatedWallet).
            amount = capital_position_reserved(entry)
        required = required_by_symbol.get(sym, 0.0)
        entry_margin = entry_margin_by_symbol.get(sym, 0.0)
        # HOLE 3 / HOLE 10: the exchange answered and says there is NO position for this coin
        # (an explicit row without a position, or a payload that lists other coins only) →
        # the money came back, so nothing is reserved and the whole requirement is needed again.
        vanished = (not has_position and amount <= 0
                    and (isinstance(entry, dict) or payload_readable))
        if amount <= 0 and not has_position:
            if vanished and (sym in funded or sym in released):
                _capital_warn_once(
                    ("vanished", int(user_id), str(market).lower(), sym),
                    f"[CAPITAL] {sym}: vị thế đã đóng (positionRisk không còn) nhưng plan vẫn "
                    "đánh dấu margin_funded -> tính lại toàn bộ vốn cần",
                )
                reserved[sym] = 0.0
                continue
            # No position, no equity: either positionRisk is unreadable/empty or the
            # entry has not filled yet.
            #   - FILLED + top-up done → the reserve is INSIDE the position → reserved
            #     = required (need0). Reading this as the entry margin is what blocked
            #     another agent's save while ToTo's BTC was filled AND funded.
            #   - An order the bot no longer manages (``user_controlled``) is still live on the
            #     exchange and holds real money → keep the whole requirement reserved (L17).
            #   - PENDING LIMIT (or top-up failed/unknown) → the entry margin is locked
            #     and the reserve is still in the wallet → the REAL entry margin (C).
            amount = required if (sym in funded or sym in released) else entry_margin
            wallet = 0.0
        elif sym in funded:
            if sym in funded_partial:
                # The entry never fully filled and the user funded the partial position
                # by hand: the position is smaller than the commitment, so its equity
                # under-reports the requirement → keep the whole requirement reserved.
                amount = required
                wallet = 0.0
            # Otherwise keep the EQUITY: a funded position at a LOSS holds less than its
            # requirement, and that shortfall is exactly the wallet's job (HOLE 2).
        elif sym in released:
            # A ``user_controlled`` position being re-enabled: the live hold is its equity,
            # never the requirement of the config being evaluated (HOLE 10).
            pass
        elif sym in partial:
            # PARTIALLY filled and NOT funded: the top-up only runs after a FULL fill,
            # so `margin_funded` is0 and the exchange holds the filled part's margin
            # PLUS the margin the unfilled remainder of the order still locks
            # (= the whole entry margin). Never reserve just the filled half.
            amount = max(amount, entry_margin)

        # A4: the money REALLY held — `min(held, max(required, isolatedWallet))`. The cap is
        # the requirement OR the margin actually deposited, whichever is bigger, so hand-added
        # margin (400 held for a 160 requirement) is never reported as free money, while
        # profit above that is not reserve (`capital_position_reserved`).
        cap = max(required, wallet) if required > 0 else amount
        reserved[sym] = max(0.0, min(amount, cap))
    return reserved




def _agents_allowed_by_admin(market: str) -> list[str] | None:
    """Agent names still within the admin quota (``get_agent_count``); None = cannot be read."""
    try:
        from api.server import AGENT_DEFAULTS
    except Exception:  # noqa: BLE001 - no roster means "do not filter"
        return None
    roster = [str(name) for name, _symbol in AGENT_DEFAULTS.get(str(market).lower(), ())]
    if not roster:
        return None
    return roster[:get_agent_count()]




def _session_capital_symbols(user_id: int, market: str, symbols,
                             keep=None) -> list[str]:
    """Symbols in a session list that may be added to the total capital (D8/M18).

    A session is just a chosen list — it does NOT shrink by itself when the user disables an agent
    or when the admin lowers ``agent_count`` (configs of agents over quota get reset).
    Adding those symbols too = OVER-counting → wrongly blocking an agent that actually fits the wallet.
    Here we drop symbols whose owning agent is over quota; symbols without an owner
    are kept as is (``capital_needs`` already returned them as ``invalid`` and does not add them).

    ``keep`` = symbols the caller must retain regardless of the quota filter (the coin being
    saved, plus an old coin that still has money committed on the exchange).
    """
    market = str(market or "futures").lower()
    kept_always = {str(raw or "").strip().upper() for raw in (keep or ()) if str(raw or "").strip()}
    wanted: list[str] = []
    for raw in symbols or []:
        sym = str(raw or "").strip().upper()
        if sym and sym not in wanted:
            wanted.append(sym)
    if not wanted:
        return []
    try:
        configs = get_miniapp_agent_configs(user_id, market) or {}
    except Exception:  # noqa: BLE001 - cannot tell, keep the old behaviour
        return wanted
    if not configs:
        return wanted
    allowed = _agents_allowed_by_admin(market)
    if allowed is None:
        return wanted
    owners: dict[str, list[str]] = {}
    for name, agent_cfg in configs.items():
        sym = str((agent_cfg or {}).get("symbol") or "").upper()
        if sym:
            owners.setdefault(sym, []).append(str(name))
    kept: list[str] = []
    for sym in wanted:
        sym_owners = owners.get(sym) or []
        if sym in kept_always:
            kept.append(sym)
            continue
        if sym_owners and not any(name in allowed for name in sym_owners):
            print(f"[CAPITAL] skip {sym}: agent {','.join(sorted(sym_owners))} ngoài "
                  f"hạn mức agent_count={len(allowed)} -> không tính vào tổng",
                  flush=True)
            continue
        kept.append(sym)
    return kept




def _capital_to_cent(value) -> float:
    """Round a USDT amount UP to :data:`CAPITAL_DISPLAY_QUANTUM` (0.01) — the printed grid.

    Every per-coin ``need`` goes through this before it is printed or summed, so
    ``sum(parts.need) == total`` holds EXACTLY on the wire (A9/A11) and no displayed fragment
    can contradict the amount the save gate compares. Rounding UP (never down) keeps the
    demand fail-closed: the wallet is asked for at least the fee-buffered amount.
    """
    amount = _capital_num(value)
    if amount <= 0:
        return 0.0
    quantum = CAPITAL_DISPLAY_QUANTUM
    return round(math.ceil(round(amount / quantum, 9)) * quantum, 10)


def _capital_amount_text(value) -> str:
    """``60.06`` / ``160`` / ``390.39`` — the ONE way an amount is printed (no exponent)."""
    amount = _capital_to_cent(value)
    text = f"{amount:.2f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _capital_part_text(symbol: str, need: float) -> str:
    """Display fragment of one symbol: ``"BTCUSDT=40.04"`` / ``"BTCUSDT=đã có lệnh"``.

    The ONE formatter: the save rejection message, the preview endpoint and the
    Mini App drawer text all quote these fragments, so they can never disagree. The amount
    carries its CENTS (``_capital_amount_text``) because the total is the sum of exactly these
    values — printing a rounded "40" next to a total of 40.04 is the "three different numbers"
    family this formatter closes (A9/A11).
    """
    return f"{symbol}=đã có lệnh" if need <= 0 else f"{symbol}={_capital_amount_text(need)}"


def capital_short_message(total: float, parts, advice: bool = False) -> str:
    """The server's "wallet does not cover it" sentence, built from a ``capital_needs`` result.

    Shared by the save gate (`api.server._save_agent_settings`) and the preview endpoint
    (`GET /api/capital-preview`) so the red text the owner reads in the Config Drawer is the
    SAME sentence the save would reject with — never a client-side re-derivation.

    The total is printed by ``_capital_amount_text`` (the same formatter/producer as every
    fragment in ``parts``), so ``sum(parts)`` and the headline can never disagree by a cent.
    """
    text = (f"Tổng vốn cần {_capital_amount_text(total)} USDT "
            f"({', '.join(str(part) for part in (parts or []))}) — ví hiện tại không đủ.")
    if advice:
        text += " Giảm cấu hình agent này hoặc tắt agent khác trước khi lưu."
    return text


def capital_needs(user_id: int, market: str, symbols,
                  overrides: dict | None = None,
                  keys=None,
                  always_count=None,
                  detail: dict | None = None) -> tuple[float, list[str], list[str]]:
    """Capital ACTUALLY required in the wallet for ``symbols`` — one formula for every layer.

    ``need(symbol) = max(0, required_balance_usdt(qty, leverage, market) − reserved)``

    ``reserved`` is the amount the exchange CURRENTLY holds for that symbol, ``0`` when the symbol has no
    order/position:
      - No plan at all → ``0``.
      - Futures: read /fapi/v2/positionRisk ONCE (no symbol filter) and take
        ``max(0, isolatedWallet + unRealizedProfit)`` — a position in LOSS must be
        counted by equity, not by wallet; equity 0/missing but the symbol HAS a live
        order yet no position → reserve the REAL entry margin (``notional / leverage =
        C``, read from ``auto_scan_signals.entry_margin`` / the stored capital, never
        the ``required / 1.8`` approximation) so a PENDING order is not counted as0.
      - FILLED + margin top-up already done (the ledger says so, see
        ``_capital_ledger_fill_states``) → ``reserved = required`` (need0) when
        positionRisk cannot see the coin, else the position's equity capped by
        ``max(required, isolatedWallet)``: a funded position at a LOSS holds less than its
        requirement, and that shortfall (``required − equity``) is exactly what the wallet must
        still hold (HOLE 2); a position holding extra margin by hand keeps ALL of it
        (``reserved`` may exceed ``required``, need0 — A4).
      - PARTIALLY filled (``executed_qty > 0`` but the entry never reached "fully filled",
        ``_capital_ledger_fill_states``) → ``reserved = max(equity, entry margin)``
        (need 60 on a 160 requirement): the top-up only runs after a FULL fill, so
        ``margin_funded`` is still0 and the exchange holds the filled part's margin
        **plus** the margin the unfilled remainder of the order still locks. A partial
        fill is never treated as fully funded unless ``margin_funded=1`` (and then only
        the reserve, not the equity, is used — the position is smaller than the commit).
      - Spot: the quote part locked by an open order (``_spot_open_order_locked``); not
        readable → fall back to ``required`` (conservative).
      - positionRisk read fails → every symbol with an order that is NOT filled+funded
        reserves its entry margin (never0) and log once
        ``[CAPITAL] reserved fallback …``.
      - A FILLED + funded plan whose position the exchange no longer has (readable payload,
        no row for the coin) reserves0 and the whole requirement is needed again (HOLE 3).
      - Plan ``user_controlled`` (the user disabled the agent) → still counted as committed at
        ``reserved = required`` (contributes0), because the bot never adds funds to it — unless
        the caller is re-evaluating that very coin (``always_count``), in which case the live
        hold is reserved instead of the new requirement (HOLE 10).
      - A coin configured by TWO agents is never dropped as ``invalid`` and never contributes0:
        the owners' shared size is used, or the biggest one when they disagree (HOLE 5).

    THE INVARIANT (``specifications/UD/capital_invariant.md``), for every symbol::

        held     = max(0, isolatedWallet + unRealizedProfit)
        reserved = min(held, max(required, isolatedWallet))     # == min(held, required)
                                                                #    whenever wallet ≤ required
        need_raw = max(0, required − reserved)

    so ``min(held, required) ≤ reserved ≤ held`` (the reserve never claims money that is not
    there, and never hides money that is), ``reserved + need_raw = required`` exactly while
    the exchange holds no more than the requirement, and ``need_raw = 0`` as soon as
    ``held ≥ required``. ``reserved`` may exceed ``required`` ONLY by margin the user really
    deposited (A4); that excess is not ``need`` and is never handed to another agent.

    Every per-coin ``need`` is the R3 wallet demand (fee buffer, rounded UP to the quote
    step) rounded UP to the printed grid (``_capital_to_cent``), and ``total`` is the plain
    sum of those printed values — ``sum(parts) == total`` to the cent (A9/A11).

    ``overrides`` = ``{symbol: (qty, leverage)}`` for the agent being scored with the
    NEW config (not written to the DB yet); the remaining symbols read the saved config.

    ``always_count`` = symbols the caller is explicitly evaluating (the agent it is enabling /
    saving). They are counted even when that agent is off at this instant — enabling it IS the
    question being answered — and they keep the ledger credit of their live order. Every OTHER
    symbol whose owning agent is disabled right now is dropped from the total
    (``_disabled_agent_symbols``): a plan placed while the agent was ON keeps its
    ``intent_status`` after the user switches that agent OFF, so without this filter MiMi's
    30 USDT XAUTUSDT save was rejected on a 33 USDT Spot wallet as "40" because KiKi's
    disabled 10 USDT ETH plan was still summed in.

    Returns ``(total, parts, invalid_symbols)``: ``parts`` are the Vietnamese fragments for the
    message ("BTCUSDT=40.04"), ``invalid_symbols`` are symbols REMOVED from the total because
    qty<=0 / the config is unreadable (the caller reports an error, never silently).

    ``detail`` (optional out-param): when a dict is passed it is filled with
    ``{SYMBOL: {"required", "reserved", "need"}}`` for every VALID symbol, in the same order as
    ``parts``. That is what the Mini App drawer and ``/api/capital-preview`` need to show
    "which coin contributes what" — they read these numbers instead of re-deriving the
    formula client-side (the client used to subtract its own ``agent.volume`` estimate and
    under-state the shortfall of a position at a LOSS). The three values are the printed ones
    (rounded to the cent), so ``_capital_scope_totals(detail)`` sums them back to ``total``.
    Passing no dict keeps the exact old behaviour and cost.
    """
    market = str(market or "futures").lower()
    wanted: list[str] = []
    for raw in symbols or []:
        sym = str(raw or "").strip().upper()
        if sym and sym not in wanted:
            wanted.append(sym)
    overrides = overrides or {}
    if not wanted:
        return 0.0, [], []

    from execution import executor

    always = {str(raw or "").strip().upper()
              for raw in (always_count or ()) if str(raw or "").strip()}
    disabled = _disabled_agent_symbols(user_id, market)
    if disabled:
        dropped = [sym for sym in wanted if sym in disabled and sym not in always]
        if dropped:
            _capital_warn_once(
                ("skip", int(user_id), market, tuple(sorted(dropped))),
                f"[CAPITAL] skip {','.join(dropped)}: agent đang TẮT -> không tính vào tổng",
            )
            wanted = [sym for sym in wanted if sym not in disabled or sym in always]
            if not wanted:
                return 0.0, [], []

    committed = _symbols_with_live_order(user_id, market, keep=always, disabled=disabled)
    user_controlled = _symbols_user_controlled(user_id, market, keep=always,
                                               disabled=disabled)
    # HOLE 10: a ``user_controlled`` plan normally holds the whole requirement (the bot stopped
    # sizing it). When the caller is RE-EVALUATING that very coin (enable / save / preflight
    # own-need pass it in ``always_count``), the release is about to be lifted: the old order is
    # still live and only holds its own equity, so it must reserve the live hold instead of the
    # requirement of the NEW config (which read a re-enable with a bigger size as "fully funded").
    released = (user_controlled - committed) & always
    # One ledger read feeds the non-pending rows of the reserved table (futures only:
    # Spot has no isolated margin and therefore no top-up flag).
    filled_funded: set[str] = set()
    partial_fill: set[str] = set()
    funded_partial: set[str] = set()
    entry_margins: dict[str, float] = {}
    if market == "futures":
        filled_funded, partial_fill, funded_partial = _capital_ledger_fill_states(
            user_id, market)
        # The REAL initial margin of each coin's live entry order (C at every leverage),
        # persisted on the ledger row at placement. This — not `required / 1.8`, which is
        # only exact at x20 — is what the exchange locks for a pending/partial order.
        entry_margins = _capital_ledger_entry_margins(user_id, market)
    required_by_symbol: dict[str, float] = {}
    entry_margin_by_symbol: dict[str, float] = {}
    invalid: list[str] = []
    for sym in wanted:
        stored_qty, stored_lev = _capital_stored_cfg(user_id, market, sym)
        stored_required = executor.required_balance_usdt(stored_qty, stored_lev, market) \
            if stored_qty > 0 else 0.0
        override = overrides.get(sym)
        if override is not None:
            qty = _capital_parse_qty(override[0])
            leverage = _capital_leverage(override[1], market, sym)
        else:
            qty, leverage = stored_qty, stored_lev
        required = executor.required_balance_usdt(qty, leverage, market) if qty > 0 else 0.0
        if required <= 0:
            invalid.append(sym)
            continue
        required_by_symbol[sym] = required
        # Entry margin = what the live entry order really locks for THIS coin.
        # 1) the ledger value written at placement (authoritative, notional / leverage);
        # 2) else the STORED config's own capital — that config sized the resting order,
        #    and `miniapp_agent_settings.qty` IS the margin (Spot: the whole quote);
        # 3) else the last-resort divisor, so a live order is never reserved as 0 money.
        entry_margin = entry_margins.get(sym, 0.0)
        if entry_margin <= 0:
            entry_margin = stored_qty if market == "futures" else stored_required
        if entry_margin <= 0:
            base_required = stored_required or required
            entry_margin = (base_required if market != "futures" else
                            base_required / CAPITAL_ENTRY_MARGIN_LAST_RESORT_DIVISOR)
        entry_margin_by_symbol[sym] = entry_margin

    reserved = _capital_reserved_map(
        user_id, market, (committed | user_controlled) & set(required_by_symbol),
        required_by_symbol, entry_margin_by_symbol, keys=keys,
        # L17: a ``user_controlled`` plan (the bot no longer tracks it) counts as holding
        # the FULL required → contributes0, never added again. EXCEPT the coins being
        # re-evaluated right now (``released``): those reserve the live hold (HOLE 10).
        fully_reserved=(user_controlled - committed) - released,
        released=released,
        # FILLED + top-up done (money is inside the position): the reserve is the FULL
        # required when positionRisk cannot see the coin, and `min(equity, required)`
        # when it can — a funded position at a LOSS reserves its lower equity (HOLE 2).
        filled_funded=filled_funded,
        # PARTIALLY filled and not funded: the exchange holds the filled part's margin
        # PLUS the still-locked remainder of the order → never reserve only the half
        # (`max(equity, entry margin)`).
        partial_fill=partial_fill,
        # PARTIALLY filled but topped up by hand: the position is smaller than the
        # commitment, so the reserve stays `required` (never the under-reported equity).
        funded_partial=funded_partial,
    )

    total = 0.0
    parts: list[str] = []
    for sym in wanted:
        required = required_by_symbol.get(sym)
        if required is None:
            continue
        reserved_for_symbol = reserved.get(sym, 0.0)
        # THE arithmetic: `need = max(0, required − reserved)` — one shared helper
        # (`capital_preview_need`), so the number the drawer prints, the number the save gate
        # compares and the sentence they both quote are literally the same subtraction.
        need = capital_preview_need(required, reserved_for_symbol)
        if need > 0:
            # R3: the part the wallet must still hold carries the TAKER fee of the entry it
            # funds and is rounded UP to the symbol's quote step. Money the exchange already
            # holds is not charged twice (`need == 0` stays 0), and the fee/step are read once
            # per account/symbol (`executor.required_with_fee`), so every gate downstream
            # (enable, save, preflight, card) asks the wallet for this same number.
            # …then rounded UP again to the PRINTED grid, so the sum of the fragments IS the
            # total (A9/A11) instead of a number only the server can see.
            need = _capital_to_cent(
                executor.required_with_fee(user_id, market, sym, need, keys=keys))
        total += need
        parts.append(_capital_part_text(sym, need))
        if detail is not None:
            detail[sym] = {
                # Requirement / hold are VALUATIONS: rounded to the cent, never rounded up
                # (`required = qty × max(1, L × 9 %)` is exact — only float noise is trimmed).
                "required": round(required, 2),
                # The REAL hold: `reserved` may exceed `required` when the position carries
                # margin the user added by hand (A4) — never clamped back down here, or the
                # printed rows would disagree with the map the gate uses.
                "reserved": round(max(0.0, reserved_for_symbol), 2),
                # The DEMAND is rounded UP to the printed grid (fail-closed) so that
                # `sum(parts.need) == total` is exact.
                "need": need,
            }
    return round(total, 10), parts, invalid


def _capital_detail_rows(detail: dict | None) -> list[dict]:
    """JSON-safe per-coin rows for one ``capital_needs(detail=…)`` map (display order kept)."""
    rows: list[dict] = []
    for sym, row in (detail or {}).items():
        need = float((row or {}).get("need") or 0.0)
        rows.append({
            "symbol": str(sym),
            "required": round(float((row or {}).get("required") or 0.0), 2),
            "reserved": round(float((row or {}).get("reserved") or 0.0), 2),
            "need": round(need, 2),
            "text": _capital_part_text(str(sym), need),
        })
    return rows


def _capital_scope_totals(detail: dict | None) -> tuple[float, float, float]:
    """``(required, reserved, need)`` of ONE detail map — the additive SCOPE triple (A9).

    The three numbers are produced from the same per-coin rows the drawer prints, so
    ``Σ parts.required == required``, ``Σ parts.reserved == reserved`` and
    ``Σ parts.need == need`` hold exactly (every row already sits on the printed cent grid).
    """
    required = 0.0
    reserved = 0.0
    need = 0.0
    for row in (detail or {}).values():
        required += float((row or {}).get("required") or 0.0)
        reserved += float((row or {}).get("reserved") or 0.0)
        need += float((row or {}).get("need") or 0.0)
    return round(required, 2), round(reserved, 2), round(need, 2)


def _capital_agent_symbol(user_id: int, market: str, agent: str) -> str:
    """The coin CURRENTLY stored for ``agent`` — the config its live order was sized with."""
    name = str(agent or "").strip()
    if not name:
        return ""
    try:
        configs = get_miniapp_agent_configs(user_id, market) or {}
    except Exception as exc:  # noqa: BLE001 - an unknown old coin only skips layer 1's tail
        print(f"[CAPITAL] agent config read failed agent={name} "
              f"error={type(exc).__name__}", flush=True)
        return ""
    return str((configs.get(name) or {}).get("symbol") or "").strip().upper()


def _capital_symbol_owned_by_another(user_id: int, market: str, symbol: str,
                                    agent: str) -> bool:
    """True when a DIFFERENT agent's config still targets ``symbol``.

    Used when an agent changes coin: the old coin leaves the scope with the agent, but not if
    another agent in the same tab still trades it — then its requirement is genuinely owed.
    Unreadable configs answer ``True`` (fail-closed: keep counting rather than under-fund).
    """
    sym = str(symbol or "").strip().upper()
    name = str(agent or "").strip()
    if not sym:
        return False
    try:
        configs = get_miniapp_agent_configs(user_id, market) or {}
    except Exception:  # noqa: BLE001 — unknown ownership must not drop a real requirement
        return True
    for other_name, cfg in configs.items():
        if str(other_name) == name:
            continue
        if str((cfg or {}).get("symbol") or "").strip().upper() == sym:
            return True
    return False


def _capital_invalid_config_message(agent: str, symbol: str) -> str:
    """The ONE sentence for a config the capital layer cannot score (qty unreadable)."""
    name = f"{agent}/{symbol}" if agent else str(symbol or "")
    return f"Cấu hình {name} không hợp lệ — kiểm tra lại Khối lượng."


def _capital_symbol_still_held(user_id: int, market: str, symbol: str) -> bool:
    """True when the exchange still holds a LIVE order/position for ``symbol``.

    Used when an agent's coin is CHANGED: the old coin stops being the agent's commitment, but
    money already committed on it (a resting entry, a filled position) still has to be covered —
    so it stays in the capital scope until it is flat. An unreadable exchange returns ``True``
    (fail-closed: keep counting money that may still be held).
    """
    sym = str(symbol or "").strip().upper()
    if not sym:
        return False
    # Read the LEDGER directly, bypassing the enabled-agent filter of
    # `_symbols_with_live_order`: on a coin change the old coin's plan is still live on the
    # exchange while its agent config already points elsewhere, so that filter would drop it and
    # the money would silently disappear from the requirement.
    live = set(_CAPITAL_COMMITTED_INTENT_STATUSES)
    try:
        init_auto_scan_db()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT 1 FROM auto_scan_signals "
                "WHERE user_id=? AND mode=? AND UPPER(symbol)=? "
                "AND LOWER(COALESCE(intent_status,'')) IN "
                f"({','.join('?' for _ in live)}) "
                f"{_CAPITAL_NOT_CLOSING_SQL} LIMIT 1",
                (int(user_id), str(market), sym, *sorted(live)),
            ).fetchall()
    except Exception:  # noqa: BLE001 — unreadable ledger → keep it in scope
        return True
    return bool(rows)


def capital_save_plan(user_id: int, market: str, agent: str, symbol: str, qty,
                      leverage=0, old_symbol: str = "", keys=None) -> dict:
    """The ONE authoritative capital triple the save gate and the preview both use (A9-A18).

    This is the single source of truth behind
      * `api.server._save_agent_settings` (the config-save gate), and
      * `GET /api/capital-preview` (the Config Drawer's realtime "còn thiếu X" text).

    Both call THIS function, so the drawer cannot show an affordable configuration that the
    save then rejects. The client used to subtract its own estimate of the money the exchange
    holds (``agent.volume`` on Futures, ``locked / 2`` on Spot). With the position at a LOSS the
    exchange holds ``equity = isolatedWallet + unRealizedProfit`` — LESS than the configured
    volume — so that estimate over-stated the reserve and under-stated the shortfall: the owner
    saw "cần thêm 180" (280 − 100) when the real number was ``280 − equity``.

    ``symbol`` is the CANDIDATE coin (already resolved to its exchange spelling), ``qty`` /
    ``leverage`` the CANDIDATE config (not written to the DB), ``old_symbol`` the coin the agent
    holds right now.

    ONE SCOPE, ONE TRIPLE (A9/A10/A11/A14/A18). The gate used to check two scopes separately —
    the agent on its own (candidate coin + the coin it holds now) and the whole tab — and each
    published its own number (``own`` could exceed the tab total once the old coin was no longer
    in the session, a per-coin ``shortfall`` sat next to a fee-buffered tab ``need``, and the
    rounded ``parts`` disagreed with both). This function now scores the UNION of the two
    scopes ONCE and reports exactly that:

      * ``required`` — Σ requirement of every coin in the scope,
      * ``reserved`` — Σ money the exchange already holds for those coins,
      * ``need``     — Σ wallet demand (fee + quote-step buffered, printed grid) = the SINGLE
        amount the save gate compares against the wallet.

    The triple is ADDITIVE over the scope: ``required / reserved / need`` are the plain sums of
    the ``parts`` rows below, so ``sum(parts.need) == need`` to the cent and the sentence can
    never quote a number the gate does not use.

    ``required`` / ``reserved`` / ``need`` are ``None`` — never ``0`` — when the CANDIDATE coin
    cannot be scored: an unknown requirement must not read as "Tổng vốn yêu cầu 0.00 / đã có
    lệnh" (A14). ``blocked`` / ``reason`` then carry the invalid sentence.

    Also returned: ``parts`` (per-coin ``{symbol, required, reserved, need, text}`` rows in
    scope order), ``texts`` (their Vietnamese fragments), ``scope`` (the coins really summed),
    ``invalid`` (coins the scope could not score) and ``enabled`` (whether the agent is ticked in
    the tab right now — the scope is the union either way, because the save has to cover both).
    """
    market = str(market or "futures").lower()
    symbol = str(symbol or "").strip().upper()
    agent = str(agent or "").strip()
    old_symbol = str(old_symbol or "").strip().upper() or _capital_agent_symbol(
        user_id, market, agent)
    qty_value = _capital_parse_qty(qty)
    lev = _capital_leverage(leverage, market, symbol)

    # ── Layer 1: the agent on its own ────────────────────────────────────────────────────
    # When the coin CHANGES the old coin is no longer this agent's commitment: the config no
    # longer targets it, so its requirement must not follow the agent (that is what made a
    # 10 USDT BTC → 10 USDT XAUT edit read as "cần 20 USDT"). It stays in scope ONLY while the
    # exchange still holds a LIVE order/position for it — that money is real and still has to
    # be funded/covered; once it is flat, nothing is owed.
    owned = [symbol] if symbol else []
    if old_symbol and old_symbol != symbol and _capital_symbol_still_held(
            user_id, market, old_symbol):
        owned.append(old_symbol)

    # ── Layer 2: the whole tab (every ticked agent's coin) ────────────────────────────────
    try:
        session = get_auto_scan_market_settings(user_id, market) or {}
    except Exception as exc:  # noqa: BLE001 - layer 1 is still a valid answer
        print(f"[CAPITAL] session read failed market={market} "
              f"error={type(exc).__name__}", flush=True)
        session = {}
    selected = [s.strip().upper()
                for s in str(session.get("symbol") or "").split(",") if s.strip()]
    # ∪ — the gate must cover BOTH layers at the same time, so they are one scope now.
    #
    # THE OLD COIN MUST LEAVE THE SCOPE WHEN THE AGENT IS MOVED OFF IT. The session list is only
    # rewritten AFTER this gate runs (`api.server._save_agent_settings` saves the config first,
    # then merges the session), so at gate time `selected` still advertises the OLD coin. Adding it
    # back made a simple "ToTo: BTC → BUSDT" edit demand the capital of BOTH coins
    # (BTCUSDT=180.18 + BUSDT=180.18 = 360.36) for one agent. The old coin stays in scope only
    # when money is really still committed to it:
    #   * a LIVE order/position for that coin (any agent), or
    #   * another agent's config still targets it.
    dropped_old: list[str] = []
    if old_symbol and old_symbol != symbol:
        still_held = _capital_symbol_still_held(user_id, market, old_symbol)
        claimed_by_other = _capital_symbol_owned_by_another(user_id, market, old_symbol, agent)
        if not still_held and not claimed_by_other:
            dropped_old.append(old_symbol)
    else:
        # Same coin: nothing to drop (the agent keeps its own requirement).
        pass
    session_symbols = [sym for sym in selected if sym not in dropped_old]
    # ``owned`` is re-added AFTER the enabled-agent filter of `_session_capital_symbols`: the old
    # coin's plan now belongs to an agent whose config points elsewhere, so the filter would drop
    # it even though the exchange still holds real money on it. `owned` is limited above to the
    # candidate plus an old coin that is provably still held, so re-adding it is money-safe.
    scope = _session_capital_symbols(user_id, market, list(session_symbols) + list(owned), keep=owned)
    for sym in owned:
        if sym not in scope:
            scope.append(sym)
    me_enabled = bool(old_symbol and old_symbol in selected) or symbol in selected

    # ── ONE read for the WHOLE scope: the number the gate compares is this one ────────────
    detail: dict = {}
    _total, parts, invalid = capital_needs(
        user_id, market, scope or owned, {symbol: (qty_value, lev)}, keys=keys,
        always_count=owned, detail=detail)
    required, reserved, need = _capital_scope_totals(detail)
    invalid = list(invalid or [])

    value = {
        "agent": agent,
        "market": market,
        "symbol": symbol,
        "old_symbol": old_symbol,
        "qty": qty_value,
        "leverage": lev,
        "enabled": me_enabled,
        "required": required,
        "reserved": reserved,
        "need": need,
        "parts": _capital_detail_rows(detail),
        "texts": list(parts),
        "scope": [str(sym) for sym in detail],
        "invalid": invalid,
        "message": capital_short_message(need, parts),
        "blocked": False,
        "reason": "",
    }
    if symbol and symbol not in detail:
        # The CANDIDATE cannot be scored (unreadable qty / no config): there is NO requirement
        # to show, so every amount is null — never 0, which the drawer painted as "Tổng vốn
        # yêu cầu 0.00 / đã có lệnh" (A14/A18).
        reason = _capital_invalid_config_message(agent, symbol)
        value.update({
            "required": None,
            "reserved": None,
            "need": None,
            "parts": [],
            "texts": [],
            "message": reason,
            "blocked": True,
            "reason": reason,
        })
    return value




_SPOT_TERMINAL_INTENTS = {"protected", "closed", "canceled",
                          "expired", "failed", "user_controlled"}
