/**
 * Theme control — DARK is the default, light is the opt-in.
 *
 * The Mini App opens dark: a trading surface is read at night and the dark palette keeps the
 * Aqua Splash brand as a bright accent on graphite. Light mode is the same palette inverted and
 * is toggled from Cài đặt.
 *
 * Persisted in localStorage so the choice survives reopening Telegram, and applied as a `dark`
 * class on <html> — the CSS variants and `color-scheme` both hang off that class.
 */

const STORAGE_KEY = "teopard-theme";
export type Theme = "light" | "dark";

/** Chrome colour per theme — mirrors `--background` (light `#b8ebed`, dark `#050e10`). */
const THEME_COLOR: Record<Theme, string> = { light: "#b8ebed", dark: "#050e10" };

export function readStoredTheme(): Theme {
  if (typeof window === "undefined") return "dark";
  try {
    // Anything but an explicit "light" (including no value at all) opens dark.
    return window.localStorage.getItem(STORAGE_KEY) === "light" ? "light" : "dark";
  } catch {
    // Private mode / blocked storage: fall back to the dark default.
    return "dark";
  }
}

export function applyTheme(theme: Theme): void {
  if (typeof document === "undefined") return;
  document.documentElement.classList.toggle("dark", theme === "dark");
  // Keep the browser chrome (and Telegram's header) on the theme's own background, otherwise a
  // light status bar sits on top of a dark page.
  const color = THEME_COLOR[theme];
  const meta = document.querySelector('meta[name="theme-color"]');
  meta?.setAttribute("content", color);
  const tg = (window as { Telegram?: { WebApp?: { setHeaderColor?: (c: string) => void } } })
    .Telegram?.WebApp;
  try {
    tg?.setHeaderColor?.(color);
  } catch {
    // Older Telegram clients reject the call; the meta tag above already did the job.
  }
}

export function saveTheme(theme: Theme): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, theme);
  } catch {
    // A blocked storage must not break the toggle; the class is already applied.
  }
}
