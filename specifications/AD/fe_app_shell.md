# AD — Mini App shell, theme & SSR entry (`AppShell.tsx`, `TabHeader.tsx`, `BottomNav.tsx`, `routes/__root.tsx`, `lib/theme.ts`, `server.ts`)

## Purpose
Owns the phone-sized Telegram frame, shared tab header & bottom navigation bar, Aqua Splash
dark/light theme boot, Telegram WebApp viewport wiring, and the TanStack Start / Nitro SSR entry.

## Public API / entry points
* `AppShell({ header, children, footer, contentClassName, contentRef })` —
  `miniapp/src/components/futures/AppShell.tsx`: `h-dvh flex-col`, safe-area header, scrollable body
  (`overflow-y-auto overscroll-y-contain`) and `BottomNav`.
* `TabHeader` (`TabHeader.tsx`), `BottomNav` (`BottomNav.tsx`), `TAB_GLYPH` (`tabIcons.ts`),
  `FuturesIcon` (`FuturesIcon.tsx`) and `SpotIcon` (`SpotIcon.tsx`): single source of truth for the
  4 tabs (`futures`, `spot`, `predict`, `settings`) and their custom SVG glyphs; `/hieu-suat`
  highlights `spot` when `?market=spot` and `futures` otherwise.
* `TelegramSheet` (`TelegramSheet.tsx`): bottom-sheet modal managing `body.drawer-open`, locked
  viewport height (`88dvh`/`85dvh`), `visualViewport` field reveal, and `bg-overlay` scrim.
* `readStoredTheme`, `applyTheme`, `saveTheme` (`miniapp/src/lib/theme.ts`): **Dark (`#050e10`) is
  the default theme**; Light (`#b8ebed`, Aqua Splash) is opt-in via `localStorage["teopard-theme"]`
  and synced to `Telegram.WebApp.setHeaderColor`.
* `cn` (`miniapp/src/lib/utils.ts`): `extendTailwindMerge` registering custom `bg-gradient-*`
  classes under `bg-image` so `bg-card` / `bg-popover` surfaces are never stripped.
* `routes/__root.tsx`: inline anti-flash `themeScript` (`<html lang="vi" className="dark">`),
  avatar `<link rel="preload" as="image">`, `telegram-web-app.js`, `QueryClientProvider`, route
  preloading (`/`, `/spot`, `/du-doan`, `/cai-dat`, `/hieu-suat`), and `prefetchSettings()`.
* Routes: `index.tsx` (Futures), `spot.tsx` (Spot), `du-doan.tsx` (Predictions), `cai-dat.tsx`
  (Settings), and `hieu-suat.tsx` (`validateSearch` reading `?market=spot|futures` for
  `PerformancePage`).
* `server.ts`, `start.ts`, `router.tsx`, `lib/error-capture.ts`, `lib/error-page.ts`: TanStack
  Start SSR entry with CSRF middleware, error-cause logging and static HTML 500 fallback.

## Dependencies
* **Depends on**: `@tanstack/react-router`, `@tanstack/react-query`, `tailwind-merge`, `sonner`,
  `lib/telegram.ts`, `lib/theme.ts`, `lib/lovable-error-reporting.ts`,
  `SettingsPage.prefetchSettings`.
* **Depended on by**: every Mini App route and screen component.

## Tests
`miniapp/src/test/app-routing.test.tsx`, `miniapp/src/test/tab-header-icon.test.tsx`,
`miniapp/src/test/tab-glyph-parity.test.tsx`, `miniapp/src/test/tab-transition.test.ts`,
`miniapp/src/test/theme.test.ts`, `miniapp/src/test/theme-polish.test.ts`,
`miniapp/src/test/selected-tile-dark-default.test.ts`, `miniapp/src/test/cn-merge.test.ts`,
`miniapp/src/test/popup-scrim.test.ts`, `miniapp/src/test/telegram.test.ts`.
