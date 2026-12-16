import { describe, expect, it } from "vitest";
import { activatedAgentCount, agentQuota } from "@/lib/futures";

/**
 * The "x/y" counters ("Chọn nhân viên" chip + the sheet's «Đang chọn x/y nhân viên»)
 * must count against the agents the ADMIN activated — the same `agent_count`
 * ceiling `agentActivated()` uses for the three-way state — never the roster.
 */
describe("activatedAgentCount", () => {
  it("is the admin's activation ceiling, capped by the roster", () => {
    // 5 rows in the payload, the admin activated 2 → 2, not 5.
    expect(activatedAgentCount(5, 2)).toBe(2);
    // A ceiling larger than the roster cannot invent agents.
    expect(activatedAgentCount(1, 2)).toBe(1);
    expect(activatedAgentCount(5, 99)).toBe(5);
  });

  it("counts the whole roster while the admin limit is unknown", () => {
    expect(activatedAgentCount(5)).toBe(5);
    expect(activatedAgentCount(3, undefined)).toBe(3);
  });

  it("never goes negative or fractional", () => {
    expect(activatedAgentCount(0, 2)).toBe(0);
    expect(activatedAgentCount(5, 0)).toBe(0);
    expect(activatedAgentCount(5, -3)).toBe(0);
    expect(activatedAgentCount(5, Number.NaN)).toBe(5);
    expect(activatedAgentCount(Number.NaN, 2)).toBe(0);
  });
});

describe("agentQuota", () => {
  it("paints 1/2 for a 5-agent roster with 2 activated agents (the reported bug)", () => {
    expect(agentQuota(1, 5, 2)).toEqual({ active: 1, total: 2 });
  });

  it("keeps the edge cases", () => {
    // One activated agent, one running.
    expect(agentQuota(1, 1, 2)).toEqual({ active: 1, total: 1 });
    // Two activated agents, none running.
    expect(agentQuota(0, 5, 2)).toEqual({ active: 0, total: 2 });
    // Unknown limit → the whole roster, as before.
    expect(agentQuota(1, 5)).toEqual({ active: 1, total: 5 });
  });

  it("clamps the numerator to the denominator, so it never reads 5/2 or 6/5", () => {
    expect(agentQuota(5, 5, 2)).toEqual({ active: 2, total: 2 });
    expect(agentQuota(6, 5, 2)).toEqual({ active: 2, total: 2 });
    expect(agentQuota(6, 5, 5)).toEqual({ active: 5, total: 5 });
    // A negative / broken count can never paint "-1/5".
    expect(agentQuota(-1, 5, 2)).toEqual({ active: 0, total: 2 });
  });
});
