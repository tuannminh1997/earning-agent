# Testing — Mini App shell, theme, navigation, dashboard & settings (`miniapp/src/test/`)

**Validates**: [AD fe_app_shell](../AD/fe_app_shell.md), [AD fe_trading_dashboard](../AD/fe_trading_dashboard.md),
[AD fe_agent_card](../AD/fe_agent_card.md), [AD fe_settings](../AD/fe_settings.md),
[AD fe_api_mapper](../AD/fe_api_mapper.md), [AD deployment](../AD/deployment.md)

## Covered
All frontend Vitest suites outside `ConfigDrawer`, `PerformancePage` and `PredictionsPage`: routing,
tab header/glyph parity, Aqua Splash dark/light theme contracts, dashboard 3-timer polling,
`PortfolioCard` privacy toggles, 3-way agent visual states, `AgentStateBadge`, `AgentSlider`,
`AgentSelectSheet` quota counters, `SettingsPage` roles/confirmations/API-key status, API mapper
and nginx/Nitro deploy cache policy.

## Test suites (`miniapp/src/test/`)
* **Shell, routing & tab glyphs**: `app-routing.test.tsx`, `tab-header-icon.test.tsx`,
  `tab-glyph-parity.test.tsx`, `tab-transition.test.ts`, `telegram.test.ts`.
* **Theme, palette & CSS/Tailwind contracts**: `brand-palette.test.ts`, `theme.test.ts`,
  `theme-polish.test.ts`, `selected-tile-dark-default.test.ts`, `cn-merge.test.ts`,
  `popup-scrim.test.ts`, `deploy-cache-policy.test.ts`.
* **Dashboard, wallet card & agent roster**: `dashboard-poll.test.tsx`, `portfolio-card.test.tsx`,
  `agent-card.test.tsx`, `agent-slider.test.tsx`, `agent-select-sheet.test.tsx`,
  `agent-turn-off-flow.test.tsx`, `agent-state-badge.test.tsx`, `agent-visual-state.test.ts`,
  `agent-quota.test.ts`, `agent-quota-counter.test.tsx`, `tp-ratio-removed.test.ts`.
* **API mapper & mark price**: `api-mapper.test.ts`, `futures.test.ts`, `pnl-mark-price.test.ts`.
* **Settings & admin**: `settings.test.tsx`, `admin.test.ts`, `api-key-secrecy.test.tsx`.
* **ConfigDrawer & realtime preview**: `config-drawer.test.tsx`, `config-drawer-realtime.test.tsx`,
  `config-drawer-preview-typing.test.tsx`, `config-drawer-capital-guards.test.tsx`,
  `config-drawer-spot-mode.test.tsx`.

## Command
```bash
cd miniapp && npx vitest run
```
