import { createEvent, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CAPITAL_PREVIEW_FAILED_MESSAGE,
  ConfigDrawer,
} from "@/components/futures/ConfigDrawer";
import type { Agent } from "@/lib/futures";
import { previewCalls, savedBodies, stubCapitalFetch } from "./capital-preview-fake";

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
 * `GET /api/capital-preview` is answered by the fake server in `capital-preview-fake.ts`
 * (it mirrors `core.analyze.capital_save_plan`, the function the save gate runs).
 * Every other endpoint — the coin list, `POST /api/agent-settings` — answers
 * `{ok: true, ...overrides}`. The drawer no longer computes capital itself, so without a
 * preview it has no verdict to show.
 */
function stubFetch(overrides: Partial<Record<string, unknown>> = {}) {
  return stubCapitalFetch({ reply: () => ({ ok: true, ...overrides }) });
}

function renderDrawer(onSave = vi.fn()) {
  const view = render(
    <ConfigDrawer
      agent={agent}
      market="futures"
      balance={null}
      onOpenChange={vi.fn()}
      onSave={onSave}
    />,
  );
  return { view, onSave };
}

describe("ConfigDrawer validation", () => {
  beforeEach(() => {
    stubFetch();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("allows clearing volume completely and then entering 10 without a leading zero", async () => {
    const { view, onSave } = renderDrawer();
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");
    fireEvent.change(volume, { target: { value: "" } });
    expect(volume).toHaveDisplayValue("");
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
    fireEvent.change(volume, { target: { value: "10" } });
    expect(volume).toHaveDisplayValue("10");
    fireEvent.click(view.getByRole("button", { name: "Lưu thay đổi" }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith("toto", expect.objectContaining({ volume: 10 })),
    );
  });

  it("preserves keyboard composition without reconstructing Telex keys", async () => {
    const { view, onSave } = renderDrawer();
    const input = view.getByLabelText("Nhập coin");
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.compositionStart(input);
    for (const value of ["a", "ă", "ằ"]) {
      fireEvent.change(input, { target: { value } });
      expect(input).toHaveValue(value);
    }
    fireEvent.compositionEnd(input, { data: "ằ" });
    expect(input).toHaveValue("ằ");
    fireEvent.click(view.getByRole("button", { name: "Lưu thay đổi" }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith("toto", expect.objectContaining({ coin: "Ằ" })),
    );
  });

  it("keeps a CSS-capped height and lets taps outside inputs through", () => {
    const { view } = renderDrawer();
    const dialog = view.getByRole("dialog", { name: "Cấu hình ToTo" });
    const event = createEvent.pointerDown(view.getByText("Cấu hình ToTo"));

    fireEvent(view.getByText("Cấu hình ToTo"), event);

    expect(dialog.className).toMatch(/max-h-\[\d+dvh\]/);
    expect(event.defaultPrevented).toBe(false);
  });

  it("shows inline errors and disables Save for an empty coin and zero volume", () => {
    const { view } = renderDrawer();

    fireEvent.change(view.getByLabelText("Nhập coin"), { target: { value: "" } });
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), { target: { value: "0" } });

    expect(view.getByText("Vui lòng nhập coin.")).toBeInTheDocument();
    expect(view.getByText("Khối lượng phải lớn hơn 0 USDT.")).toBeInTheDocument();
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
  });

  it("allows volume above 100 USDT and saves the valid configuration", async () => {
    const { view, onSave } = renderDrawer();
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    fireEvent.change(volume, { target: { value: "1000" } });
    volume.focus();
    fireEvent.click(view.getByRole("button", { name: "Lưu thay đổi" }));

    expect(document.activeElement).toBe(document.body);
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith("toto", {
        coin: "BTC",
        leverage: 20,
        volume: 1000,
        tpRatio: 50,
      }),
    );
  });

  it("blocks the save when the wallet cannot cover required capital", async () => {
    // balance 10 USDT against the server's demand for 150 USDT @ x20 (210) must never reach
    // the API. The verdict under the volume field is the SERVER's own sentence
    // (`GET /api/capital-preview` → `capital_short_message`, the same text the save rejects
    // with); the drawer re-derives nothing.
    const fetchMock = stubFetch();
    const onSave = vi.fn();
    const view = render(
      <ConfigDrawer
        agent={agent}
        market="futures"
        balance={10}
        onOpenChange={vi.fn()}
        onSave={onSave}
      />,
    );
    // Dirty on purpose: the capital verdict alone must hold the Save button down.
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });
    const save = Array.from(document.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Lưu thay đổi"),
    );
    await waitFor(() => expect(save).toBeDisabled());
    // fetch may only be called for the coin list and the preview — never to save the config.
    expect(
      fetchMock.mock.calls.some((call) =>
        String(call[0]).includes("/api/agent-settings"),
      ),
    ).toBe(false);
    expect(onSave).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(document.body.textContent?.includes("ví hiện tại không đủ")).toBe(true),
    );
    expect(document.body.textContent).toContain("Tổng vốn cần 210.00 USDT (BTCUSDT=210)");
  });

  it("surfaces the backend rejection instead of closing the drawer", async () => {
    vi.unstubAllGlobals();
    stubFetch({ error: "Volume phải ít nhất 5.000000 USDT" });
    const onSave = vi.fn();
    const view = render(
      <ConfigDrawer
        agent={agent}
        market="futures"
        balance={null}
        onOpenChange={vi.fn()}
        onSave={onSave}
      />,
    );
    // The Save button only lights up when the form DIFFERS from the saved state — 1 field must change.
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });
    const save = Array.from(document.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Lưu thay đổi"),
    );
    fireEvent.click(save!);
    await waitFor(() =>
      expect(
        document.body.textContent?.includes("Volume phải ít nhất 5.000000 USDT"),
      ).toBe(true),
    );
    expect(onSave).not.toHaveBeenCalled();
  });

  it("keeps the user's edits when the 3s status poll hands over a new agent object", () => {
    const { rerender, getByLabelText } = render(
      <ConfigDrawer
        agent={agent}
        market="futures"
        balance={null}
        onOpenChange={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    fireEvent.change(getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "777" },
    });
    expect(getByLabelText("Khối lượng mỗi lệnh")).toHaveDisplayValue("777");

    // Same id, brand-new object — exactly what the realtime poll produces.
    rerender(
      <ConfigDrawer
        agent={{ ...agent, volume: 100, leverage: 33 }}
        market="futures"
        balance={null}
        onOpenChange={vi.fn()}
        onSave={vi.fn()}
      />,
    );

    expect(getByLabelText("Khối lượng mỗi lệnh")).toHaveDisplayValue("777");
    expect(getByLabelText("Nhập coin")).toHaveValue("BTC");
  });
});

