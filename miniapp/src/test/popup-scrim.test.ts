import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * A popup must read as a LAYER floating above the tab, not as a replacement for it.
 *
 * History: the scrim used to be `bg-background/70` — the page colour at 70 % opacity, which on the
 * light theme was a pale aqua wash that let the dashboard's cards and prices show through *behind*
 * the sheet as clutter. That was fixed by making the scrim fully opaque, which over-corrected: the
 * page behind became a solid block, so opening «Chọn nhân viên» looked like a page swap and the tab
 * disappeared.
 *
 * The correct split, pinned here:
 *   · the SCRIM is translucent and blurred — the page stays visible but recedes;
 *   · the PANEL (`--popover`) is fully opaque — nothing leaks through the sheet itself.
 */
const src = (p: string) => readFileSync(path.resolve(__dirname, "..", p), "utf8");
const css = src("styles.css");
const light = css.slice(css.indexOf(":root {"), css.indexOf(".dark {"));
const dark = css.slice(css.indexOf(".dark {"), css.indexOf("@layer base"));

const OVERLAYS = ["components/futures/TelegramSheet.tsx"];

describe("the popup scrim veils the page instead of hiding it", () => {
  it("uses a translucent scrim in both themes", () => {
    // An alpha channel is REQUIRED now: a fully opaque scrim is the bug being fixed.
    expect(light).toMatch(/--overlay:\s*oklch\(0\.23 0\.028 208 \/ 4\d%\)/);
    expect(dark).toMatch(/--overlay:\s*oklch\(0 0 0 \/ 6\d%\)/);
  });

  it("dims enough to separate the panel but not enough to black the page out", () => {
    const alpha = (block: string) => {
      const m = block.match(/--overlay:\s*oklch\([^)]*\/\s*(\d+)%\)/);
      if (!m) throw new Error("--overlay lost its alpha");
      return Number(m[1]);
    };
    // Under ~35 % the page competes with the panel; over ~70 % the tab is gone again.
    for (const [name, block] of [["light", light], ["dark", dark]] as const) {
      const a = alpha(block);
      expect(a, `${name} scrim too weak`).toBeGreaterThanOrEqual(35);
      expect(a, `${name} scrim too heavy — the tab disappears again`).toBeLessThanOrEqual(70);
    }
  });

  it("blurs what is left behind the panel so it visibly sits on top", () => {
    expect(css).toContain("@utility backdrop-scrim");
    expect(css).toContain("backdrop-filter: blur(");
    // The unprefixed property must be there too, not just the -webkit- alias.
    expect(css).toContain("-webkit-backdrop-filter: blur(");
    for (const file of OVERLAYS) {
      expect(src(file), `${file} should blur its scrim`).toContain("backdrop-scrim");
    }
  });

  it("uses the shared token on every popup overlay", () => {
    for (const file of OVERLAYS) {
      const content = src(file);
      expect(content, `${file} should paint bg-overlay`).toContain("bg-overlay");
      expect(content, `${file} still has the old background scrim`).not.toContain("bg-background/70");
      expect(content, `${file} still has a black scrim`).not.toContain("bg-black/80");
    }
  });
});

describe("the popup PANEL itself stays opaque", () => {
  it("paints every panel with the solid popover token", () => {
    expect(src("components/futures/TelegramSheet.tsx")).toContain("bg-popover bg-gradient-card");
  });

  it("keeps --popover fully opaque in both themes", () => {
    expect(light).toMatch(/--popover:\s*oklch\(0\.995 0\.006 199\)/);
    expect(dark).toMatch(/--popover:\s*oklch\(0\.215 0\.019 215\)/);
  });

  it("never lets the popup panel fall back to the translucent page background", () => {
    expect(src("components/futures/TelegramSheet.tsx")).not.toMatch(/translate-y-\[-50%\][^"]*bg-background/);
  });
});
