import { afterEach, describe, expect, it, vi } from "vitest";
import { setupTelegramWebApp, type TelegramWebAppLike } from "@/lib/telegram";

afterEach(() => {
  Reflect.deleteProperty(window, "Telegram");
  document.documentElement.style.removeProperty("--telegram-viewport-stable-height");
});

describe("Telegram WebApp setup", () => {
  it("expands the app, disables vertical swipes, and tracks stable viewport height", () => {
    let viewportHandler: (() => void) | undefined;
    const webApp: TelegramWebAppLike = {
      viewportStableHeight: 844,
      ready: vi.fn(),
      expand: vi.fn(),
      disableVerticalSwipes: vi.fn(),
      onEvent: vi.fn((_event, handler) => {
        viewportHandler = handler;
      }),
      offEvent: vi.fn(),
    };
    window.Telegram = { WebApp: webApp };

    const cleanup = setupTelegramWebApp();

    expect(webApp.ready).toHaveBeenCalledOnce();
    expect(webApp.expand).toHaveBeenCalledOnce();
    expect(webApp.disableVerticalSwipes).toHaveBeenCalledOnce();
    expect(
      document.documentElement.style.getPropertyValue("--telegram-viewport-stable-height"),
    ).toBe("844px");

    document.body.classList.add("drawer-open");
    webApp.viewportStableHeight = 700;
    viewportHandler?.();
    expect(
      document.documentElement.style.getPropertyValue("--telegram-viewport-stable-height"),
    ).toBe("844px");

    document.body.classList.remove("drawer-open");
    viewportHandler?.();
    expect(
      document.documentElement.style.getPropertyValue("--telegram-viewport-stable-height"),
    ).toBe("700px");

    cleanup();
    expect(webApp.offEvent).toHaveBeenCalledWith("viewportChanged", viewportHandler);
    expect(
      document.documentElement.style.getPropertyValue("--telegram-viewport-stable-height"),
    ).toBe("");
  });

  it("does nothing in a regular browser", () => {
    expect(() => setupTelegramWebApp()).not.toThrow();
  });
});
