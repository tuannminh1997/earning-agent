import { describe, expect, it } from "vitest";
import {
  adminUserError,
  clampAgentCount,
  MAX_AGENT_COUNT,
  MIN_AGENT_COUNT,
} from "@/lib/admin";

describe("admin controls", () => {
  it("limits activated agents to the requested range of 1 through 5", () => {
    expect(MIN_AGENT_COUNT).toBe(1);
    expect(MAX_AGENT_COUNT).toBe(5);
    expect(clampAgentCount(0)).toBe(1);
    expect(clampAgentCount(6)).toBe(5);
    expect(clampAgentCount(3)).toBe(3);
  });

  it("shows the requested error when the backend says a user does not exist", () => {
    expect(adminUserError({ error: "user_not_found" }, 404)).toBe("User không tồn tại.");
    expect(adminUserError({ message: "User does not exist" }, 400)).toBe("User không tồn tại.");
  });
});
