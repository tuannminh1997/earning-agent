import { fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The dashboard's navigator/router surface.
vi.mock("@tanstack/react-router", () => ({ useNavigate: () => vi.fn() }));
// Keep the test cheap: the carousel strip, the drawer and the bottom nav are not
// under test here — the header chip and the «Chọn nhân viên» sheet ARE.
vi.mock("@/components/futures/BottomNav", () => ({ BottomNav: () => null }));
vi.mock("@/components/futures/AgentSlider", () => ({ AgentSlider: () => null }));
vi.mock("@/components/futures/ConfigDrawer", () => ({ ConfigDrawer: () => null }));

// The admin's `agent_count` is what the counter must follow. Mutable so each test
// can set the activation ceiling the dashboard reads at mount.
const settings = vi.hoisted(() => ({ agent_count: 2 as number | undefined }));
vi.mock("@/components/futures/SettingsPage", () => ({
  getCachedSettings: () => ({ agent_count: settings.agent_count }),
  prefetchSettings: () => Promise.resolve({ agent_count: settings.agent_count }),
}));

import { TradingDashboard } from "@/components/futures/TradingDashboard";
import type { Agent } from "@/lib/futures";

const base: Agent = {
  id: "a1",
  name: "NiNi",
  avatar: "data:image/gif;base64,R0lGODlhAQABAAAAACw=",
  enabled: false,
  lastScan: "—",
  state: "Nghỉ ngơi",
  coin: "BNB",
  leverage: 20,
  volume: 100,
  tpRatio: 50,
  position: null,
  configured: true,
};

/** A 5-row roster — the payload shape that used to make the counter read "x/5". */
const roster: Agent[] = ["a1", "a2", "a3", "a4", "a5"].map((id, index) => ({
  ...base,
  id,
  name: `Agent ${index + 1}`,
  coin: ["BNB", "ETH", "BTC", "SOL", "XRP"][index]!,
  // Only the FIRST agent is switched on: the admin activated 2 (agent_count = 2).
  enabled: index === 0,
}));

function mount(agents: Agent[]) {
  return render(<TradingDashboard market="futures" initialAgents={agents} />);
}

/** The quota chip inside the header's «Chọn nhân viên» button. */
function headerChip(container: HTMLElement): HTMLElement {
  const button = Array.from(container.querySelectorAll("button")).find((element) =>
    element.textContent?.includes("Chọn nhân viên"),
  );
  if (!button) throw new Error("no «Chọn nhân viên» button on the dashboard");
  const chip = button.querySelector<HTMLElement>("span.num");
  if (!chip) throw new Error("the «Chọn nhân viên» button has no quota chip");
  return chip;
}

function openSheet(view: ReturnType<typeof mount>) {
  fireEvent.click(view.getByRole("button", { name: /Chọn nhân viên/ }));
}

/** How many "x/y" counters the page paints — header chip + sheet line. */
function counters(container: HTMLElement): string[] {
  const chip = headerChip(container).textContent?.replace(/\s+/g, "") ?? "";
  const sheet = container.querySelector("p.eyebrow")?.textContent?.replace(/\s+/g, " ") ?? "";
  return [chip, sheet];
}

beforeEach(() => {
  settings.agent_count = 2;
  // No snapshot may overwrite `initialAgents`: every read fails, so the mount keeps
  // exactly the roster the test handed in.
  vi.stubGlobal(
    "fetch",
    vi.fn(() =>
      Promise.resolve({
        ok: false,
        headers: { get: () => "" },
        json: async () => ({}),
      }),
    ),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("«Chọn nhân viên» quota counter", () => {
  it("renders 1/2 for a 5-agent roster where the admin activated 2 (header AND sheet)", () => {
    const view = mount(roster);

    // Header chip — activated denominator, not `agents.length`.
    expect(headerChip(view.container)).toHaveTextContent(/^1\/2$/);
    expect(headerChip(view.container).textContent).not.toMatch(/\/\s*5/);

    openSheet(view);

    // The sheet's own counter line and the header now agree, character for character.
    const sheetCounter = view.getByText(/Đang chọn/);
    expect(sheetCounter).toHaveTextContent(/Đang chọn\s*1\s*\/\s*2\s*nhân viên/);
    expect(counters(view.container)).toEqual(["1/2", "Đang chọn 1/2 nhân viên"]);

    // Nothing anywhere on the page still counts against the 5-row roster.
    expect(view.container.textContent).not.toMatch(/\d+\s*\/\s*5/);
  });

  it("still renders 1/1 when the roster holds exactly one activated agent", () => {
    settings.agent_count = 2;
    const view = mount(roster.slice(0, 1));

    expect(headerChip(view.container)).toHaveTextContent(/^1\/1$/);

    openSheet(view);
    expect(view.getByText(/Đang chọn/)).toHaveTextContent(/Đang chọn\s*1\s*\/\s*1\s*nhân viên/);
    expect(view.container.textContent).not.toMatch(/\d+\s*\/\s*2/);
  });

  it("still renders 0/2 when the admin activated 2 but nothing is switched on", () => {
    const view = mount(roster.map((agent) => ({ ...agent, enabled: false })));

    expect(headerChip(view.container)).toHaveTextContent(/^0\/2$/);

    openSheet(view);
    expect(view.getByText(/Đang chọn/)).toHaveTextContent(/Đang chọn\s*0\s*\/\s*2\s*nhân viên/);
    expect(counters(view.container)).toEqual(["0/2", "Đang chọn 0/2 nhân viên"]);
  });

  it("falls back to the whole roster while the admin limit is unknown", () => {
    settings.agent_count = undefined;
    const view = mount(roster);

    expect(headerChip(view.container)).toHaveTextContent(/^1\/5$/);
    openSheet(view);
    expect(view.getByText(/Đang chọn/)).toHaveTextContent(/Đang chọn\s*1\s*\/\s*5\s*nhân viên/);
  });
});
