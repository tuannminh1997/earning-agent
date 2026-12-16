# AD — `ConfigDrawer.tsx` (`miniapp/src/components/futures/ConfigDrawer.tsx`)

## Purpose
The per-agent configuration sheet (coin, volume in USDT, leverage on Futures, «Chế độ» on Spot):
client-side validation, server-authoritative realtime capital preview (`GET /api/capital-preview`),
and atomic save (`POST /api/agent-settings`). The legacy «Tỷ trọng TP1» slider is removed — every
plan exits 100 % at the model's `muc_tieu_chot`.

## Public API / entry points
* `ConfigDrawer({ agent, market, balance, otherAgents, onOpenChange, onSave })` —
  `miniapp/src/components/futures/ConfigDrawer.tsx`.
* Exported constants: `CAPITAL_PREVIEW_DEBOUNCE_MS` (`300`), `CAPITAL_PREVIEW_FAILED_MESSAGE`,
  `CAPITAL_BALANCE_UNREADABLE_MESSAGE` (`A15`), `CAPITAL_PREVIEW_PENDING_TEXT` (`"đang tính…"`,
  `A16`), `CAPITAL_PREVIEW_BALANCE_EPSILON` (`0.01`, `A17`).
* Endpoints consumed: `GET /api/capital-preview` (`fetchCapitalPreview`), `GET /api/symbols?market=…`
  (session-cached), `POST /api/agent-settings` (`{market, agent, symbol, leverage, qty, mode?}`).

## Validation & accessibility contract
1. `validateAgentConfig` (`lib/futures.ts`) — coin non-empty, leverage integer `1..50` on Futures,
   volume `> 0`.
2. **Server capital verdict** (`required` / `reserved` / `need` / `message`):
   * `need > wallet` → server message under Volume, Save blocked;
   * preview request failed → `CAPITAL_PREVIEW_FAILED_MESSAGE`, Save blocked;
   * wallet unreadable (`null`) → `CAPITAL_BALANCE_UNREADABLE_MESSAGE`, Save blocked.
3. Duplicate coin in the same tab or unknown exchange symbol → inline error under Coin (`#coin-error`).
4. Both Coin (`errors.coin || coinServerError` → `#coin-error`) and Volume
   (`errors.volume || volumeServerError` → `#volume-error`) wire `aria-invalid` and
   `aria-describedby`, and header save errors wire `aria-describedby="save-error"` to
   `TelegramSheet`'s `#save-error` alert banner.

## Capital preview & cost control (A16/A17)
* «Tổng vốn yêu cầu» displays only the current candidate's `required` (`"—"` before first verdict,
  `"đang tính…"` with `aria-busy` while in flight — never falling back to the stored `agent.capital`).
* Debounced 300 ms with `AbortController` cancellation on superseded keystrokes, and only re-fires
  on wallet updates when `|balance - previewBalance| >= 0.01` USDT.

## Dependencies
* **Depends on**: `lib/futures`, `lib/api`, `lib/serverMessage`, `TelegramSheet`, UI `Button` /
  `Slider`.
* **Depended on by**: `TradingDashboard.tsx`.

## Tests
`miniapp/src/test/config-drawer.test.tsx`, `miniapp/src/test/config-drawer-realtime.test.tsx`,
`miniapp/src/test/config-drawer-preview-typing.test.tsx`,
`miniapp/src/test/config-drawer-capital-guards.test.tsx`,
`miniapp/src/test/config-drawer-spot-mode.test.tsx`, `miniapp/src/test/tp-ratio-removed.test.ts`.
