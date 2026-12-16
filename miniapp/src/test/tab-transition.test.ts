import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * Footer tab feedback (owner choice).
 *
 * There is NO bubble/highlight box any more: the selected tab is shown by its colour, and
 * switching tabs plays a short press-pop on the icon + label. The page CONTENT never animates.
 */
const appCss = readFileSync(path.resolve(__dirname, "../styles.css"), "utf8");
const navSource = readFileSync(
  path.resolve(__dirname, "../components/futures/BottomNav.tsx"),
  "utf8",
);

describe("footer tab feedback", () => {
  it("no longer renders a bubble or highlight box", () => {
    expect(navSource).not.toContain("nav-bubble");
    expect(appCss).not.toContain(".nav-bubble");
    expect(appCss).not.toContain("nav-bubble-settle");
  });

  it("still pops the selected icon", () => {
    expect(appCss).toContain(".nav-icon-pop");
    expect(appCss).toContain("@keyframes nav-icon-pop");
    const icon = appCss.slice(appCss.indexOf("@keyframes nav-icon-pop"));
    expect(icon).toMatch(/scale\(0\.7\)/);
    expect(icon).toMatch(/scale\(1\.22\)/);
    expect(navSource).toContain("nav-icon-pop");
  });

  it("still lifts the selected label", () => {
    expect(appCss).toContain(".nav-label-pop");
    expect(navSource).toContain("nav-label-pop");
  });

  it("keeps the active tab coloured (primary vs muted)", () => {
    expect(navSource).toContain("text-primary-ink");
    expect(navSource).toContain("text-subtle-foreground");
    // Active tab also gets the thicker stroke, same as before.
    expect(navSource).toMatch(/strokeWidth=\{on \? 2\.4 : 1\.8\}/);
  });

  it("no longer animates the page content", () => {
    expect(appCss).not.toContain(".tab-enter-fwd");
    expect(appCss).not.toContain(".tab-enter-back");
  });

  it("respects prefers-reduced-motion", () => {
    const reduced = appCss.slice(appCss.indexOf("@media (prefers-reduced-motion: reduce)"));
    expect(reduced).toContain(".nav-icon-pop");
    expect(reduced).toContain(".nav-label-pop");
    expect(reduced).toContain("animation: none");
  });
});
