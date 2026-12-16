import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * The brand colour is PANTONE 14-4812 TCX "Aqua Splash" (#85CED1, the 2027 colour of the year).
 *
 * Every brand-tinted EFFECT has to follow it, not only `--primary`: the button gradient, hero
 * wash, page wash, glow shadow, the shimmering title and its drop shadow. If one of them keeps
 * the previous cyan/mint hue the surface reads as two different brands. These tests pin the hue
 * band so a partial change fails loudly.
 */
const css = readFileSync(path.resolve(__dirname, "../styles.css"), "utf8");
const root = readFileSync(path.resolve(__dirname, "../routes/__root.tsx"), "utf8");

const AQUA_HUE = 199.1;
// The aqua family spans the brand hue plus its darker "ink" (221) used for text on the
// light theme. Nothing may drift outside this band.
const HUE_MIN = 190;
const HUE_MAX = 224;

function rootBlock(): string {
  const start = css.indexOf(":root {");
  const end = css.indexOf("@layer base");
  return css.slice(start, end === -1 ? undefined : end);
}

function darkBlock(): string {
  const start = css.indexOf(".dark {");
  const end = css.indexOf("@layer base");
  return css.slice(start, end === -1 ? undefined : end);
}

function grabDeclaration(block: string, name: string): string {
  const match = block.match(new RegExp(`--${name}:\\s*([^;]+);`));
  if (!match?.[1]) throw new Error(`token --${name} not found`);
  return match[1].trim();
}

/** The first hue of a token that must carry exactly one. */
function hueOf(block: string, name: string): number {
  const hue = huesIn(grabDeclaration(block, name))[0];
  if (hue === undefined) throw new Error(`--${name} carries no oklch hue`);
  return hue;
}

/** Every `oklch(L C H[/a])` inside a value, as hue numbers. */
function huesIn(value: string): number[] {
  const out: number[] = [];
  const re = /oklch\(\s*[\d.]+\s+[\d.]+\s+([\d.]+)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(value))) out.push(Number(m[1]));
  return out;
}

describe("Aqua Splash brand palette", () => {
  const rootTokens = rootBlock();
  const darkTokens = darkBlock();

  it("uses the exact Aqua Splash primary", () => {
    const primary = grabDeclaration(rootTokens, "primary");
    expect(primary).toContain("0.805");
    expect(primary).toContain("0.073");
    expect(primary).toContain(String(AQUA_HUE));
    // Contrast vs the page background is ~10.9:1, far above WCAG AA.
    expect(primary).not.toMatch(/\b(188|160|230)\b/);
  });

  it("keeps EVERY brand effect inside the same aqua hue band", () => {
    const effects = [
      "primary",
      "primary-glow",
      "ring",
      "gradient-brand",
      "gradient-hero",
      "gradient-page",
      "shadow-glow",
    ];
    for (const name of effects) {
      const value = grabDeclaration(rootTokens, name);
      const hues = huesIn(value);
      expect(hues.length, `--${name} should carry an oklch hue`).toBeGreaterThan(0);
      for (const hue of hues) {
        expect(hue, `--${name} hue ${hue} drifted out of the aqua band`).toBeGreaterThanOrEqual(
          HUE_MIN,
        );
        expect(hue, `--${name} hue ${hue} drifted out of the aqua band`).toBeLessThanOrEqual(
          HUE_MAX,
        );
      }
    }
  });

  it("leaves no trace of the previous cyan/mint brand hues", () => {
    // 188 = old teal primary, 160 = old mint glow, 230 = old gradient stop, 250 = old neutral base.
    expect(rootTokens).not.toMatch(/oklch\([^)]*\s188[\s/)]/);
    expect(rootTokens).not.toMatch(/oklch\([^)]*\s160[\s/)]/);
    expect(rootTokens).not.toMatch(/oklch\([^)]*\s230[\s/)]/);
  });

  it("tints the neutrals toward the brand hue in BOTH themes", () => {
    // Light theme is the default and sits on the aqua hue itself (199); dark keeps the
    // slightly cooler 215 so a dark surface does not look washed out. Neither may be a
    // cold blue (250 was the old value).
    const lightHue = 199;
    const darkHue = 215;
    for (const name of ["background", "card", "surface", "surface-2", "popover", "muted", "accent"]) {
      const hue = hueOf(rootTokens, name);
      expect([lightHue, darkHue], `${name} neutral should sit on the brand hue`).toContain(hue);
    }
    for (const name of ["background", "card", "surface-2", "foreground"]) {
      const hue = hueOf(darkTokens, name);
      expect(hue, `dark ${name} neutral should stay on the dark brand hue`).toBe(darkHue);
    }
  });

  it("tints the shimmering title and its drop shadow with aqua", () => {
    const shimmerStart = css.indexOf("@utility text-gradient-brand");
    const shimmer = css.slice(shimmerStart, css.indexOf("@keyframes text-shimmer"));
    for (const hue of huesIn(shimmer)) {
      expect(hue).toBeGreaterThanOrEqual(HUE_MIN);
      expect(hue).toBeLessThanOrEqual(HUE_MAX);
    }
  });

  it("keeps the brand far enough from the Long/Short semantic colours", () => {
    const brandHue = AQUA_HUE;
    const longHue = hueOf(rootTokens, "long");
    const shortHue = hueOf(rootTokens, "short");
    // Long must not collapse onto the brand hue (they are both blue-green family).
    expect(Math.abs(longHue - brandHue)).toBeGreaterThan(30);
    expect(Math.abs(shortHue - brandHue)).toBeGreaterThan(150);
  });

  it("matches the phone status bar to the DEFAULT (dark) background", () => {
    // Dark is the app default, so the static meta carries the dark page colour; the anti-flash
    // script swaps it to the aqua wash for a light user.
    expect(root).toContain('{ name: "theme-color", content: "#050e10" }');
    expect(root).toContain('light?"#b8ebed":"#050e10"');
  });

  it("keeps the reduced-motion and drawer performance rules intact", () => {
    expect(css).toContain("body.drawer-open .text-gradient-brand");
    expect(css).toContain("@media (prefers-reduced-motion: reduce)");
  });
});
