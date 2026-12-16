# AD — `TradingDashboard.tsx` (+ `PortfolioCard.tsx`, `AgentSlider.tsx`, `AgentSelectSheet.tsx`)

## Purpose
The Futures (`/`) and Spot (`/spot`) trading dashboard: displays the wallet/today-PnL summary card,
the horizontal agent carousel with top avatar strip, the active/paused agent selection sheet, and
the per-agent `ConfigDrawer`.

## Public API / entry points
* `TradingDashboard({ market, initialAgents })` —
  `miniapp/src/components/futures/TradingDashboard.tsx` (used by `routes/index.tsx` and
  `routes/spot.tsx`).
* Child surfaces:
  * `PortfolioCard` (`PortfolioCard.tsx`): independent masked/unmasked toggles for balance and
    today's PnL (both masked by default), 3 s refresh label + VN clock stamp, and «Chi tiết» button
    navigating to `/hieu-suat?market=…`.
  * `AgentSlider` (`AgentSlider.tsx`): top `role="tablist"` avatar strip (selected highlight,
    `AgentStateBadge`, `agentTone` chip; admin-locked tabs beyond `maxAgents` are `disabled` and
    cannot be clicked/selected), Embla `<Carousel>` of `AgentCard`s and pagination dots rendered
    **exclusively** for admin-activated (`on` / `off`) agents so locked agents can never be swiped
    into view.
  * `AgentSelectSheet` (`AgentSelectSheet.tsx`): `"Đang chọn x/y nhân viên"` quota counter
    (`agentQuota`), 3-way row state (`on` / `off` / `locked`) derived from the live `checked` draft
    (`draft[agent.id] ?? agent.enabled`) so confirming `"Tắt agent"` immediately flips both the
    switch and the `AgentStateBadge` / `data-state` to `"off"`, optimistic `POST /api/market-agents`
    with `{dry_run: true}` validation only when turning ON an agent not already enabled on the
    server, and `"Tắt agent?"` confirmation sheet when unticking any agent holding a live plan
    (`Boolean(target.position) || ACTIVE_ORDER_STATES.has(target.state)`).

## Polling architecture (three timers, all cleared on unmount and skipped while `document.hidden`)
1. **Portfolio poll (`PORTFOLIO_POLL_MS = 3 000 ms`)**: `GET /api/market?market=…&light=1`
   (`fetchPortfolio`) — refreshes `balance` and `pnlToday` every 3 s.
2. **Full market poll (`MARKET_POLL_MS = 60 000 ms`)**: `GET /api/market?market=…`
   (`fetchMarketSnapshot`) — refreshes full roster, PnL detail/series and guard alerts, plus
   prefetches the opposite market tab once on mount.
3. **Focused-agent status poll (`3 000 ms`)**: `GET /api/agent-status?market=…&focus=<focusName>` —
   runs when `focusName` is non-empty, refreshing every agent's DB state/legs/capital while paying
   live mark-price & uPnL reads only for the focused agent.

## Failure modes
* Failed `/api/market` or `/api/agent-status` reads silently preserve the last painted snapshot
  (never blanking cards or flashing a white screen).
* Rejected `/api/market-agents` selection changes surface the sanitized server error inside
  `AgentSelectSheet` (or rollback optimistic validation via `selectValidating`) without committing
  the draft.

## Dependencies
* **Depends on**: `lib/api`, `lib/futures`, `lib/serverMessage`, `AppShell`, `TabHeader`,
  `PortfolioCard`, `AgentSlider`, `AgentSelectSheet`, `AgentStateBadge`, `ConfigDrawer`,
  `TelegramSheet`, `SettingsPage` (`getCachedSettings` / `prefetchSettings`).
* **Depended on by**: `miniapp/src/routes/index.tsx`, `miniapp/src/routes/spot.tsx`.

## Tests
`miniapp/src/test/dashboard-poll.test.tsx`, `miniapp/src/test/portfolio-card.test.tsx`,
`miniapp/src/test/agent-slider.test.tsx`, `miniapp/src/test/agent-select-sheet.test.tsx`,
`miniapp/src/test/agent-turn-off-flow.test.tsx`, `miniapp/src/test/agent-quota-counter.test.tsx`.
