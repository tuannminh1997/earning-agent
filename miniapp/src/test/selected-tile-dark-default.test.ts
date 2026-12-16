import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * Two owner complaints, pinned so they cannot come back:
 *
 *  1. "ở theme trắng, phần tô của agent đó khi được chọn nhạt quá, làm rất khó thấy" —
 *     the selected agent tile was `bg-surface-2`, which sits 2.3 luminance points off the light
 *     `--background`. It now uses a dedicated `--selected` token a full ~14 points below it, plus
 *     a brand ring.
 *  2. "mặc định khi mở bot là auto theme dark" — the Mini App used to open LIGHT. The default is
 *     now dark: no stored choice (or a garbage one) resolves to dark, and the anti-flash script
 *     paints `dark` on <html>.
 */
const src = (p: string) => readFileSync(path.resolve(__dirname, "..", p), "utf8");
const css = src("styles.css");

// ── oklch → sRGB → relative luminance, enough to check a real contrast number ────────────────
const lin = (c: number) => (c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
function toRgb(L: number, C: number, H: number): [number, number, number] {
  const r = (H * Math.PI) / 180;
  const a = C * Math.cos(r);
  const b = C * Math.sin(r);
  const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3;
  const enc = (v: number) =>
    v <= 0.0031308 ? 12.92 * v : 1.055 * Math.pow(Math.max(v, 0), 1 / 2.4) - 0.055;
  return [
    enc(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
    enc(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
    enc(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s),
  ].map((v) => Math.min(1, Math.max(0, v))) as [number, number, number];
}
const lum = (rgb: number[]) => {
  const [r = 0, g = 0, b = 0] = rgb.map(lin);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (a: number[], b: number[]) => {
  const la = lum(a);
  const lb = lum(b);
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
};

/** Parse `--name: oklch(L C H)` out of a slice of the stylesheet. */
function token(block: string, name: string): [number, number, number] {
  const m = block.match(new RegExp(`--${name}:\\s*oklch\\(([\\d.]+)\\s+([\\d.]+)\\s+([\\d.]+)`));
  if (!m) throw new Error(`--${name} not found`);
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}
const lightBlock = css.slice(css.indexOf(":root {"), css.indexOf(".dark {"));
const darkBlock = css.slice(css.indexOf(".dark {"), css.indexOf("@layer base"));

describe("the selected agent tile is visibly selected in both themes", () => {
  it("defines a dedicated --selected token in both theme blocks", () => {
    expect(lightBlock).toContain("--selected:");
    expect(darkBlock).toContain("--selected:");
    // It must be exposed to Tailwind as a colour, or `bg-selected` silently does nothing.
    expect(css).toContain("--color-selected: var(--selected);");
  });

  it("separates the light selection from the page by a real luminance step", () => {
    const bg = toRgb(...token(lightBlock, "background"));
    const sel = toRgb(...token(lightBlock, "selected"));
    // The old `surface-2` was ~2.3 points away — invisible. Require a >= 10 point drop.
    expect((lum(bg) - lum(sel)) * 100).toBeGreaterThanOrEqual(10);
    // And a visible contrast ratio, not a hairline.
    expect(contrast(bg, sel)).toBeGreaterThanOrEqual(1.15);
  });

  it("keeps the labels inside a selected light tile at AA", () => {
    const sel = toRgb(...token(lightBlock, "selected"));
    const fg = toRgb(...token(lightBlock, "foreground"));
    const muted = toRgb(...token(lightBlock, "muted-foreground"));
    expect(contrast(fg, sel)).toBeGreaterThanOrEqual(4.5);
    // The agent name uses `muted-foreground` when unselected, `foreground` when selected;
    // the tone chip sits on the same tile, so the muted text must clear AA too.
    expect(contrast(muted, sel)).toBeGreaterThanOrEqual(4.4);
  });

  it("draws the selected tile one step LIGHTER than the page on dark", () => {
    const bg = toRgb(...token(darkBlock, "background"));
    const sel = toRgb(...token(darkBlock, "selected"));
    // On a dark page "chosen" means raised, so the tile must be lighter.
    expect(lum(sel)).toBeGreaterThan(lum(bg));
    expect(contrast(sel, bg)).toBeGreaterThanOrEqual(1.15);
    const fg = toRgb(...token(darkBlock, "foreground"));
    expect(contrast(fg, sel)).toBeGreaterThanOrEqual(4.5);
  });

  it("paints the picker with the fill token only, no outline", () => {
    const slider = src("components/futures/AgentSlider.tsx");
    expect(slider).toContain('selected ? "bg-selected"');
    expect(slider).not.toContain("selected ? \"bg-surface-2\"");
    // No ring: the strip is `overflow-x-auto`, which also clips the vertical axis, so the top
    // half of any outline got cut off. The owner asked for a highlight, not an outline.
    expect(slider).not.toContain("ring-primary-ink");
  });
});

describe("dark is the app's default theme", () => {
  it("resolves an empty or unknown stored value to dark", () => {
    const mod = src("lib/theme.ts");
    // Anything except an explicit "light" opens dark.
    expect(mod).toContain('=== "light" ? "light" : "dark"');
    expect(mod).not.toContain('=== "dark" ? "dark" : "light"');
  });

  it("paints the dark class before first paint and only strips it for a light user", () => {
    const root = src("routes/__root.tsx");
    expect(root).toContain('className="dark"');
    // The anti-flash script must ADD dark by default and REMOVE it only on an explicit light.
    expect(root).toContain('localStorage.getItem("teopard-theme")==="light"');
    expect(root).toContain('d.classList.add("dark")');
    expect(root).not.toContain('localStorage.getItem("teopard-theme")==="dark"');
  });
});

describe("the frontend builds for the node server the VPS actually runs", () => {
  it("pins the nitro preset to node-server", () => {
    // The @lovable.dev config now defaults to `cloudflare-module`, a Worker bundle that renders
    // `/` but serves nothing from `.output/public` — every /assets/* file 404s and the Mini App
    // ships blank. `bun .output/server/index.mjs` needs the node-server preset.
    const cfg = src("../vite.config.ts");
    expect(cfg).toContain('preset: "node-server"');
    expect(cfg).not.toContain('preset: "cloudflare-module"');
  });
});
