# Testing — ConfigDrawer (frontend)

**Validates**: [AD fe_config_drawer](../AD/fe_config_drawer.md),
[UD config_save_validation](../UD/config_save_validation.md),
[UD capital_needs](../UD/capital_needs.md), [AD fe_api_mapper](../AD/fe_api_mapper.md)

## Covered
Form validation, the realtime wallet/leverage check, total-capital with live orders, keyboard
behaviour and server-error placement.

## Test cases (`miniapp/src/test/config-drawer.test.tsx`)
| group / id | given → when → then |
|---|---|
| clear-then-type | the volume field is cleared → type `10` → no leading zero appears, Save becomes valid |
| telex-composition | Vietnamese Telex composition → keys are preserved, the field is not reconstructed |
| css-cap | the drawer keeps a CSS-capped height and taps outside inputs pass through |
| inline-errors | empty coin + zero volume → inline messages and Save disabled |
| volume-above-100 | volume 150 USDT on a funded wallet → saved successfully |
| wallet-short | server `need > balance` (the preview's verdict) → Save blocked with a message under the volume field |
| server-rejection | `POST /api/agent-settings` returns `{error}` → the drawer stays open and shows the message |
| edits-survive-poll | the 3 s status poll hands over a new agent object → the user's in-progress edits are kept |
| leverage-20→50 | leverage raised to 50 while the wallet only covers 20 → insufficient-balance message under volume |
| leverage-drop | leverage lowered back → the message disappears immediately |
| slider-not-only-presets | moving the leverage slider (not a preset) re-evaluates the check |
| stale-server-error | a server total-capital error is dropped as soon as leverage changes |
| spot-ignores-leverage | Spot: the check follows volume only (leverage 0) |
| live-order-counts | an agent with a live order counts `required − held margin` (e.g. 40 held + 350 = 390 > 366 blocks) |
| live-order-pass | the same save passes when the wallet covers 390 |
| spot-half-locked | half of a live Spot position counts as locked |

## Command
```bash
cd miniapp && npx vitest run src/test/config-drawer.test.tsx
```
(full frontend suite: `cd miniapp && npx vitest run`)

## Execution flow
1. `src/test/setup.ts` installs jsdom DOM polyfills (`matchMedia`, `ResizeObserver`,
   `scrollIntoView`) and `@testing-library/jest-dom`; individual tests stub `window.Telegram` /
   `fetch` as needed, and companion suites (`config-drawer-realtime.test.tsx`,
   `config-drawer-preview-typing.test.tsx`, `config-drawer-capital-guards.test.tsx`,
   `config-drawer-spot-mode.test.tsx`) exercise `GET /api/capital-preview` via
   `capital-preview-fake.ts`.
2. The test renders `ConfigDrawer` with an `agent` prop and a `balance`, using
   `userEvent`/`fireEvent` to type into the COIN / volume fields and to move the leverage slider
   (the TP1-share field no longer exists; `tp-ratio-removed.test.ts` asserts the drawer and
   card never render "Tỷ trọng TP1" and the save payload has no `tp1_percent`).
3. `fetch` is stubbed (`vi.stubGlobal`) so `POST /api/agent-settings` returns a scripted payload.
4. Assertions query by accessible name (`aria-invalid`, `aria-describedby`) so the error wiring is
   part of the contract; `screen.getByText(...)` verifies the exact message.
