export interface TelegramWebAppLike {
  initData?: string;
  viewportStableHeight?: number;
  ready: () => void;
  expand: () => void;
  disableVerticalSwipes?: () => void;
  onEvent?: (event: "viewportChanged", handler: () => void) => void;
  offEvent?: (event: "viewportChanged", handler: () => void) => void;
}

declare global {
  interface Window {
    Telegram?: { WebApp?: TelegramWebAppLike };
  }
}

const STABLE_HEIGHT_PROPERTY = "--telegram-viewport-stable-height";

/** Initialize Telegram-only controls after hydration; regular browsers are untouched. */
export function setupTelegramWebApp(): () => void {
  if (typeof window === "undefined") return () => {};

  const webApp = window.Telegram?.WebApp;
  if (!webApp) return () => {};

  const root = document.documentElement;
  const syncStableHeight = () => {
    // Keyboard transitions must never resize an open form sheet.
    if (document.body.classList.contains("drawer-open")) return;
    const height = webApp.viewportStableHeight;
    if (height && height > 0) {
      root.style.setProperty(STABLE_HEIGHT_PROPERTY, `${height}px`);
    }
  };

  webApp.ready();
  webApp.expand();
  webApp.disableVerticalSwipes?.();
  syncStableHeight();
  webApp.onEvent?.("viewportChanged", syncStableHeight);

  return () => {
    webApp.offEvent?.("viewportChanged", syncStableHeight);
    root.style.removeProperty(STABLE_HEIGHT_PROPERTY);
  };
}
