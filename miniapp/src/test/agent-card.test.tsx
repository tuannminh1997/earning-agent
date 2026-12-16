import { fireEvent, render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AgentCard } from "@/components/futures/AgentCard";
import type { Agent } from "@/lib/futures";

const agent: Agent = {
  id: "nini",
  name: "NiNi",
  avatar: "",
  enabled: false,
  lastScan: "—",
  state: "Nghỉ ngơi",
  coin: "BNB",
  leverage: 1,
  volume: 0,
  tpRatio: 0,
  position: null,
  configured: false,
};

/** Spot agents are stored unleveraged (leverage 0) and carry the saved «Chế độ». */
const spotAgent: Agent = {
  ...agent,
  id: "mimi",
  name: "MiMi",
  coin: "BTC",
  leverage: 0,
  volume: 100,
  tpRatio: 50,
};

/** The «Cấu hình Agent» row — the only <dl> a card without an open order renders. */
function configRow(container: HTMLElement): Element {
  const row = container.querySelector("dl.grid");
  expect(row).not.toBeNull();
  return row!;
}

/** The colours of the OLD status dot — gone as *tokens* (the `bg-long/10` leg chip is a label). */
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

function badgeIn(container: HTMLElement): HTMLElement {
  const badge = container.querySelector<HTMLElement>("article [data-agent-state-badge]");
  expect(badge).not.toBeNull();
  return badge!;
}

describe("AgentCard editing lock", () => {
  it("blocks Thay đổi for an agent the admin has not activated", () => {
    const onEdit = vi.fn();
    const { getByRole } = render(
      <AgentCard agent={agent} market="futures" editable={false} onEdit={onEdit} />,
    );

    const button = getByRole("button", { name: "Thay đổi" });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(onEdit).not.toHaveBeenCalled();
  });

  it("keeps Thay đổi usable for an activated agent", () => {
    const onEdit = vi.fn();
    const { getByRole } = render(
      <AgentCard agent={{ ...agent, enabled: true }} market="futures" editable onEdit={onEdit} />,
    );

    const button = getByRole("button", { name: "Thay đổi" });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(onEdit).toHaveBeenCalledTimes(1);
  });
});

/**
 * Three-way agent state: A = activated + ON, B = activated + switched OFF by the owner,
 * C = never activated by the admin. Only C may look dimmed — B used to share C's dimming
 * and read as an agent the admin never activated.
 */
