import { fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConfigDrawer } from "@/components/futures/ConfigDrawer";
import type { Agent } from "@/lib/futures";
import { savedBodies as savedRequestBodies, stubCapitalFetch } from "./capital-preview-fake";

/** Spot agent: no leverage, 100 USDT per order (requirement = 100, so no wallet error). */
const spotAgent: Agent = {
  id: "mimi",
  name: "MiMi",
  avatar: "",
  enabled: true,
  lastScan: "11:03 · 18/11/2026",
  state: "Đang quét",
  coin: "BTC",
  leverage: 0,
  volume: 100,
  tpRatio: 50,
  position: null,
  progress: 0,
};

const futuresAgent: Agent = { ...spotAgent, id: "toto", name: "ToTo", leverage: 20 };

/**
 * Every drawer render needs `GET /api/capital-preview` to answer (the drawer prints the
 * server's capital verdict and blocks the save while it has none) — the fake in
 * `capital-preview-fake.ts` serves it, everything else answers `{ok: true}`.
 */
function stubFetch(overrides: Partial<Record<string, unknown>> = {}) {
  return stubCapitalFetch({ reply: () => ({ ok: true, ...overrides }) });
}

function renderDrawer(agent: Agent, market: "futures" | "spot" = "spot") {
  const onSave = vi.fn();
  const view = render(
    <ConfigDrawer
      agent={agent}
      market={market}
      balance={null}
      onOpenChange={vi.fn()}
      onSave={onSave}
    />,
  );
  return { view, onSave };
}

function savedBodies(fetchMock: ReturnType<typeof stubFetch>) {
  return savedRequestBodies(fetchMock);
}

/** The box/colour classes a preset must share — `.num` is the only intentional difference. */
function boxClasses(element: Element) {
  return element.className
    .split(/\s+/)
    .filter((name) => name && name !== "num")
    .sort();
}

beforeEach(() => {
  stubFetch();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ConfigDrawer Spot «Chế độ»", () => {
  it("renders both presets under the volume section with «Dài hạn» selected by default", () => {
    const { view } = renderDrawer(spotAgent);

    const short = view.getByRole("button", { name: "Ngắn hạn" });
    const long = view.getByRole("button", { name: "Dài hạn" });

    // Default = today's behaviour.
    expect(long).toHaveAttribute("aria-pressed", "true");
    expect(short).toHaveAttribute("aria-pressed", "false");
    // Save stays disabled: nothing changed yet.
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
    expect(view.getByText("Chế độ")).toBeInTheDocument();
  });

  it("keeps the SAVED mode selected instead of always falling back to «Dài hạn»", () => {
    const { view } = renderDrawer({ ...spotAgent, mode: "short" });

    expect(view.getByRole("button", { name: "Ngắn hạn" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(view.getByRole("button", { name: "Dài hạn" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
  });

  it("marks the drawer dirty when «Ngắn hạn» is picked and sends mode: «short» on Save", async () => {
    const fetchMock = stubFetch();
    const { view, onSave } = renderDrawer(spotAgent);

    fireEvent.click(view.getByRole("button", { name: "Ngắn hạn" }));

    const save = view.getByRole("button", { name: "Lưu thay đổi" });
    expect(save).toBeEnabled();
    fireEvent.click(save);

    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(savedBodies(fetchMock)).toEqual([
      {
        market: "spot",
        agent: "MiMi",
        symbol: "BTC",
        leverage: 0,
        qty: 100,
        mode: "short",
      },
    ]);
    expect(onSave).toHaveBeenCalledWith("mimi", expect.objectContaining({ mode: "short" }));
  });

  it("clears the dirty state when the mode goes back to «Dài hạn»", () => {
    const { view } = renderDrawer(spotAgent);

    fireEvent.click(view.getByRole("button", { name: "Ngắn hạn" }));
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeEnabled();

    fireEvent.click(view.getByRole("button", { name: "Dài hạn" }));
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
  });

  it("stretches the two presets over the same row width as the four volume presets", () => {
    const { view } = renderDrawer(spotAgent);

    const modeGrid = view.getByTestId("spot-mode-grid");
    // The 4 volume presets (25/50/100/200) live in exactly the same kind of wrapper.
    const volumeGrid = view.getByRole("button", { name: "25" }).parentElement!;

    expect(modeGrid.children).toHaveLength(2);
    expect(volumeGrid.children).toHaveLength(4);
    // Same wrapper, same gap — only the column count differs, so column 1 starts on
    // the "25" left edge and column 2 ends on the "200" right edge.
    expect(modeGrid.className).toBe("mt-2 grid grid-cols-2 gap-2");
    expect(volumeGrid.className).toBe("mt-2 grid grid-cols-4 gap-2");
    // Both grids are siblings in the SAME form column → identical available width.
    expect(modeGrid.closest(".space-y-6")).toBe(volumeGrid.closest(".space-y-6"));
    expect(modeGrid.parentElement?.className).toBe(volumeGrid.parentElement?.className);
  });

  it("uses the volume presets' box/selected-state classes, no new colours", () => {
    const { view } = renderDrawer(spotAgent);

    const volume25 = view.getByRole("button", { name: "25" });
    const volume100 = view.getByRole("button", { name: "100" }); // selected (volume = 100)
    const short = view.getByRole("button", { name: "Ngắn hạn" });
    const long = view.getByRole("button", { name: "Dài hạn" }); // selected

    // Selected state colours are identical to the selected volume preset…
    expect(boxClasses(long)).toEqual(boxClasses(volume100));
    // …and the unselected state matches the unselected volume preset.
    expect(boxClasses(short)).toEqual(boxClasses(volume25));
    // Height / rounded / border / typography tokens really are shared.
    for (const token of ["h-9", "rounded-lg", "border", "text-sm", "font-semibold"]) {
      expect(long.className).toContain(token);
      expect(volume100.className).toContain(token);
    }
  });

  it("does not render the mode section on Futures", () => {
    const { view } = renderDrawer(futuresAgent, "futures");

    expect(view.queryByRole("button", { name: "Ngắn hạn" })).toBeNull();
    expect(view.queryByText("Chế độ")).toBeNull();
    expect(view.queryByTestId("spot-mode-grid")).toBeNull();
  });

  it("keeps the Futures save payload free of `mode`", async () => {
    const fetchMock = stubFetch();
    const { view, onSave } = renderDrawer(futuresAgent, "futures");

    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });
    fireEvent.click(view.getByRole("button", { name: "Lưu thay đổi" }));

    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(savedBodies(fetchMock)[0]).not.toHaveProperty("mode");
  });
});
