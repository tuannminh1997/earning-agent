# AD — API mapper & domain helpers (`miniapp/src/lib/api.ts`, `lib/futures.ts`, `lib/serverMessage.ts`)

## Purpose
Translates backend JSON payloads into typed frontend models, formats numbers/timestamps, validates
agent configurations, and sanitizes server error strings before display.

## Public API / entry points
* `miniapp/src/lib/api.ts`:
  * `initDataHeader()`, `isJsonResponse`
  * `rememberMarket` / `recallMarketPayload` (cached `/api/market` snapshot per tab)
  * `avatarForAgent(name)` (globs `../assets/*.jpg`, mapping roster names to `agent-*.jpg` and
    falling back to `teopard-bot-avatar.jpg` for unknown names)
  * `mapApiAgent(row, market, selected)` (`ApiAgentRow`, `legStatusOf`, `toPrice`, `toMarkPrice`,
    `formatLastScan`, `capitalOfRow`)
  * `mapPnlDetail(raw)` (`ApiPnlPeriod`, `PNL_PERIODS`, `PnlDetail`, `optionalNumber`,
    `mapPnlPoint`, `mapPnlTrade`)
  * `fetchCapitalPreview(params, signal?)` (`GET /api/capital-preview` client)
* `miniapp/src/lib/futures.ts`:
  * Types & constants: `Agent`, `Position`, `LegStatus`, `Leg`, `SpotMode`, `SPOT_MODE_LABEL`,
    `AgentVisualState`, `CapitalPart`, `CapitalPreview`, `AgentCapital`,
    `PREDICT_HORIZON_LABEL`
  * Functions: `normalizeSpotMode`, `validateAgentConfig`, `legStatus`, `calcPnl`, `getSide`,
    `formatPrice`, `formatUsdt`, `agentStatusMessage`, `normalizeCoin`, `predictHorizonFromText`,
    `agentActivated`, `activatedAgentCount`, `agentQuota`, `agentVisualState`
  * (`requiredCapital` was removed: capital numbers come exclusively from the server.)
* `miniapp/src/lib/serverMessage.ts`:
  * `serverErrorMessage(payload, fallback)` / `serverErrorText(raw, fallback)` — strips stack
    traces, `.py`/`.ts`/`.db` paths, SQL/SQLite markers, URLs, Bearer/JWT tokens and >200-char
    dumps, returning a safe Vietnamese fallback instead.

## Field mapping rules
* `legStatusOf`: `Đã khớp` → `filled`, `Đã hủy` → `canceled`, `Chưa khớp` → `pending`, else `na`.
* `toPrice` / `toMarkPrice`: finite positive numbers only (`"-"`/`null`/`<=0` → `NaN`).
* `lastScan`: formatted in `Asia/Ho_Chi_Minh` via `Intl.DateTimeFormat`; `"—"` while resting.
* `tpRatio`: `Math.round(row.tp1_share * 100)` (`100` → TP1, `0` → TP2 from open plan's
  `muc_tieu_chot`).
* `mapPnlDetail`: `win_rate`, `avg_leverage`, `long_pct`, `short_pct`, `avg_rr` and `avg_volume`
  coerce missing/`NaN` values to `null` so `PerformancePage` renders `-` rather than fabricated
  zeros. `formatPrice` uses up to 8 decimals for sub-`$1` coins and up to 4 decimals for `>= $1`.

## Dependencies
* **Depends on**: browser globals (`window.Telegram.WebApp`, `Intl`, `fetch`) and Vite
  `import.meta.glob`.
* **Depended on by**: `TradingDashboard`, `ConfigDrawer`, `AgentCard`, `AgentSlider`,
  `AgentSelectSheet`, `PerformancePage`, `PredictionsPage`, `SettingsPage`, `AdminSheets`, and
  `miniapp/src/test/*`.

## Tests
`miniapp/src/test/api-mapper.test.ts`, `miniapp/src/test/futures.test.ts`,
`miniapp/src/test/pnl-mark-price.test.ts`, `miniapp/src/test/agent-quota.test.ts`,
`miniapp/src/test/agent-visual-state.test.ts`.
