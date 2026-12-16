import { fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfigDrawer } from "@/components/futures/ConfigDrawer";
import type { Agent } from "@/lib/futures";
import { stubCapitalFetch } from "./capital-preview-fake";

const agent: Agent = {
  id: "toto",
  name: "ToTo",
  avatar: "",
  enabled: true,
  lastScan: "11:03 · 18/11/2026",
  state: "Đang quét",
  coin: "BTC",
  leverage: 20,
  volume: 100,
  tpRatio: 50,
  position: null,
  progress: 0,
};

/**
 * The drawer holds NO capital arithmetic: every number it prints comes from
 * `GET /api/capital-preview` (`core.analyze.capital_save_plan` — the save gate itself), so
 * each assertion below waits for the debounced server answer to land.
 */
function renderDrawer(market: "futures" | "spot", balance: number) {
  stubCapitalFetch({ balance });
  const view = render(
    <ConfigDrawer
      agent={{ ...agent, leverage: market === "spot" ? 0 : agent.leverage }}
      market={market}
      balance={balance}
      onOpenChange={vi.fn()}
      onSave={vi.fn()}
    />,
  );
  return view;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ConfigDrawer realtime wallet check", () => {
  it("shows the volume error the moment the leverage slider raises the requirement", async () => {
    // 100 USDT @ x20 → 140 required; the wallet holds 200 so there is no error yet.
    const view = renderDrawer("futures", 200);
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
    expect(view.getByLabelText("Khối lượng mỗi lệnh")).toBeInTheDocument();

    // x50 → 100 × max(1, 50 × 7 %) = 350 > 200: the error must appear under
    // "Volume per order", with the sentence the save gate itself would reject with
    // (`capital_short_message`, quoted verbatim by the drawer).
    fireEvent.click(view.getByRole("button", { name: "x50" }));

    const volume = view.getByLabelText("Khối lượng mỗi lệnh");
    await waitFor(() => expect(volume).toHaveAttribute("aria-invalid", "true"));
    expect(volume.getAttribute("aria-describedby")).toBe("volume-error");
    expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument();
    expect(view.getByText(/350\.00/)).toBeInTheDocument();
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
  });

  it("clears the volume error again when the leverage drops back inside the wallet", async () => {
    const view = renderDrawer("futures", 200);
    fireEvent.click(view.getByRole("button", { name: "x50" }));
    await waitFor(() => expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument());

    fireEvent.click(view.getByRole("button", { name: "x5" }));

    // Wait for the x5 answer (100 × 1 = 100 ≤ 200) before asserting the message is gone —
    // otherwise this would pass on the stale verdict alone.
    await waitFor(() =>
      expect(view.getByLabelText("Khối lượng mỗi lệnh")).toHaveAttribute(
        "aria-invalid",
        "false",
      ),
    );
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
  });

  it("shows the same error for Spot where only the volume drives the requirement", async () => {
    // Spot: no leverage block, required = volume. 150 ≤ 200 → clean.
    const view = renderDrawer("spot", 200);
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");

    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "250" },
    });

    await waitFor(() => expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument());
    expect(view.getByText(/Tổng vốn cần 250\.00 USDT/)).toBeInTheDocument();
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
  });
});