describe("ConfigDrawer realtime wallet check on leverage", () => {
  // The wallet check lives under "Volume per order" but must re-evaluate the
  // moment REQUIRED capital changes — and on Futures leverage is part of it.
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function renderWithWallet(market: "futures" | "spot", balance: number, leverage = 20) {
    const fetchMock = stubFetch();
    const onSave = vi.fn();
    const view = render(
      <ConfigDrawer
        agent={{ ...agent, leverage }}
        market={market}
        balance={balance}
        onOpenChange={vi.fn()}
        onSave={onSave}
      />,
    );
    return { view, onSave, fetchMock };
  }

  function savedCalls(fetchMock: ReturnType<typeof stubFetch>) {
    return fetchMock.mock.calls.filter((call) => String(call[0]).includes("/api/agent-settings"));
  }

  it("shows the insufficient-balance message under the volume field when leverage 20→50", async () => {
    // 100 USDT @ x20 → 140 required ≤ 200 wallet: clean. x50 → 350 > 200.
    const { view, onSave, fetchMock } = renderWithWallet("futures", 200);
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");

    fireEvent.click(view.getByRole("button", { name: "x50" }));

    const volume = view.getByLabelText("Khối lượng mỗi lệnh");
    await waitFor(() => expect(volume).toHaveAttribute("aria-invalid", "true"));
    expect(volume.getAttribute("aria-describedby")).toBe("volume-error");
    expect(view.getByText(/Tổng vốn cần 350\.00 USDT/)).toBeInTheDocument();
    expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument();
    // Realtime: nothing is persisted and Save stays blocked without pressing it.
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
    expect(savedCalls(fetchMock)).toHaveLength(0);
    expect(onSave).not.toHaveBeenCalled();
  });

  it("hides the message again as soon as leverage drops back inside the wallet", async () => {
    const { view } = renderWithWallet("futures", 200);
    fireEvent.click(view.getByRole("button", { name: "x50" }));
    await waitFor(() => expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument());

    fireEvent.click(view.getByRole("button", { name: "x20" }));

    const volume = view.getByLabelText("Khối lượng mỗi lệnh");
    // Wait for the x20 answer (140 ≤ 200) so the absence below is not a stale verdict.
    await waitFor(() => expect(volume).toHaveAttribute("aria-invalid", "false"));
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
    expect(volume.getAttribute("aria-describedby")).toBeNull();
  });

  it("re-evaluates on the leverage slider, not only on the presets", async () => {
    // 100 USDT @ x20 → 140 required, wallet 145: the next leverage step (x21 →
    // 147) no longer fits, and the slider itself must move cfg.leverage.
    const { view } = renderWithWallet("futures", 145);
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");

    const leverageSlider = view.getAllByRole("slider")[0]!;
    fireEvent.keyDown(leverageSlider, { key: "ArrowRight" });

    expect(view.getByText(/x21/)).toBeInTheDocument();
    await waitFor(() => expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument());
    expect(view.getByLabelText("Khối lượng mỗi lệnh")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
  });

  it("drops a stale server total-capital error as soon as leverage changes", async () => {
    // The server rejected the LAST save with a total-capital message; moving the
    // leverage makes that message obsolete, so it must not linger under the field.
    // The preview keeps answering normally (the fake server), only the POST fails.
    stubCapitalFetch({
      reply: () => ({ error: "Tổng vốn cần 390.00 USDT — ví hiện tại không đủ." }),
    });
    const view = render(
      <ConfigDrawer
        agent={agent}
        market="futures"
        balance={null}
        onOpenChange={vi.fn()}
        onSave={vi.fn()}
      />,
    );
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), { target: { value: "250" } });
    fireEvent.click(view.getByRole("button", { name: "Lưu thay đổi" }));
    await waitFor(() => expect(view.getByText(/Tổng vốn cần 390\.00 USDT/)).toBeInTheDocument());

    fireEvent.click(view.getByRole("button", { name: "x10" }));

    expect(document.body.textContent).not.toContain("Tổng vốn cần 390.00 USDT");
  });

  it("ignores leverage on Spot, where the wallet check only follows volume", async () => {
    // Same 100 USDT volume and a x50 leverage that would need 350 on Futures:
    // Spot is unleveraged, so required stays 100 ≤ 120 and never shows the error.
    const spot = renderWithWallet("spot", 120, 50).view;
    // "Tổng vốn yêu cầu" is the SERVER's `required` for the candidate (Spot = plain qty).
    await waitFor(() => expect(spot.getByDisplayValue("100.00")).toBeInTheDocument());
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
    // No leverage control is rendered at all on Spot.
    expect(spot.queryByRole("button", { name: "x50" })).toBeNull();
    spot.unmount();

    // Control: the very same numbers on Futures do exceed the wallet.
    const futures = renderWithWallet("futures", 120, 50).view;
    await waitFor(() =>
      expect(futures.getByText(/Tổng vốn cần 350\.00 USDT/)).toBeInTheDocument(),
    );
    expect(futures.getByText(/ví hiện tại không đủ/)).toBeInTheDocument();
  });
});

