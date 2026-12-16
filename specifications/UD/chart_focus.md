# UD — Focused agent / chart focus

**AD refs**: [fe_trading_dashboard](../AD/fe_trading_dashboard.md), [api_server](../AD/api_server.md),
[api_readers](../AD/api_readers.md)

## Purpose
Only one card is "focused" at a time. Focus decides (a) which extra Binance reads are paid on the
3-second poll and (b) which card/avatar tab the slider centres. This keeps the poll cheap on a
phone while the visible card still shows a live mark price and uPnL.

## Frontend side
* `AgentSlider({ agents, market, onEdit, maxAgents, onFocusChange })` —
  `miniapp/src/components/futures/AgentSlider.tsx`:
  * Uses Embla Carousel (`api.selectedScrollSnap()`) to track the active card index and invokes
    `onFocusChange(agent)`.
  * Keeps the active avatar button centred inside the top `role="tablist"` strip via
    `el.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" })`.
* `TradingDashboard` stores `focusName` and polls
  `GET /api/agent-status?market=…&focus=<focusName>` every 3 s whenever `focusName` is non-empty and
  `!document.hidden`.

## Backend side
`_safe_agent_status(user_id, market, focus)` in `api/server.py`:
```
for each agent row:
    focused = (focus == "") or (row.name == focus)
    if not row.has_plan:
        row.mark_price = None
    elif focused:
        row.mark_price = _remember_last_price(user_id, market, symbol, _read_last_price(market, symbol))
    else:
        row.mark_price = _last_known_price(user_id, market, symbol)
```
`_read_agent_plans(..., pnl_only=focus or None)` limits the live `positionRisk` uPnL read to the
focused agent.

## Invariants
1. Focus never changes the **state** of a card — only live mark-price / uPnL enrichment.
2. Non-focused cards reuse `_last_known_price` (`None` only when never priced) without extra
   Binance calls.
3. At most one Binance ticker call and one `positionRisk` uPnL call per 3 s status poll.

## Tests
`miniapp/src/test/agent-slider.test.tsx`, `miniapp/src/test/agent-card.test.tsx`,
`tests/test_agent_mark_price_cache.py`, `tests/test_pnl_enrichment_resilience.py`.