describe("AgentCard three-way agent state", () => {
  const card = (props: { enabled: boolean; editable?: boolean }) => (
    <AgentCard
      agent={{ ...agent, enabled: props.enabled }}
      market="futures"
      {...(props.editable === undefined ? {} : { editable: props.editable })}
      onEdit={vi.fn()}
    />
  );

  it("marks A as «on» with the green Power badge and keeps its live accent", () => {
    const view = render(card({ enabled: true }));

    expect(view.container.querySelector("article")).toHaveAttribute("data-state", "on");
    expect(view.container.querySelector("img")!.className).toContain("ring-primary/70");
    expect(view.queryAllByText("Đang tắt")).toHaveLength(0);

    const badge = badgeIn(view.container);
    expect(badge).toHaveAttribute("data-agent-state-badge", "on");
    expect(badge).toHaveAttribute("title", "Đang bật");
    // The disc stays the card surface; ONLY the glyph is green (owner: "chỉ icon power là
    // làm rõ chứ [không tô] nguyên cái badge").
    expect(badge.className).toContain("bg-card");
    expect(badge.className).not.toContain("bg-success");
    expect(badge.className).toContain("text-success");
    expect(badge).toHaveAttribute("aria-hidden", "true");
    const icon = badge.querySelector("svg");
    expect(icon).not.toBeNull();
    expect(icon!.getAttribute("class")).toContain("size-3");
    expect(icon!.getAttribute("stroke-width")).toBe("3");
  });

  it("marks B «off» with the muted badge + «Đang tắt» (NOT the locked dimming)", () => {
    const view = render(card({ enabled: false }));

    expect(view.container.querySelector("article")).toHaveAttribute("data-state", "off");
    // The visible chip says it (the badge itself is aria-hidden decoration).
    expect(view.getAllByText("Đang tắt")).toHaveLength(1);
    // Full-contrast avatar and title: this agent IS activated, the owner just turned it off.
    const avatar = view.container.querySelector("img")!;
    expect(avatar.className).not.toContain("grayscale");
    expect(avatar.className).not.toContain("opacity-50");
    expect(view.getByText("NiNi").className).not.toContain("text-muted-foreground");
    // …but the accent is muted, like the sheet's switch in the off position.
    expect(avatar.className).toContain("ring-border-strong");
    expect(avatar.className).not.toContain("ring-primary/70");

    const badge = badgeIn(view.container);
    expect(badge).toHaveAttribute("data-agent-state-badge", "off");
    expect(badge).toHaveAttribute("title", "Đang tắt");
    // Same card disc, muted glyph.
    expect(badge.className).toContain("bg-card");
    expect(badge.className).toContain("text-muted-foreground");
    expect(badge.className).not.toContain("text-success");
  });

  it("marks C «locked» with the faintest glyph and today's dimmed/grayscale treatment", () => {
    const view = render(card({ enabled: false, editable: false }));

    expect(view.container.querySelector("article")).toHaveAttribute("data-state", "locked");
    expect(view.queryAllByText("Đang tắt")).toHaveLength(0);
    const avatar = view.container.querySelector("img")!;
    expect(avatar.className).toContain("grayscale");
    expect(avatar.className).toContain("opacity-50");
    expect(view.getByText("NiNi").className).toContain("text-muted-foreground");

    const badge = badgeIn(view.container);
    expect(badge).toHaveAttribute("data-agent-state-badge", "locked");
    expect(badge).toHaveAttribute("title", "Chưa kích hoạt");
    // Same card disc; the glyph is the faintest of the three.
    expect(badge.className).toContain("bg-card");
    expect(badge.className).toContain("text-subtle-foreground");
    expect(badge.className).not.toContain("text-success");
  });

  it("gives «off» and «locked» different glyph colours", () => {
    const off = render(card({ enabled: false }));
    const locked = render(card({ enabled: false, editable: false }));

    expect(badgeIn(locked.container).className).not.toBe(badgeIn(off.container).className);
  });

  it("replaces the corner status dot, so no tone dot is left on the card", () => {
    for (const props of [
      { enabled: true },
      { enabled: false },
      { enabled: false, editable: false },
    ]) {
      const view = render(card(props));
      const article = view.container.querySelector("article")!;

      expect(dotsIn(article)).toHaveLength(0);
      expect(article.querySelectorAll("[data-agent-state-badge]")).toHaveLength(1);
      // THE owner's geometry for the 52px avatar: `absolute -bottom-1 -right-1`,
      // `size-4.5` — never the rejected centring (`inset-0 grid place-items-center` /
      // `inset-0.5` + `bottom-1.5 right-1.5`), never the old `size-3.5` disc.
      const badge = badgeIn(view.container);
      const tokens = Array.from(badge.classList);
      expect(tokens).toContain("absolute");
      expect(tokens).toContain("-bottom-1");
      expect(tokens).toContain("-right-1");
      for (const rejected of [
        "inset-0",
        "inset-0.5",
        "bottom-1.5",
        "right-1.5",
        "-bottom-0.5",
        "-right-0.5",
        "border-2",
        "border-card",
        "border-background",
      ]) {
        expect(tokens).not.toContain(rejected);
      }
      expect(badge).toHaveClass("grid");
      expect(badge).toHaveClass("place-items-center");
      expect(badge).toHaveClass("rounded-full");
      expect(badge).toHaveClass("size-4.5");
      expect(badge).toHaveClass("bg-card");
      // The state lives on the glyph, never on the disc.
      expect(tokens.filter((t) => t.startsWith("bg-"))).toEqual(["bg-card"]);

      // A DIRECT child of the avatar's own `relative shrink-0` box: no wrapper.
      const host = badge.parentElement!;
      expect(Array.from(host.classList)).toContain("relative");
      expect(Array.from(host.classList)).toContain("shrink-0");
      expect(Array.from(host.classList)).not.toContain("absolute");
      expect(Array.from(host.classList)).not.toContain("inset-0.5");
      // …and that box holds the owner's 52px ring avatar.
      const avatar = host.querySelector("img")!;
      expect(avatar).not.toBeNull();
      expect(avatar).toHaveClass("rounded-full");
      expect(avatar).toHaveClass("size-13");
      expect(avatar).toHaveClass("ring-2");
      expect(avatar).toHaveClass("ring-offset-2");
      expect(avatar).toHaveClass("ring-offset-card");
      view.unmount();
    }
  });

  it("gives off and locked different markers, so they can never be confused", () => {
    const off = render(card({ enabled: false }));
    const locked = render(card({ enabled: false, editable: false }));

    // Container-scoped: both cards are mounted at once, so a document-wide query would
    // see the other card's badge.
    const offState = off.container.querySelector("article")!.getAttribute("data-state");
    const lockedState = locked.container.querySelector("article")!.getAttribute("data-state");
    expect(offState).not.toBe(lockedState);
    expect(off.container.querySelector('[title="Đang tắt"]')).not.toBeNull();
    expect(locked.container.querySelector('[title="Đang tắt"]')).toBeNull();
    expect(locked.container.querySelector('[title="Chưa kích hoạt"]')).not.toBeNull();
    expect(off.container.querySelector('[title="Chưa kích hoạt"]')).toBeNull();
  });
});