describe("ConfigDrawer total capital with live orders", () => {
  // Pending order / Short / Long = the exchange already holds money for that coin, so the
  // agent only contributes the part NOT held — never counted as 0. The numbers below are
  // the SERVER's (`core.analyze.capital_save_plan` → `capital_needs` →
  // `_capital_reserved_map`): `reserved` is the entry margin of a pending Futures order and
  // the RESTING quote of a partially filled Spot order (the old drawer divided the stored
  // volume by two instead — same total, wrong source, and it under-stated a losing position).
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function renderWith(overrides: {
    agentState?: string;
    agentCoin?: string;
    balance: number;
    market?: "futures" | "spot";
    /** What the exchange already holds per coin (the `reserved` side of the server math). */
    holds?: Record<string, number>;
    /** The other enabled agents' stored requirements, as the server knows them. */
    tab?: Record<string, number>;
    otherAgents?: {
      name: string;
      coin: string;
      volume: number;
      leverage: number;
      state: string;
      enabled: boolean;
    }[];
  }) {
    stubCapitalFetch({ holds: overrides.holds ?? {}, tab: overrides.tab ?? {} });
    const onSave = vi.fn();
    const view = render(
      <ConfigDrawer
        agent={{
          ...agent,
          coin: overrides.agentCoin ?? agent.coin,
          state: overrides.agentState ?? "Đang quét",
        }}
        market={overrides.market ?? "futures"}
        balance={overrides.balance}
        {...(overrides.otherAgents ? { otherAgents: overrides.otherAgents } : {})}
        onOpenChange={vi.fn()}
        onSave={onSave}
      />,
    );
    return { view, onSave };
  }

  it("counts a live-order agent as required minus the margin the exchange holds", async () => {
    // Pending order 100@20x: required 140, the exchange holds the entry margin 100 →
    // the wallet only covers 40 (`capital_needs`: need = max(0, required − reserved)).
    renderWith({ agentState: "Lệnh chờ", balance: 39, holds: { BTCUSDT: 100 } });
    await waitFor(() =>
      expect(document.body.textContent).toContain("Tổng vốn cần 40.00 USDT"),
    );
    expect(document.body.textContent).toContain("BTCUSDT=40");
    expect(document.body.textContent).toContain("ví hiện tại không đủ");
  });

  it("does not block when the wallet covers the uncovered part", async () => {
    const { view } = renderWith({
      agentState: "Lệnh chờ",
      balance: 40,
      holds: { BTCUSDT: 100 },
    });
    // Wait for the server's verdict (required 140 for the candidate) before asserting the
    // absence of the message — otherwise this would pass on "no verdict yet".
    await waitFor(() => expect(view.getByDisplayValue("140.00")).toBeInTheDocument());
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
  });

  it("blocks the pending+new case: 40 held in reserve plus 350 = 390 > 366", async () => {
    const { view } = renderWith({
      agentCoin: "ETH",
      balance: 366,
      // ToTo's pending BTC order holds its 100 entry margin; ETH holds nothing yet.
      holds: { BTCUSDT: 100, ETHUSDT: 0 },
      tab: { BTCUSDT: 140 },
      otherAgents: [
        { name: "ToTo", coin: "BTC", volume: 100, leverage: 20, state: "Lệnh chờ", enabled: true },
      ],
    });
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "250" },
    });
    await waitFor(() => expect(document.body.textContent).toContain("390.00"));
    expect(document.body.textContent).toContain("BTCUSDT=40");
    expect(document.body.textContent).toContain("ETHUSDT=350");
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
  });

  it("lets the same save through when the wallet covers the 390", async () => {
    const { view, onSave } = renderWith({
      agentCoin: "ETH",
      balance: 390,
      holds: { BTCUSDT: 100, ETHUSDT: 0 },
      tab: { BTCUSDT: 140 },
      otherAgents: [
        { name: "ToTo", coin: "BTC", volume: 100, leverage: 20, state: "Lệnh chờ", enabled: true },
      ],
    });
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "250" },
    });
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
    fireEvent.click(view.getByRole("button", { name: "Lưu thay đổi" }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith("toto", expect.objectContaining({ volume: 250 })),
    );
  });

  it("treats half of a live Spot position as locked", async () => {
    // Spot: required 100 (no ×1.4). Half of the 100 USDT order is already executed, so the
    // exchange still locks the RESTING 50 (`_spot_open_order_locked`: qty − executed × price)
    // → the wallet must still hold 50.
    renderWith({
      agentState: "Lệnh chờ",
      balance: 49,
      market: "spot",
      holds: { BTCUSDT: 50 },
    });
    await waitFor(() =>
      expect(document.body.textContent).toContain("Tổng vốn cần 50.00 USDT"),
    );
    expect(document.body.textContent).toContain("BTCUSDT=50");
  });
});

