import { fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CAPITAL_PREVIEW_DEBOUNCE_MS, ConfigDrawer } from "@/components/futures/ConfigDrawer";
import type { Agent } from "@/lib/futures";
import { previewCalls, stubCapitalFetch } from "./capital-preview-fake";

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

const spotAgent: Agent = { ...agent, id: "mimi", name: "MiMi", leverage: 0 };

type FetchMock = ReturnType<typeof stubCapitalFetch>;

/** Every preview request that actually reached fetch, in order. */
function previewRequests(fetchMock: FetchMock) {
  return previewCalls(fetchMock);
}

/** The signals the drawer handed to `GET /api/capital-preview` (abort test). */
function previewSignals(fetchMock: FetchMock): (AbortSignal | undefined)[] {
  return fetchMock.mock.calls
    .filter((call) => String(call[0]).includes("/api/capital-preview"))
    .map((call) => (call[1] as RequestInit | undefined)?.signal ?? undefined);
}

function renderDrawer(
  options: {
    market?: "futures" | "spot";
    balance?: number | null;
    fakeBalance?: number;
    latencyMs?: number;
    agentOverride?: Partial<Agent>;
  } = {},
) {
  const market = options.market ?? "futures";
  const fetchMock = stubCapitalFetch({
    balance: options.fakeBalance ?? options.balance ?? 100000,
    ...(options.latencyMs ? { latencyMs: options.latencyMs } : {}),
  });
  const view = render(
    <ConfigDrawer
      agent={{ ...(market === "spot" ? spotAgent : agent), ...options.agentOverride }}
      market={market}
      balance={options.balance === undefined ? null : options.balance}
      onOpenChange={vi.fn()}
      onSave={vi.fn()}
    />,
  );
  return { view, fetchMock };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("ConfigDrawer capital preview follows typing", () => {
  it("fires a preview per settled volume and paints the LAST server number", async () => {
    const { view, fetchMock } = renderDrawer();
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    for (const [typed, required] of [
      ["1", "1.40"],
      ["10", "14.00"],
      ["100", "140.00"],
      ["200", "280.00"],
    ] as const) {
      fireEvent.change(volume, { target: { value: typed } });
      await waitFor(() => expect(previewRequests(fetchMock).at(-1)?.qty).toBe(Number(typed)), {
        timeout: 4000,
      });
      await waitFor(() => expect(view.getByDisplayValue(required)).toBeInTheDocument(), {
        timeout: 4000,
      });
    }

    expect(previewRequests(fetchMock).map((call) => call.qty)).toEqual([1, 10, 100, 200]);
  });

  it("clears the red line when the value becomes valid and refreshes it on the next edit", async () => {
    const { view, fetchMock } = renderDrawer({ balance: 150, fakeBalance: 150 });
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    // 100 @ x20 = 140 ≤ 150 → no complaint.
    fireEvent.change(volume, { target: { value: "100" } });
    await waitFor(() => expect(view.getByDisplayValue("140.00")).toBeInTheDocument(), {
      timeout: 4000,
    });
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");

    // 200 @ x20 = 280 > 150 → the SERVER's sentence, verbatim.
    fireEvent.change(volume, { target: { value: "200" } });
    await waitFor(() => expect(view.getByText(/Tổng vốn cần 280\.00 USDT/)).toBeInTheDocument(), {
      timeout: 4000,
    });
    expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument();

    // …and it clears again once the value fits, with the number following the new answer.
    fireEvent.change(volume, { target: { value: "100" } });
    await waitFor(() => expect(document.body.textContent).not.toContain("ví hiện tại không đủ"), {
      timeout: 4000,
    });
    await waitFor(() => expect(view.getByDisplayValue("140.00")).toBeInTheDocument(), {
      timeout: 4000,
    });
    expect(previewRequests(fetchMock).map((call) => call.qty)).toEqual([100, 200, 100]);
  });

  it("re-fires when the wallet balance the server compares against changes", async () => {
    const fetchMock = stubCapitalFetch({ balance: 500 });
    const props = {
      agent,
      market: "futures" as const,
      onOpenChange: vi.fn(),
      onSave: vi.fn(),
    };
    const view = render(<ConfigDrawer {...props} balance={500} />);
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });
    await waitFor(() => expect(view.getByDisplayValue("210.00")).toBeInTheDocument(), {
      timeout: 4000,
    });
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
    const settled = previewRequests(fetchMock).length;

    // The 3s poll hands over a wallet that no longer covers the same config.
    view.rerender(<ConfigDrawer {...props} balance={100} />);

    await waitFor(() => expect(previewRequests(fetchMock).length).toBe(settled + 1), {
      timeout: 4000,
    });
    expect(previewRequests(fetchMock).at(-1)).toMatchObject({ qty: 150, leverage: 20 });
    await waitFor(() => expect(view.getByText(/Tổng vốn cần 210\.00 USDT/)).toBeInTheDocument(), {
      timeout: 4000,
    });
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
  });

  it("re-fires when the leverage changes after typing", async () => {
    const { view, fetchMock } = renderDrawer({ balance: 200, fakeBalance: 200 });
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    fireEvent.change(volume, { target: { value: "150" } });
    await waitFor(() => expect(view.getByDisplayValue("210.00")).toBeInTheDocument(), {
      timeout: 4000,
    });

    fireEvent.click(view.getByRole("button", { name: "x50" }));
    await waitFor(
      () => expect(previewRequests(fetchMock).at(-1)).toMatchObject({ qty: 150, leverage: 50 }),
      { timeout: 4000 },
    );
    await waitFor(() => expect(view.getByDisplayValue("525.00")).toBeInTheDocument(), {
      timeout: 4000,
    });
    expect(view.getByText(/Tổng vốn cần 525\.00 USDT/)).toBeInTheDocument();
  });

  it("coalesces a fast burst of edits into ONE request for the final value", async () => {
    const { view, fetchMock } = renderDrawer();
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    // Nothing settles inside the debounce window: the intermediate values never leave.
    for (const typed of ["1", "10", "100", "200"]) {
      fireEvent.change(volume, { target: { value: typed } });
    }
    await waitFor(() => expect(previewRequests(fetchMock)).toHaveLength(1), {
      timeout: 4000,
    });
    expect(previewRequests(fetchMock)[0]!.qty).toBe(200);
    await waitFor(() => expect(view.getByDisplayValue("280.00")).toBeInTheDocument(), {
      timeout: 4000,
    });
  });

  it("keeps the previous number while the next answer is pending (no empty flash)", async () => {
    const { view, fetchMock } = renderDrawer({ latencyMs: 600 });
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    fireEvent.change(volume, { target: { value: "25" } });
    await waitFor(() => expect(view.getByDisplayValue("35.00")).toBeInTheDocument(), {
      timeout: 8000,
    });

    // A new value is now in flight: the field must keep painting the last SERVER figure.
    fireEvent.change(volume, { target: { value: "50" } });
    expect(view.getByDisplayValue("35.00")).toBeInTheDocument();
    await waitFor(() => expect(previewRequests(fetchMock).length).toBe(2), {
      timeout: 8000,
    });
    expect(view.getByDisplayValue("35.00")).toBeInTheDocument();

    await waitFor(() => expect(view.getByDisplayValue("70.00")).toBeInTheDocument(), {
      timeout: 8000,
    });
  });

  it("aborts the in-flight request so the last value always wins", async () => {
    // Every answer takes 2 s — far longer than the debounce — so the earlier requests are
    // still on their way when the burst settles.
    const { view, fetchMock } = renderDrawer({ latencyMs: 2000 });
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    fireEvent.change(volume, { target: { value: "1" } });
    await waitFor(() => expect(previewRequests(fetchMock)).toHaveLength(1), {
      timeout: 8000,
    });
    fireEvent.change(volume, { target: { value: "10" } });
    await waitFor(() => expect(previewRequests(fetchMock)).toHaveLength(2), {
      timeout: 8000,
    });
    const superseded = previewSignals(fetchMock)[1];
    expect(superseded?.aborted).toBe(false);

    // A new burst while the "10" answer is still on its way.
    for (const typed of ["100", "200"]) {
      fireEvent.change(volume, { target: { value: typed } });
    }
    await waitFor(() => expect(previewRequests(fetchMock)).toHaveLength(3), {
      timeout: 8000,
    });

    // The superseded request was cancelled, and only the final value was asked about.
    expect(superseded?.aborted).toBe(true);
    expect(previewRequests(fetchMock).map((call) => call.qty)).toEqual([1, 10, 200]);
    // The stale answers never paint: the field shows the LAST response.
    await waitFor(() => expect(view.getByDisplayValue("280.00")).toBeInTheDocument(), {
      timeout: 8000,
    });
  }, 30000);

  it("does not call the server for an invalid intermediate value", async () => {
    const { view, fetchMock } = renderDrawer({ balance: 150, fakeBalance: 150 });
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    fireEvent.change(volume, { target: { value: "200" } });
    await waitFor(() => expect(view.getByDisplayValue("280.00")).toBeInTheDocument(), {
      timeout: 4000,
    });
    const settled = previewRequests(fetchMock).length;

    fireEvent.change(volume, { target: { value: "" } });
    fireEvent.change(volume, { target: { value: "1," } });
    // Longer than the debounce: an invalid value must never reach the endpoint…
    await new Promise((resolve) => setTimeout(resolve, CAPITAL_PREVIEW_DEBOUNCE_MS + 250));
    expect(previewRequests(fetchMock)).toHaveLength(settled);
    // …the last SERVER number stays on screen and no red line is painted for it.
    expect(view.getByDisplayValue("280.00")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");

    fireEvent.change(volume, { target: { value: "100" } });
    await waitFor(() => expect(previewRequests(fetchMock).at(-1)?.qty).toBe(100), {
      timeout: 4000,
    });
  });

  it("behaves the same on Spot, including a «Chế độ» change", async () => {
    const { view, fetchMock } = renderDrawer({ market: "spot" });
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    for (const [typed, required] of [
      ["1", "1.00"],
      ["10", "10.00"],
      ["100", "100.00"],
      ["200", "200.00"],
    ] as const) {
      fireEvent.change(volume, { target: { value: typed } });
      await waitFor(() => expect(previewRequests(fetchMock).at(-1)?.qty).toBe(Number(typed)), {
        timeout: 4000,
      });
      await waitFor(() => expect(view.getByDisplayValue(required)).toBeInTheDocument(), {
        timeout: 4000,
      });
    }
    expect(previewRequests(fetchMock).map((call) => call.qty)).toEqual([1, 10, 100, 200]);

    fireEvent.click(view.getByRole("button", { name: "Ngắn hạn" }));
    await waitFor(() => expect(previewRequests(fetchMock).at(-1)?.mode).toBe("short"), {
      timeout: 4000,
    });
    expect(previewRequests(fetchMock).at(-1)?.qty).toBe(200);
  });
});
