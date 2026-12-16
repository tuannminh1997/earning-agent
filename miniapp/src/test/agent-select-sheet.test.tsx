import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AgentSelectSheet } from "@/components/futures/AgentSelectSheet";
import type { Agent } from "@/lib/futures";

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
  { ...base, id: "bobo", name: "BoBo", coin: "ETH", enabled: false, state: "Nghỉ ngơi" },
  { ...base, id: "coco", name: "CoCo", coin: "BTC", enabled: false, state: "Nghỉ ngơi" },
];

function renderSheet() {
  const view = render(
    <AgentSelectSheet
      agents={agents}
      draft={{}}
      open
      dirty={false}
      maxAgents={2}
      onOpenChange={vi.fn()}
      onToggle={vi.fn()}
      onSave={vi.fn()}
    />,
  );
  // The rows are the only `div[data-state]`; the switches are buttons with their own
  // data-state (checked/unchecked), so they must not be collected here.
  const rows = Array.from(view.container.querySelectorAll<HTMLElement>("div[data-state]"));
  return { ...view, rows };
}

/** The colours of the OLD status dot — gone as *tokens* (a `bg-long/12` chip is a label). */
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

function badgeIn(row: HTMLElement): HTMLElement {
  const badge = row.querySelector<HTMLElement>("[data-agent-state-badge]");
  expect(badge).not.toBeNull();
  return badge!;
}