/**
 * «Chế độ» is one more item of the «Cấu hình Agent» row, label + value in the same
 * dt/dd pair as its neighbours, so the cell reads "Chế độ" over "Ngắn hạn" —
 * i.e. "Chế độ: Ngắn hạn".
 */
describe("AgentCard «Chế độ» (Spot only)", () => {
  it("shows «Chế độ: Ngắn hạn» for a Spot agent saved in short mode", () => {
    const view = render(
      <AgentCard agent={{ ...spotAgent, mode: "short" }} market="spot" onEdit={vi.fn()} />,
    );

    const label = view.getByText("Chế độ");
    expect(view.getByText("Ngắn hạn")).toBeInTheDocument();
    expect(label.closest("div")).toHaveTextContent(/^Chế độ\s*Ngắn hạn$/);
    expect(view.queryByText("Dài hạn")).toBeNull();
    // Spot keeps its own fields (no leverage, no TP-ratio cell) and gains exactly one cell.
    expect(view.getByText("Coin")).toBeInTheDocument();
    expect(view.queryByText("Đòn bẩy")).toBeNull();
    expect(view.queryByText("Tỷ trọng TP1")).toBeNull();
    expect(configRow(view.container).children).toHaveLength(3);
  });

  it("shows «Chế độ: Dài hạn» when the mode is long or missing", () => {
    for (const mode of ["long", undefined] as const) {
      const view = render(
        <AgentCard
          agent={{ ...spotAgent, ...(mode ? { mode } : {}) }}
          market="spot"
          onEdit={vi.fn()}
        />,
      );

      const label = view.getByText("Chế độ");
      expect(view.getByText("Dài hạn")).toBeInTheDocument();
      expect(label.closest("div")).toHaveTextContent(/^Chế độ\s*Dài hạn$/);
      expect(view.queryByText("Ngắn hạn")).toBeNull();
      view.unmount();
    }
  });

  it("never shows «Chế độ» on a Futures card", () => {
    const view = render(
      <AgentCard
        agent={{ ...agent, leverage: 20, mode: "short" }}
        market="futures"
        onEdit={vi.fn()}
      />,
    );

    expect(view.queryByText("Chế độ")).toBeNull();
    expect(view.queryByText("Ngắn hạn")).toBeNull();
    expect(view.queryByText("Dài hạn")).toBeNull();
    // Futures keeps its own fields (leverage included), minus the removed TP-ratio cell.
    expect(view.getByText("Đòn bẩy")).toBeInTheDocument();
    expect(view.queryByText("Tỷ trọng TP1")).toBeNull();
    expect(configRow(view.container).children).toHaveLength(3);
  });
});

describe("AgentCard R/R", () => {
  const position = {
    entry: 100,
    sl: 95,
    tp1: 110,
    tp2: 120,
    markPrice: 105,
    status: { entry: "filled", sl: "pending", tp1: "pending", tp2: "na" },
  } as const;
  const live = { ...agent, position, tpRatio: 100 }; // exits at TP1 (110)

  it("shows R/R computed from Entry / SL / the chosen TP", () => {
    const view = render(<AgentCard agent={live} market="futures" onEdit={vi.fn()} />);
    expect(view.getByText("R/R")).toBeInTheDocument();
    // reward (110-100) / risk (100-95) = 2.00
    expect(view.getByText("1:2.00")).toBeInTheDocument();
    expect(view.queryByText("Giá thanh lý")).toBeNull();
  });

  it("follows the TP the plan exits at (TP2 at ratio 0)", () => {
    const view = render(<AgentCard agent={{ ...live, tpRatio: 0 }} market="futures" onEdit={vi.fn()} />);
    // reward (120-100) / risk (100-95) = 4.00
    expect(view.getByText("1:4.00")).toBeInTheDocument();
  });

  it("stays neutral: R/R is not money", () => {
    const view = render(<AgentCard agent={live} market="futures" onEdit={vi.fn()} />);
    const rr = view.getByText("1:2.00");
    expect(rr.className).not.toContain("text-long");
    expect(rr.className).not.toContain("text-short");
  });

  it("renders backend pnlText without duplicating the USDT suffix", () => {
    const view = render(
      <AgentCard agent={{ ...live, pnlText: "-12.40 USDT" }} market="futures" onEdit={vi.fn()} />,
    );
    expect(view.getByText("-12.40")).toBeInTheDocument();
    const pnlBlock = view.getByText("PNL").closest("div")!;
    expect(pnlBlock.textContent).toBe("PNL-12.40USDT");
  });
});
