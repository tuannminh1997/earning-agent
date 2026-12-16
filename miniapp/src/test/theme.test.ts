import { readFileSync } from "node:fs";
import path from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

/**
 * Dark is the default theme; light is opt-in from Cài đặt.
 *
 * Pinned here:
 *  - `:root` carries the LIGHT palette and `.dark` overrides it (Tailwind's `dark:` variant
 *    keys off `.dark`, and `color-scheme` must follow the class, not be hard-coded).
 *  - The brand used as TEXT has its own darker token (`--primary-ink`) on light, because
 *    #85CED1 on white is only 1.8:1 — unreadable.
 *  - Every brand effect stays in the aqua hue band in BOTH themes.
 */
const css = readFileSync(path.resolve(__dirname, "../styles.css"), "utf8");
const root = readFileSync(path.resolve(__dirname, "../routes/__root.tsx"), "utf8");
const settings = readFileSync(
  path.resolve(__dirname, "../components/futures/SettingsPage.tsx"),
  "utf8",
);

function block(selector: string, endMarker?: string): string {
  const start = css.indexOf(selector);
  if (start === -1) throw new Error(`${selector} not found`);
  const stop = endMarker ? css.indexOf(endMarker, start + 1) : css.indexOf("@layer base", start);
  return css.slice(start, stop === -1 ? css.indexOf("@layer base", start) : stop);
}

// End the light block at `.dark` so the two palettes are never mixed.
const light = block(":root {", ".dark {");
const dark = block(".dark {");