describe("AgentSelectSheet — the reference design for the three agent states", () => {
  it("renders nothing while closed", () => {
    const view = render(
      <AgentSelectSheet
        agents={agents}
        draft={{}}
        open={false}
        dirty={false}
        onOpenChange={vi.fn()}
        onToggle={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    expect(view.container).toBeEmptyDOMElement();
  });

  it("labels the three rows on → off → locked", () => {
    const { rows } = renderSheet();

    expect(rows.map((row) => row.dataset["state"])).toEqual(["on", "off", "locked"]);
  });

  it("dims ONLY the row the admin never activated", () => {
    const { rows } = renderSheet();

    expect(rows[1]!.className).not.toContain("opacity-40");
    expect(rows[1]!.className).not.toContain("grayscale");
    expect(rows[2]!.className).toContain("opacity-40");
    expect(rows[2]!.className).toContain("grayscale");
  });

  it("says «Chưa kích hoạt» for the locked row and keeps the config line for a turned-off one", () => {
    const view = renderSheet();

    // The row's own label says it (the badge next to the name is aria-hidden decoration).
    expect(view.getAllByText("Chưa kích hoạt")).toHaveLength(1);
    // B still shows what the agent trades — it is configured, just switched off.
    expect(view.getByText("ETH · x20")).toBeInTheDocument();
    expect(view.queryByText("BTC · x20")).toBeNull();
  });

  it("paints the round Power badge per state: green for «on», muted for «off» and «locked»", () => {
    const { rows } = renderSheet();
    const onBadge = badgeIn(rows[0]!);
    const offBadge = badgeIn(rows[1]!);
    const lockedBadge = badgeIn(rows[2]!);

    // ON — the disc is the plain row surface; ONLY the glyph is green.
    expect(onBadge).toHaveAttribute("data-agent-state-badge", "on");
    expect(onBadge).toHaveAttribute("title", "Đang bật");
    expect(onBadge).toHaveAttribute("aria-hidden", "true");
    expect(onBadge.className).toContain("bg-card");
    expect(onBadge.className).not.toContain("bg-success");
    expect(onBadge.className).toContain("text-success");
    expect(onBadge.querySelector("svg")).not.toBeNull();
    expect(onBadge.querySelector("svg")!.getAttribute("stroke-width")).toBe("3");
    // A flex child of the name row — NOT an avatar overlay, so no absolute offsets.
    expect(onBadge.className).not.toContain("absolute");

    // OFF — the same disc, muted glyph.
    expect(offBadge).toHaveAttribute("data-agent-state-badge", "off");
    expect(offBadge).toHaveAttribute("title", "Đang tắt");
    expect(offBadge.className).toContain("bg-card");
    expect(offBadge.className).toContain("text-muted-foreground");
    expect(offBadge.className).not.toContain("text-success");

    // LOCKED — the same disc with the faintest glyph.
    expect(lockedBadge).toHaveAttribute("data-agent-state-badge", "locked");
    expect(lockedBadge).toHaveAttribute("title", "Chưa kích hoạt");
    expect(lockedBadge.className).toContain("bg-card");
    expect(lockedBadge.className).toContain("text-subtle-foreground");
    expect(lockedBadge.className).not.toBe(offBadge.className);
  });

  it("leaves no status dot in the list — one badge per row", () => {
    const { rows } = renderSheet();

    for (const row of rows) {
      expect(row.querySelectorAll("[data-agent-state-badge]")).toHaveLength(1);
      expect(dotsIn(row)).toHaveLength(0);
      expect(row.querySelector("span.size-1\\.5.rounded-full")).toBeNull();
    }
  });

  it("keeps the switch usable-and-off for B, disabled for C", () => {
    const view = renderSheet();

    const offSwitch = view.getByRole("switch", { name: "Bật/tắt BoBo" });
    expect(offSwitch).toBeEnabled();
    expect(offSwitch).toHaveAttribute("aria-checked", "false");

    const lockedSwitch = view.getByRole("switch", { name: "Bật/tắt CoCo" });
    expect(lockedSwitch).toBeDisabled();
    expect(lockedSwitch).toHaveAttribute("aria-checked", "false");
  });

  it("counts against the agents the ADMIN activated, not the whole roster", () => {
    const view = renderSheet();
    const counter = view.getByText(/Đang chọn/);

    // 3 rows in the payload, but the admin activated only 2 → the denominator is 2.
    expect(counter).toHaveTextContent(/Đang chọn\s*1\s*\/\s*2\s*nhân viên/);
    expect(counter.textContent).not.toMatch(/\/\s*3/);
  });

  it("renders 0/2 when nothing is switched on and 1/1 for a single activated agent", () => {
    const none: Agent[] = agents.map((agent) => ({ ...agent, enabled: false }));
    const off = render(
      <AgentSelectSheet
        agents={none}
        draft={{}}
        open
        dirty={false}
        maxAgents={2}
        onOpenChange={vi.fn()}
        onToggle={vi.fn()}
        onSave={vi.fn()}
      />,
    );
    expect(off.getByText(/Đang chọn/)).toHaveTextContent(/Đang chọn\s*0\s*\/\s*2\s*nhân viên/);
    off.unmount();

    // A one-row roster cannot be counted past its own size: 1/1, never 1/2.
    const single = render(
      <AgentSelectSheet
        agents={[agents[0]!]}
        draft={{}}
        open
        dirty={false}
        maxAgents={2}
        onOpenChange={vi.fn()}
        onToggle={vi.fn()}
        onSave={vi.fn()}
      />,
    );
    expect(single.getByText(/Đang chọn/)).toHaveTextContent(/Đang chọn\s*1\s*\/\s*1\s*nhân viên/);
  });

  it("clamps the draft count to the activated denominator (never 5/2 or 6/5)", () => {
    // A stale draft that still says "all 3 on" while only 2 agents are activated.
    const view = render(
      <AgentSelectSheet
        agents={agents}
        draft={{ nini: true, bobo: true, coco: true }}
        open
        dirty
        maxAgents={2}
        onOpenChange={vi.fn()}
        onToggle={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    expect(view.getByText(/Đang chọn/)).toHaveTextContent(/Đang chọn\s*2\s*\/\s*2\s*nhân viên/);
  });

  it("flips both switch, row data-state, and Power badge from «on» to «off» as soon as draft sets agent false", () => {
    const view = render(
      <AgentSelectSheet
        agents={agents}
        draft={{ nini: false, bobo: true }}
        open
        dirty
        maxAgents={2}
        onOpenChange={vi.fn()}
        onToggle={vi.fn()}
        onSave={vi.fn()}
      />,
    );
    const rows = Array.from(view.container.querySelectorAll<HTMLElement>("div[data-state]"));
    expect(rows.map((r) => r.dataset["state"])).toEqual(["off", "on", "locked"]);

    const niniSwitch = view.getByRole("switch", { name: "Bật/tắt NiNi" });
    expect(niniSwitch).toHaveAttribute("aria-checked", "false");
    const niniBadge = badgeIn(rows[0]!);
    expect(niniBadge).toHaveAttribute("data-agent-state-badge", "off");
    expect(niniBadge).toHaveAttribute("title", "Đang tắt");

    const boboSwitch = view.getByRole("switch", { name: "Bật/tắt BoBo" });
    expect(boboSwitch).toHaveAttribute("aria-checked", "true");
    const boboBadge = badgeIn(rows[1]!);
    expect(boboBadge).toHaveAttribute("data-agent-state-badge", "on");
    expect(boboBadge).toHaveAttribute("title", "Đang bật");
  });
});
