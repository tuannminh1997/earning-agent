import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";
import { cn } from "@/lib/utils";

/**
 * The real bug behind "cái nền của cái popup vẫn trong suốt".
 *
 * `cn()` is tailwind-merge. Its default class table knew `bg-card` / `bg-popover` (background
 * COLOUR) but not our custom `bg-gradient-card` (background IMAGE), so it sorted the gradient into
 * the same group and DELETED the solid fill that came before it:
 *
 *     cn("bg-popover bg-gradient-card")  ->  "bg-gradient-card"
 *
 * The panel was left with a translucent-looking gradient and no opaque background, so the page
 * behind it showed through. These tests fail against the stock merge table — that is the point.
 */
const src = (p: string) => readFileSync(path.resolve(__dirname, "..", p), "utf8");

describe("cn() keeps the solid colour underneath a gradient utility", () => {
  it("does not drop bg-popover when a gradient utility follows it", () => {
    expect(cn("bg-popover bg-gradient-card")).toBe("bg-popover bg-gradient-card");
  });

  it("does not drop bg-card on any card that carries the shared wash", () => {
    expect(cn("bg-card bg-gradient-card")).toBe("bg-card bg-gradient-card");
  });

  it("keeps the order-independent result for every gradient utility", () => {
    for (const grad of ["bg-gradient-card", "bg-gradient-brand", "bg-gradient-hero"]) {
      const out = cn(`bg-popover ${grad}`);
      expect(out, `${grad} swallowed the fill`).toContain("bg-popover");
      expect(out, `${grad} was dropped`).toContain(grad);
    }
  });

  it("still merges conflicting colours and conflicting gradients normally", () => {
    // The fix must not disable merging — only stop it confusing the two groups.
    expect(cn("bg-card bg-popover")).toBe("bg-popover");
    expect(cn("bg-gradient-card bg-gradient-hero")).toBe("bg-gradient-hero");
    // Unrelated utilities keep merging as before.
    expect(cn("p-2 p-4")).toBe("p-4");
  });

  it("registers the custom utilities in the bg-image group, not bg-color", () => {
    const utils = src("lib/utils.ts");
    expect(utils).toContain("extendTailwindMerge");
    expect(utils).toContain('"bg-image": ["bg-gradient-card"');
  });
});

describe("every popup panel really declares an opaque fill plus the wash", () => {
  it("keeps both classes in source order so the merge cannot drop the fill", () => {
    for (const [file, fill] of [
      ["components/futures/TelegramSheet.tsx", "bg-popover"],
      ["components/futures/AgentCard.tsx", "bg-card"],
      ["components/futures/PortfolioCard.tsx", "bg-card"],
      ["components/futures/PerformancePage.tsx", "bg-card"],
    ] as const) {
      const content = src(file);
      const m = content.match(new RegExp(`${fill} bg-gradient-card`));
      expect(m, `${file} must declare \`${fill} bg-gradient-card\``).not.toBeNull();
    }
  });
});