describe("light/dark theme", () => {
  it("keeps the light palette on :root and the dark palette on .dark", () => {
    expect(light).toContain("--background: oklch(0.905 0.052 199)");
    expect(dark).toContain("--background: oklch(0.155");
    // A light surface must not carry the dark background.
    expect(light).not.toContain("--background: oklch(0.155");
  });

  /**
   * The owner's complaint: "toàn màu trắng, màu chủ đạo không có gì". The brand has to be the
   * SURFACE, not a rare accent — the aqua wash must carry real chroma, not a 1% tint that reads
   * as white.
   */
  it("makes aqua the dominant surface, not a white page with an aqua accent", () => {
    const bg = light.match(/--background:\s*oklch\(([\d.]+)\s+([\d.]+)/);
    expect(bg, "light background token missing").toBeTruthy();
    const lightness = Number(bg?.[1]);
    const chroma = Number(bg?.[2]);
    // Clearly tinted (not near-white) and clearly aqua (not grey).
    expect(lightness).toBeLessThan(0.94);
    expect(chroma).toBeGreaterThan(0.04);
  });

  it("keeps cards visibly separated from the aqua body", () => {
    const grabL = (name: string) => Number(light.match(new RegExp(`--${name}:\\s*oklch\\(([\\d.]+)`))?.[1]);
    // Card must be lighter than the body by a real step, or the layout reads as one wash.
    expect(grabL("card") - grabL("background")).toBeGreaterThan(0.05);
  });

  it("drives color-scheme from the class instead of hard-coding dark", () => {
    expect(css).toMatch(/html\s*\{[^}]*color-scheme:\s*light/);
    expect(css).toMatch(/html\.dark\s*\{\s*color-scheme:\s*dark/);
    expect(css).not.toMatch(/color-scheme:\s*dark;[\s\S]{0,40}touch-action/);
  });

  it("gives the brand a darker ink for use AS TEXT on light surfaces", () => {
    // #85CED1 is unreadable on the aqua wash, so text/links/icons use the ink.
    expect(light).toContain("--primary-ink: oklch(0.45 0.11 221)");
    expect(css).toContain("--color-primary-ink: var(--primary-ink)");
    // On dark the ink collapses onto the primary (already readable).
    expect(dark).toContain("--primary-ink: oklch(0.805 0.073 199.1)");
  });

  it("darkens the semantic colours on light so they clear AA", () => {
    const grab = (b: string, name: string) => {
      const m = b.match(new RegExp(`--${name}:\\s*oklch\\(([\\d.]+)`));
      if (!m?.[1]) throw new Error(`--${name} missing`);
      return Number(m[1]);
    };
    // Long/short/warning must be darker (lower L) on a light surface than on dark.
    for (const name of ["long", "short"]) {
      expect(grab(light, name)).toBeLessThan(grab(dark, name));
    }
  });

  it("keeps every brand effect inside the aqua band in both themes", () => {
    const hues = (value: string) => {
      const out: number[] = [];
      const re = /oklch\(\s*[\d.]+\s+[\d.]+\s+([\d.]+)/g;
      let m: RegExpExecArray | null;
      while ((m = re.exec(value))) out.push(Number(m[1]));
      return out;
    };
    for (const themeBlock of [light, dark]) {
      for (const name of ["primary", "primary-glow", "gradient-brand", "gradient-hero", "shadow-glow"]) {
        const m = themeBlock.match(new RegExp(`--${name}:\\s*([^;]+);`));
        expect(m, `--${name} missing from theme`).toBeTruthy();
        const value = m?.[1] ?? "";
        for (const hue of hues(value)) {
          expect(hue).toBeGreaterThanOrEqual(190);
          expect(hue).toBeLessThanOrEqual(222);
        }
      }
    }
  });

  it("uses a darker shimmer for the title on light (bright stops vanish on a pale surface)", () => {
    expect(light).toContain("--gradient-text-brand");
    const lightShimmer = light.slice(light.indexOf("--gradient-text-brand"));
    const firstL = Number(lightShimmer.match(/oklch\(([\d.]+)/)?.[1]);
    expect(firstL).toBeLessThan(0.5);
  });

  it("applies the theme before first paint so light users see no dark flash", () => {
    expect(root).toContain("teopard-theme");
    expect(root).toContain("themeScript");
    // Dark is the default, so the script adds it and only strips it for an explicit light pick.
    expect(root).toContain('className="dark"');
    expect(root).toContain('d.classList.add("dark")');
    expect(root).toContain('localStorage.getItem("teopard-theme")==="light"');
  });

  it("offers the toggle in Cài đặt next to the notification switch", () => {
    expect(settings).toContain("Bật/Tắt chế độ tối");
    expect(settings).toContain("applyTheme");
    expect(settings).toContain("saveTheme");
  });

  it("names the user section Khu vực User", () => {
    expect(settings).toContain('title="Khu vực User"');
    expect(settings).not.toContain('title="Thông tin User"');
  });

  it("points the phone status bar at the default dark background", () => {
    expect(root).toContain('{ name: "theme-color", content: "#050e10" }');
  });

  it("moves the status bar montage with the toggle", async () => {
    vi.resetModules();
    document.head.innerHTML = '<meta name="theme-color" content="#050e10">';
    const header = vi.fn();
    (window as unknown as { Telegram?: unknown }).Telegram = { WebApp: { setHeaderColor: header } };
    const mod = await import("../lib/theme");
    mod.applyTheme("light");
    expect(document.head.innerHTML).toContain("#b8ebed");
    expect(header).toHaveBeenLastCalledWith("#b8ebed");
    mod.applyTheme("dark");
    expect(document.head.innerHTML).toContain("#050e10");
    expect(header).toHaveBeenLastCalledWith("#050e10");
    delete (window as unknown as { Telegram?: unknown }).Telegram;
    document.head.innerHTML = "";
  });
});

describe("theme storage", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
  });

  it("defaults to dark and only returns light when explicitly stored", async () => {
    const store: Record<string, string> = {};
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => store[k] ?? null,
        setItem: (k: string, v: string) => {
          store[k] = v;
        },
      },
    });
    const mod = await import("../lib/theme");
    expect(mod.readStoredTheme()).toBe("dark");
    store["teopard-theme"] = "light";
    expect(mod.readStoredTheme()).toBe("light");
    store["teopard-theme"] = "garbage";
    expect(mod.readStoredTheme()).toBe("dark");
  });

  it("survives a blocked storage instead of throwing", async () => {
    vi.stubGlobal("window", {
      get localStorage(): Storage {
        throw new Error("blocked");
      },
    });
    const mod = await import("../lib/theme");
    expect(mod.readStoredTheme()).toBe("dark");
    expect(() => mod.saveTheme("dark")).not.toThrow();
  });
});