describe("ConfigDrawer preview is the save gate", () => {
  // One candidate, one number: the sentence under "Khối lượng mỗi lệnh" comes from
  // `GET /api/capital-preview`, and the ONLY amount that may let the POST through is that
  // same `need` — never a client-side re-derivation.
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function renderAt(balance: number, onSave = vi.fn()) {
    const view = render(
      <ConfigDrawer
        agent={agent}
        market="futures"
        balance={balance}
        onOpenChange={vi.fn()}
        onSave={onSave}
      />,
    );
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "200" },
    });
    return { view, onSave };
  }

  it("blocks a LOSING funded position at the server's need (220, not the old 180)", async () => {
    // ToTo holds a FILLED, funded BTC position at a LOSS: candidate 200 USDT @ x20 →
    // required 280; isolatedWallet 140 with uPnL −80 → the exchange holds the EQUITY 60
    // (`_capital_reserved_map`: reserved = isolatedWallet + unRealizedProfit), so the wallet
    // must still hold 280 − 60 = 220. The old client formula subtracted the configured
    // volume (100) and claimed 180 — 40 USDT of a change the wallet cannot pay for.
    const fetchMock = stubCapitalFetch({ holds: { BTCUSDT: 60 } });
    const { view, onSave } = renderAt(200);

    await waitFor(() =>
      expect(view.getByText(/Tổng vốn cần 220\.00 USDT/)).toBeInTheDocument(),
    );
    expect(view.getByText(/ví hiện tại không đủ/)).toBeInTheDocument();
    expect(view.getByLabelText("Khối lượng mỗi lệnh")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(view.getByRole("button", { name: "Lưu thay đổi" })).toBeDisabled();
    expect(savedBodies(fetchMock)).toHaveLength(0);
    expect(onSave).not.toHaveBeenCalled();

    // The drawer asked about EXACTLY the candidate the save would post.
    expect(previewCalls(fetchMock).at(-1)).toMatchObject({
      market: "futures",
      agent: "ToTo",
      symbol: "BTCUSDT",
      qty: 200,
      leverage: 20,
      required: 280,
      reserved: 60,
      need: 220,
    });
  });

  it("lets the same candidate through at exactly the server's need", async () => {
    // Same losing position, wallet that covers the preview's 220: the POST goes out with the
    // very config the preview scored (no second, client-side verdict in between).
    const fetchMock = stubCapitalFetch({ holds: { BTCUSDT: 60 } });
    const { view, onSave } = renderAt(220);

    await waitFor(() =>
      expect(view.getByDisplayValue("280.00")).toBeInTheDocument(),
    );
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
    fireEvent.click(view.getByRole("button", { name: "Lưu thay đổi" }));

    await waitFor(() => expect(onSave).toHaveBeenCalled());
    const preview = previewCalls(fetchMock).at(-1)!;
    const saved = savedBodies(fetchMock).at(-1)!;
    expect(preview).toMatchObject({ qty: 200, leverage: 20, need: 220, symbol: "BTCUSDT" });
    // The drawer posts the base coin ("BTC"); the endpoint resolves the exchange pair, so the
    // pair is the only difference — quantity, leverage and market are literally the same.
    expect(saved).toMatchObject({
      market: preview.market,
      agent: preview.agent,
      symbol: preview.symbol.replace(/USDT$/, ""),
      qty: preview.qty,
      leverage: preview.leverage,
    });
  });

  it("blocks the save and says why when the preview cannot be computed", async () => {
    // The endpoint is the only source of the number: if it cannot answer, the drawer must
    // NOT fall back to its own math and must NOT silently allow the save.
    stubCapitalFetch({ failPreview: true });
    const onSave = vi.fn();
    const view = render(
      <ConfigDrawer
        agent={agent}
        market="futures"
        balance={1000}
        onOpenChange={vi.fn()}
        onSave={onSave}
      />,
    );
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });

    await waitFor(() =>
      expect(view.getByText(CAPITAL_PREVIEW_FAILED_MESSAGE)).toBeInTheDocument(),
    );
    expect(view.getByLabelText("Khối lượng mỗi lệnh")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    const save = view.getByRole("button", { name: "Lưu thay đổi" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(onSave).not.toHaveBeenCalled();
  });
});
