import { fireEvent, render } from "@testing-library/react";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { AgentSlider } from "@/components/futures/AgentSlider";
import type { Agent } from "@/lib/futures";

/** jsdom has no layout engine: the strip's "keep the selected avatar visible" scroll is a no-op. */
beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
  // embla-carousel (the slide deck under the strip) needs one to boot.
  class IntersectionObserverStub {
    root = null;
    rootMargin = "";
    thresholds: number[] = [];
    observe() {}
    unobserve() {}
    disconnect() {}
    takeRecords() {
      return [];
    }
  }
  Object.defineProperty(globalThis, "IntersectionObserver", {
    writable: true,
    configurable: true,
    value: IntersectionObserverStub,
  });
});

const base: Agent = {
  id: "nini",
  name: "NiNi",
  avatar: "data:image/gif;base64,R0lGODlhAQABAAAAACw=",
  enabled: true,
  lastScan: "—",
  state: "Đang quét",
  coin: "BNB",
  leverage: 20,
  volume: 100,
  tpRatio: 50,
  position: null,
  configured: true,
};

/** A — activated + ON · B — activated + turned OFF by the owner · C — never activated. */
const agents: Agent[] = [
  { ...base, id: "nini", name: "NiNi" },
  { ...base, id: "bobo", name: "BoBo", enabled: false, state: "Nghỉ ngơi" },
  { ...base, id: "coco", name: "CoCo", enabled: false, state: "Nghỉ ngơi" },
];

/** `maxAgents` is the admin activation limit: agents past it are NOT activated (locked). */
function renderSlider(maxAgents?: number) {
  const view = render(
    <AgentSlider
      agents={agents}
      market="futures"
      onEdit={vi.fn()}
      {...(maxAgents === undefined ? {} : { maxAgents })}
    />,
  );
  const tabs = view.getAllByRole("tab");
  return { ...view, tabs };
}

/**
 * The colours of the OLD status dot. They must be gone as *tokens* — a substring check
 * would keep passing on the `bg-long/12` state chip, which is a label, not a dot.
 */
const OLD_DOT_CLASSES = [
  "bg-subtle-foreground",
  "bg-scan",
  "bg-pending",
  "bg-locked",
  "bg-long",
  "bg-short",
];

function dotsIn(root: Element): Element[] {
  return Array.from(root.querySelectorAll("*")).filter((el) =>
    OLD_DOT_CLASSES.some((token) => el.classList.contains(token)),
  );
}

function badgeIn(tab: HTMLElement): HTMLElement {
  const badge = tab.querySelector<HTMLElement>("[data-agent-state-badge]");
  expect(badge).not.toBeNull();
  return badge!;
}

