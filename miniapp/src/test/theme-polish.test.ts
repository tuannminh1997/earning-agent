import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * Three complaints from the owner, pinned so they cannot come back:
 *
 *  1. "mùa trắng trắng quá" — the cards were pure white panels on the aqua page.
 *     Every card now carries the SAME aqua blend the "Số dư khả dụng" panel uses.
 *  2. "các icon power nhìn không khác gì giữa enable và disable" — the Power badge used to
 *     change only the glyph colour on one solid disc.
 *  3. "cái badge của title là Hoạt động cũng y chang" — the two chip states were pale tints.
 */
const src = (p: string) => readFileSync(path.resolve(__dirname, "..", p), "utf8");
const css = src("styles.css");

const CARD_FILES = [
  "components/futures/PerformancePage.tsx",
  "components/futures/SettingsPage.tsx",
  "components/futures/AgentCard.tsx",
  "components/futures/PortfolioCard.tsx",
  "components/futures/TelegramSheet.tsx",
];

describe("no flat white cards left on any page", () => {
  it("defines ONE shared card blend token for both themes", () => {
    expect(css).toContain("--gradient-card:");
    // It must exist in the light block AND in .dark.
    const light = css.slice(css.indexOf(":root {"), css.indexOf(".dark {"));
    const dark = css.slice(css.indexOf(".dark {"), css.indexOf("@layer base"));
    expect(light).toContain("--gradient-card:");
    expect(dark).toContain("--gradient-card:");
    expect(css).toContain("@utility bg-gradient-card");
  });

  it("softens the card fill so it is part of the aqua family, not white", () => {
    const light = css.slice(css.indexOf(":root {"), css.indexOf(".dark {"));
    const card = light.match(/--card:\s*oklch\(([\d.]+)\s+([\d.]+)/);
    expect(card).toBeTruthy();
    // Pure white was 0.995/0.003. The card must now carry real aqua chroma.
    expect(Number(card?.[2])).toBeGreaterThan(0.015);
    expect(Number(card?.[1])).toBeLessThan(0.98);
  });

  it("applies the blend to every card surface, including the PnL detail page", () => {
    for (const file of CARD_FILES) {
      const content = src(file);
      // Strip comments first: AgentCard explains the badge disc in prose and that mention
      // is not a card class.
      const code = content
        .replace(/\/\*[\s\S]*?\*\//g, "")
        .replace(/^\s*\/\/.*$/gm, "")
        .replace(/\{\/\*[\s\S]*?\*\/\}/g, "");
      // Cards are either bg-card panels or the sheet's bg-popover panel.
      const cards = code.match(/(?:bg-card|bg-popover)[^"'`]*/g) ?? [];
      expect(cards.length, `${file} should have at least one card surface`).toBeGreaterThan(0);
      for (const card of cards) {
        expect(card, `${file}: a card panel lost its aqua blend`).toContain("bg-gradient-card");
      }
    }
  });

  it("keeps the PnL detail page's summary, stat boxes and coin table blended", () => {
    const page = src("components/futures/PerformancePage.tsx");
    const blended = page.match(/bg-card bg-gradient-card/g) ?? [];
    // Summary card + coin table + the Stat boxes (4 stat tiles share one component).
    expect(blended.length).toBeGreaterThanOrEqual(2);
    expect(page).toContain("rounded-2xl border border-border bg-card bg-gradient-card p-4 shadow-card");
  });

  it("blends the settings sections and the bottom sheets", () => {
    expect(src("components/futures/SettingsPage.tsx")).toContain("bg-card bg-gradient-card");
    expect(src("components/futures/TelegramSheet.tsx")).toContain("bg-popover bg-gradient-card");
  });
});

describe("Power badge — only the glyph carries the state", () => {
  const badge = src("components/futures/AgentStateBadge.tsx");

  it("never tints the disc: the state lives on the glyph colour only", () => {
    // The owner: "cái badge status chỉ icon power là làm rõ chứ [không tô] nguyên cái badge".
    expect(badge).toContain('on: "text-success"');
    expect(badge).toContain('off: "text-muted-foreground"');
    expect(badge).toContain('locked: "text-subtle-foreground"');
    expect(badge).not.toContain("bg-success text-white");
    expect(badge).not.toContain("bg-surface-2 text-muted-foreground");
    expect(badge).not.toContain("bg-muted/40");
  });

  it("keeps the disc on the plain surface in every state", () => {
    expect(badge).toContain('card: "bg-card"');
    expect(badge).toContain('background: "bg-background"');
  });

  it("still thickens the running glyph so on/off differ without colour", () => {
    expect(badge).toContain("on: 3");
    expect(badge).toContain("off: 2");
  });
});

describe("workforce status chip — Hoạt động vs Tạm dừng", () => {
  const dash = src("components/futures/TradingDashboard.tsx");

  it("stays a plain pill and lets the glyph + text colour carry the state", () => {
    expect(dash).toContain('"border-success/45 bg-card text-success"');
    expect(dash).toContain('"border-border-strong bg-card text-muted-foreground"');
  });

  it("never fills the whole chip with a solid block of colour", () => {
    expect(dash).not.toContain('"border-transparent bg-success text-white"');
    expect(dash).not.toContain("bg-primary/10 text-primary-ink");
  });
});
