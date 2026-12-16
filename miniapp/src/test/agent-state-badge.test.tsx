import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  AgentStateBadge,
  type AgentStateBadgeSize,
  type AgentStateBadgeSurface,
} from "@/components/futures/AgentStateBadge";
import type { AgentVisualState } from "@/lib/futures";

/**
 * Power badge spec (owner's final word).
 *
 * "cái badge status chỉ icon power là làm rõ chứ [không phải tô] nguyên cái badge".
 * So the DISC is always the plain surface it sits on, and ONLY the glyph carries state:
 *
 *  on      green glyph, heaviest stroke (3)
 *  off     muted glyph, stroke 2
 *  locked  faint glyph (subtle-foreground), stroke 2
 *
 * Stroke weight is the second channel so «on» and «off» remain distinguishable without colour.
 */
const STATES: AgentVisualState[] = ["on", "off", "locked"];
const SIZES: AgentStateBadgeSize[] = ["lg", "sm"];
const SURFACES: AgentStateBadgeSurface[] = ["card", "background"];

const VARIANT: Record<
  AgentStateBadgeSize,
  { badge: string; offset: [string, string]; icon: string; surface: Record<AgentStateBadgeSurface, string> }
> = {
  lg: {
    badge: "size-4.5",
    offset: ["-bottom-1", "-right-1"],
    icon: "size-3",
    surface: { card: "bg-card", background: "bg-background" },
  },
  sm: {
    badge: "size-4",
    offset: ["-bottom-0.5", "-right-0.5"],
    icon: "size-2.5",
    surface: { card: "bg-card", background: "bg-background" },
  },
};

const GLYPH: Record<AgentVisualState, string> = {
  on: "text-success",
  off: "text-muted-foreground",
  locked: "text-subtle-foreground",
};

const STROKE: Record<AgentVisualState, string> = { on: "3", off: "2", locked: "2" };

function renderBadge(
  state: AgentVisualState,
  surface: AgentStateBadgeSurface,
  size: AgentStateBadgeSize,
  placement?: "overlay" | "inline",
) {
  const view = render(
    <AgentStateBadge
      state={state}
      surface={surface}
      size={size}
      {...(placement === undefined ? {} : { placement })}
    />,
  );
  const badge = view.container.querySelector<HTMLElement>("[data-agent-state-badge]");
  expect(badge).not.toBeNull();
  return { view, badge: badge! };
}

describe("AgentStateBadge — only the glyph carries the state", () => {
  it("paints size, offsets and the solid surface disc for every combination", () => {
    for (const surface of SURFACES) {
      for (const size of SIZES) {
        for (const state of STATES) {
          const { view, badge } = renderBadge(state, surface, size);
          const variant = VARIANT[size];

          expect(badge).toHaveAttribute("data-agent-state-badge", state);
          expect(badge).toHaveClass("grid");
          expect(badge).toHaveClass("place-items-center");
          expect(badge).toHaveClass("rounded-full");
          expect(badge).toHaveClass(variant.badge);
          // The disc is the plain surface — identical in all three states.
          expect(badge).toHaveClass(variant.surface[surface]);
          expect(badge).toHaveClass("absolute");
          expect(badge).toHaveClass(variant.offset[0]);
          expect(badge).toHaveClass(variant.offset[1]);
          expect(badge).toHaveAttribute("aria-hidden", "true");

          const icon = badge.querySelector("svg");
          expect(icon).not.toBeNull();
          expect(icon!.getAttribute("class")).toContain(variant.icon);
          expect(icon!.getAttribute("stroke")).toBe("currentColor");
          expect(icon!.getAttribute("class")).not.toContain("text-");

          view.unmount();
        }
      }
    }
  });

  it("keeps the badge background identical across states — no tinted disc", () => {
    for (const surface of SURFACES) {
      const bg = STATES.map((state) => {
        const { view, badge } = renderBadge(state, surface, "lg");
        const tokens = Array.from(badge.classList)
          .filter((t) => t.startsWith("bg-"))
          .sort();
        view.unmount();
        return tokens;
      });
      expect(bg[0]).toEqual([VARIANT.lg.surface[surface]]);
      expect(bg[0]).toEqual(bg[1]);
      expect(bg[0]).toEqual(bg[2]);
    }
  });

  it("changes ONLY the glyph colour between the three states", () => {
    for (const size of SIZES) {
      for (const state of STATES) {
        const { view, badge } = renderBadge(state, "card", size);
        const textTokens = Array.from(badge.classList).filter((t) => t.startsWith("text-"));
        expect(textTokens).toEqual([GLYPH[state]]);
        view.unmount();
      }
    }
  });

  it("makes 'on' green and keeps off/locked out of the green", () => {
    const on = renderBadge("on", "card", "lg").badge;
    const off = renderBadge("off", "card", "lg").badge;
    const locked = renderBadge("locked", "card", "lg").badge;

    expect(on).toHaveClass("text-success");
    expect(off).not.toHaveClass("text-success");
    expect(locked).not.toHaveClass("text-success");
  });

  it("still separates off from locked by glyph colour", () => {
    const off = renderBadge("off", "card", "lg").badge;
    const locked = renderBadge("locked", "card", "lg").badge;
    expect(off).toHaveClass("text-muted-foreground");
    expect(locked).toHaveClass("text-subtle-foreground");
    expect(off.className).not.toBe(locked.className);
  });

  it("thickens the running glyph so the state reads without colour", () => {
    for (const state of STATES) {
      const { view, badge } = renderBadge(state, "card", "lg");
      expect(badge.querySelector("svg")!.getAttribute("stroke-width")).toBe(STROKE[state]);
      view.unmount();
    }
    expect(Number(STROKE.on)).toBeGreaterThan(Number(STROKE.off));
  });

  it("drops the absolute offsets for a flex-child call site", () => {
    for (const size of SIZES) {
      const { view, badge } = renderBadge("on", "background", size, "inline");
      expect(badge).not.toHaveClass("absolute");
      expect(badge).toHaveClass(VARIANT[size].badge);
      expect(badge).toHaveClass("bg-background");
      expect(badge).toHaveClass("text-success");
      expect(badge).toHaveClass("shrink-0");
      view.unmount();
    }
  });

  it("gives the 52px and 40px avatars their own variants", () => {
    const lg = renderBadge("on", "card", "lg").badge;
    const sm = renderBadge("on", "background", "sm").badge;

    expect(lg).toHaveClass("size-4.5");
    expect(lg).not.toHaveClass("size-4");
    expect(lg.querySelector("svg")!.getAttribute("class")).toContain("size-3");

    expect(sm).toHaveClass("size-4");
    expect(sm).not.toHaveClass("size-4.5");
    expect(sm.querySelector("svg")!.getAttribute("class")).toContain("size-2.5");
  });
});