describe("AgentSlider icon strip — three-way agent state", () => {
  it("marks the three states distinctly on the icons", () => {
    const { tabs } = renderSlider(2);

    expect(tabs.map((tab) => tab.getAttribute("data-state"))).toEqual(["on", "off", "locked"]);
  });

  it("does NOT dim the agent the owner switched off (only the admin-locked one)", () => {
    const { tabs } = renderSlider(2);
    const offImage = tabs[1]!.querySelector("img")!;
    const lockedImage = tabs[2]!.querySelector("img")!;

    // B keeps the full-contrast avatar…
    expect(offImage.className).not.toContain("grayscale");
    expect(offImage.className).not.toContain("opacity-60");
    // …while C keeps today's dimmed/grayscale treatment.
    expect(lockedImage.className).toContain("grayscale");
    expect(lockedImage.className).toContain("opacity-60");
  });

  it("paints the round Power badge in green for «on», muted for «off» and «locked»", () => {
    const { tabs } = renderSlider(2);
    const onBadge = badgeIn(tabs[0]!);
    const offBadge = badgeIn(tabs[1]!);
    const lockedBadge = badgeIn(tabs[2]!);

    // ON — the disc is the plain page surface; ONLY the glyph is green.
    expect(onBadge).toHaveAttribute("data-agent-state-badge", "on");
    expect(onBadge).toHaveAttribute("title", "Đang bật");
    expect(onBadge).toHaveAttribute("aria-hidden", "true");
    expect(onBadge.className).toContain("bg-background");
    expect(onBadge.className).not.toContain("bg-success");
    expect(onBadge.className).toContain("text-success");
    expect(onBadge.querySelector("svg")).not.toBeNull();

    // OFF — the same disc, muted glyph.
    expect(offBadge).toHaveAttribute("data-agent-state-badge", "off");
    expect(offBadge).toHaveAttribute("title", "Đang tắt");
    expect(offBadge.className).toContain("bg-background");
    expect(offBadge.className).toContain("text-muted-foreground");
    expect(offBadge.className).not.toContain("text-success");

    // LOCKED — the same disc with the faintest glyph.
    expect(lockedBadge).toHaveAttribute("data-agent-state-badge", "locked");
    expect(lockedBadge).toHaveAttribute("title", "Chưa kích hoạt");
    expect(lockedBadge.className).toContain("bg-background");
    expect(lockedBadge.className).toContain("text-subtle-foreground");
    expect(lockedBadge.className).not.toBe(offBadge.className);
  });

  it("anchors the Power badge at the ring wrapper's bottom-right corner", () => {
    const { tabs } = renderSlider(2);
    const badge = badgeIn(tabs[0]!);
    const tokens = (el: Element) => Array.from(el.classList);

    // The SMALL variant: `size-4` disc on the 40px avatar, solid page surface, no border.
    expect(badge).toHaveClass("size-4");
    expect(badge).toHaveClass("rounded-full");
    expect(badge).toHaveClass("grid");
    expect(badge).toHaveClass("place-items-center");
    expect(badge).toHaveClass("bg-background");
    expect(tokens(badge)).not.toContain("border-2");
    expect(tokens(badge)).not.toContain("border-background");
    expect(tokens(badge)).not.toContain("border-card");
    // THE placement: the ring wrapper's bottom-right corner.
    expect(tokens(badge)).toContain("absolute");
    expect(tokens(badge)).toContain("-bottom-0.5");
    expect(tokens(badge)).toContain("-right-0.5");
    // …never the rejected inside-the-circle variants, and never the 52px offsets.
    for (const rejected of [
      "inset-0",
      "inset-0.5",
      "bottom-1.5",
      "right-1.5",
      "-bottom-1",
      "-right-1",
    ]) {
      expect(tokens(badge)).not.toContain(rejected);
    }

    // A DIRECT child of the ring wrapper — no extra positioning wrapper in between.
    const host = badge.parentElement!;
    expect(tokens(host)).toContain("relative");
    expect(tokens(host)).toContain("shrink-0");
    expect(tokens(host)).toContain("rounded-full");
    expect(tokens(host)).toContain("p-0.5");
    expect(tokens(host)).not.toContain("absolute");
    expect(tokens(host)).not.toContain("inset-0.5");
    expect(host.querySelector("img")).not.toBeNull();
    // The strip keeps its existing 40px avatar.
    const avatar = host.querySelector("img")!;
    expect(avatar).toHaveClass("size-10");
    expect(avatar).toHaveClass("rounded-full");
    // Nothing reserves room below the wrapper for the badge.
    expect(host.className).not.toContain("mb-1");
    // One glyph, the small variant; a running agent strokes heavier (3) than inactive (2).
    const icon = badge.querySelector("svg")!;
    expect(icon.getAttribute("class")).toContain("size-2.5");
    expect(icon.getAttribute("stroke-width")).toBe("3");
  });

  it("leaves no status dot on the strip — every icon carries exactly one badge", () => {
    const { tabs } = renderSlider(2);

    for (const tab of tabs) {
      expect(tab.querySelectorAll("[data-agent-state-badge]")).toHaveLength(1);
      // Old dot classes gone, and no leftover dot-sized circle next to the avatar.
      expect(dotsIn(tab)).toHaveLength(0);
      expect(tab.querySelector("span.size-3.rounded-full")).toBeNull();
    }
  });

  it("keeps the selected/focus ring behaviour (accent on the selected icon only)", () => {
    const { tabs } = renderSlider(2);

    expect(tabs[0]).toHaveAttribute("aria-selected", "true");
    expect(tabs[1]).toHaveAttribute("aria-selected", "false");
    expect(tabs[0]!.querySelector("span.relative")!.className).toContain("bg-primary");
    expect(tabs[1]!.querySelector("span.relative")!.className).toContain("bg-border-strong");
  });

  it("locks nothing while the admin limit is unknown", () => {
    const { tabs } = renderSlider();

    expect(tabs.map((tab) => tab.getAttribute("data-state"))).toEqual(["on", "off", "off"]);
    expect(tabs[2]!.querySelector("img")!.className).not.toContain("grayscale");
  });

  it("disables admin-locked tabs and omits locked cards/dots so only on/off agents can be selected or swiped", () => {
    const view = renderSlider(2);
    const { tabs } = view;

    // Activated agents ("on" / "off") are enabled; admin-disabled ("locked") is disabled.
    expect(tabs[0]).toBeEnabled();
    expect(tabs[1]).toBeEnabled();
    expect(tabs[2]).toBeDisabled();
    expect(tabs[2]).toHaveAttribute("aria-selected", "false");

    // Clicking the locked tab cannot select it.
    fireEvent.click(tabs[2]!);
    expect(tabs[2]).toHaveAttribute("aria-selected", "false");
    expect(tabs[0]).toHaveAttribute("aria-selected", "true");

    // Only the 2 admin-activated slides ("on" + "off") exist in the swipeable carousel and dots.
    const slides = view.container.querySelectorAll('[aria-roledescription="slide"]');
    expect(slides).toHaveLength(2);
    expect(view.getByLabelText("Xem NiNi")).toBeInTheDocument();
    expect(view.getByLabelText("Xem BoBo")).toBeInTheDocument();
    expect(view.queryByLabelText("Xem CoCo")).toBeNull();
  });
});
