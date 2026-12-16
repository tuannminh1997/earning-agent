import { describe, expect, it } from "vitest";
import { agentActivated, agentVisualState, type Agent } from "@/lib/futures";

/**
 * The three agent states the owner must be able to tell apart at a glance:
 * A = activated by the admin + ON, B = activated by the admin + switched OFF by the
 * owner, C = NOT activated by the admin (locked). One helper decides all three, so the
 * "Chọn nhân viên" sheet, the slider strip and the card cannot drift apart again.
 */
const on: Pick<Agent, "enabled"> = { enabled: true };
const off: Pick<Agent, "enabled"> = { enabled: false };
const neverActivated: Pick<Agent, "enabled"> = { enabled: false };

describe("agentVisualState", () => {
  it("returns the three states for the three fixtures", () => {
    // A — activated + ON.
    expect(agentVisualState(on, true)).toBe("on");
    // B — activated but turned OFF by the owner (still past the admin gate).
    expect(agentVisualState(off, true)).toBe("off");
    // C — the admin never activated it.
    expect(agentVisualState(neverActivated, false)).toBe("locked");
  });

  it("treats an agent past the admin limit as locked even if the payload says enabled", () => {
    // A stale/locked row must never be painted as a live agent.
    expect(agentVisualState({ enabled: true }, false)).toBe("locked");
  });

  it("defaults to activated, so only the admin limit can produce «locked»", () => {
    expect(agentVisualState(on)).toBe("on");
    expect(agentVisualState(off)).toBe("off");
  });
});

describe("agentActivated", () => {
  it("locks nothing while the admin limit is unknown", () => {
    expect(agentActivated(0)).toBe(true);
    expect(agentActivated(9)).toBe(true);
    expect(agentActivated(9, undefined)).toBe(true);
  });

  it("activates the first N agents only (positional admin limit)", () => {
    expect(agentActivated(0, 2)).toBe(true);
    expect(agentActivated(1, 2)).toBe(true);
    expect(agentActivated(2, 2)).toBe(false);
    expect(agentActivated(5, 2)).toBe(false);
  });
});
