import { fireEvent, render, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

// The page only uses <Link> for its back button; a real router is not needed (and
// the bottom nav is not under test here).
vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children?: unknown }) => <span>{children as never}</span>,
}));
vi.mock("@/components/futures/BottomNav", () => ({ BottomNav: () => null }));

import { PerformancePage } from "@/components/futures/PerformancePage";
import { mapPnlDetail } from "@/lib/api";

/** One trade as `_read_pnl_detail` emits it. */
function trade(
  planId: string,
  pnl: number,
  leverage: number | null,
  share: number | null,
  symbol = "BTCUSDT",
  direction = "LONG",
) {
  return {
    day: "2026-11-23",
    time: "09:15",
    pnl,
    direction,
    plan_id: planId,
    symbol,
    agent: "ToTo",
    leverage,
    tp1_share: share,
  };
}

/** A period with 3 trades: 2 LONG (BTC, ETH) + 1 SHORT (BTC), x20/x30/x40, R/R 2.5, volume 100 USDT. */
function futuresPeriod() {
  const trades = [
    trade("p1", 20, 20, 1, "BTCUSDT", "LONG"),
    trade("p2", 20, 30, 1, "ETHUSDT", "LONG"),
    trade("p3", 20, 40, 0, "BTCUSDT", "SHORT"),
  ];
  return {
    pnl: 60,
    trades: 3,
    win_rate: 100,
    avg_leverage: 30,
    long_pct: 66.67,
    short_pct: 33.33,
    avg_rr: 2.5,
    avg_volume: 100,
    points: [
      { kind: "start", label: "00:00", value: 0, pnl: 0, trades: [] },
      ...trades.map((row, index) => ({
        kind: "trade",
        label: row.time,
        value: (index + 1) * 20,
        pnl: row.pnl,
        trades: [row],
      })),
    ],
  };
}

function period(overrides: Record<string, unknown> = {}) {
  return { ...futuresPeriod(), ...overrides };
}

function detail(overrides: Record<string, unknown> = {}) {
  const base = period(overrides);
  return { today: base, "7d": base, "30d": base, all: base };
}

/** `/api/market` answers with the scripted `pnl_detail`. */
function stubMarket(pnlDetail: unknown) {
  vi.stubGlobal(
    "fetch",
    vi.fn(() =>
      Promise.resolve({
        ok: true,
        headers: { get: () => "application/json" },
        json: async () => ({ market: "futures", pnl_detail: pnlDetail }),
      } as unknown as Response),
    ),
  );
}

/** The stat card that owns `label` — the same card tokens as "Lãi lớn nhất". */
function statBox(view: ReturnType<typeof render>, label: string): HTMLElement {
  const heading = view.getByText(label);
  const box = heading.closest("div.rounded-2xl");
  if (!box) throw new Error(`no stat card around "${label}"`);
  return box as HTMLElement;
}

/** The page's ONE eye toggle (in the PNL header) — every stat hangs off it. */
function eye(view: ReturnType<typeof render>): HTMLElement {
  return view.getByLabelText(/^(Hiện số|Ẩn số)$/);
}

/** Press the eye: masked → values, values → masked. */
function toggleEye(view: ReturnType<typeof render>) {
  fireEvent.click(eye(view));
}

/** The six stat boxes that share the same mask inside the lower grid. */
const MASKED_BOXES = [
  "Lãi lớn nhất",
  "Lỗ lớn nhất",
  "Đòn bẩy trung bình",
  "Tỷ lệ Long/Short",
  "R/R trung bình",
  "Khối lượng trung bình",
] as const;

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("PerformancePage stat boxes", () => {
  it("renders Lãi lớn nhất, Lỗ lớn nhất, Đòn bẩy trung bình, Tỷ lệ Long/Short, R/R trung bình, Khối lượng trung bình in order", async () => {
    stubMarket(detail());
    const view = render(<PerformancePage market="futures" />);
    toggleEye(view);
    await view.findByText("x30");

    const labels = view.getAllByText(
      /^(Lãi lớn nhất|Lỗ lớn nhất|Đòn bẩy trung bình|Tỷ lệ Long\/Short|R\/R trung bình|Khối lượng trung bình)$/,
    );
    expect(labels.map((el) => el.textContent)).toEqual([...MASKED_BOXES]);
    const grid = labels[0]!.closest("section");
    for (const labelEl of labels) {
      expect(labelEl.closest("section")).toBe(grid);
    }
  });

  it("masks and reveals all six boxes together with the page eye toggle", async () => {
    stubMarket(detail());
    const view = render(<PerformancePage market="futures" />);

    expect(eye(view)).toHaveAttribute("aria-label", "Hiện số");
    for (const label of ["Lãi lớn nhất", "Lỗ lớn nhất"]) {
      expect(within(statBox(view, label)).getByText("*****")).toBeInTheDocument();
    }

    toggleEye(view);
    await view.findByText("x30");
    toggleEye(view);
    for (const label of MASKED_BOXES) {
      expect(within(statBox(view, label)).getByText("*****")).toBeInTheDocument();
    }
    expect(within(statBox(view, "Đòn bẩy trung bình")).queryByText("x30")).not.toBeInTheDocument();
    expect(within(statBox(view, "Tỷ lệ Long/Short")).queryByText("66.7% / 33.3%")).not.toBeInTheDocument();
    expect(within(statBox(view, "R/R trung bình")).queryByText("1:2.50")).not.toBeInTheDocument();
    expect(within(statBox(view, "Khối lượng trung bình")).queryByText("100.00 USDT")).not.toBeInTheDocument();

    const reference = within(statBox(view, "Lãi lớn nhất")).getByText("*****");
    expect(reference.className).toContain("tracking-[0.22em]");
    for (const label of MASKED_BOXES) {
      const glyph = within(statBox(view, label)).getByText("*****");
      expect(glyph.tagName).toBe(reference.tagName);
      expect(glyph.className).toBe(reference.className);
    }

    toggleEye(view);
    expect(eye(view)).toHaveAttribute("aria-label", "Ẩn số");
    expect(within(statBox(view, "Đòn bẩy trung bình")).getByText("x30")).toBeInTheDocument();
    expect(within(statBox(view, "Tỷ lệ Long/Short")).getByText("66.7% / 33.3%")).toBeInTheDocument();
    expect(within(statBox(view, "R/R trung bình")).getByText("1:2.50")).toBeInTheDocument();
    expect(within(statBox(view, "Khối lượng trung bình")).getByText("100.00 USDT")).toBeInTheDocument();
    expect(within(statBox(view, "Lãi lớn nhất")).getByText("+20.00")).toBeInTheDocument();
    expect(within(statBox(view, "Lỗ lớn nhất")).getByText("0.00")).toBeInTheDocument();

    toggleEye(view);
    for (const label of MASKED_BOXES) {
      expect(within(statBox(view, label)).getByText("*****")).toBeInTheDocument();
    }
  });

  it("updates Tỷ lệ Long/Short across today, 7d, 30d and all periods", async () => {
    stubMarket({
      today: period({ long_pct: 100, short_pct: 0 }),
      "7d": period({ long_pct: 75, short_pct: 25 }),
      "30d": period({ long_pct: 50, short_pct: 50 }),
      all: period({ long_pct: 20, short_pct: 80 }),
    });
    const view = render(<PerformancePage market="futures" />);
    toggleEye(view);
    expect(await view.findByText("100% / 0%")).toBeInTheDocument();

    fireEvent.click(view.getByRole("tab", { name: "7 ngày" }));
    expect(within(statBox(view, "Tỷ lệ Long/Short")).getByText("75% / 25%")).toBeInTheDocument();

    fireEvent.click(view.getByRole("tab", { name: "30 ngày" }));
    expect(within(statBox(view, "Tỷ lệ Long/Short")).getByText("50% / 50%")).toBeInTheDocument();

    fireEvent.click(view.getByRole("tab", { name: "Trọn đời" }));
    expect(within(statBox(view, "Tỷ lệ Long/Short")).getByText("20% / 80%")).toBeInTheDocument();
  });

  it("shows '-' for a period without trades, mask on or off", async () => {
    stubMarket(
      detail({
        trades: 0,
        pnl: 0,
        win_rate: null,
        avg_leverage: null,
        long_pct: null,
        short_pct: null,
        avg_rr: null,
        avg_volume: null,
        points: [],
      }),
    );
    const view = render(<PerformancePage market="futures" />);

    await view.findByText("Không có dữ liệu");
    const nullableLabels = [
      "Đòn bẩy trung bình",
      "Tỷ lệ Long/Short",
      "R/R trung bình",
      "Khối lượng trung bình",
    ] as const;
    for (const label of nullableLabels) {
      const box = statBox(view, label);
      expect(within(box).getByText("-")).toBeInTheDocument();
      expect(within(box).queryByText("*****")).not.toBeInTheDocument();
    }

    toggleEye(view);
    for (const label of nullableLabels) {
      expect(within(statBox(view, label)).getByText("-")).toBeInTheDocument();
    }
    expect(view.queryByText("Hiệu suất từng mã")).not.toBeInTheDocument();
  });

  it("shows '-' for leverage and Long/Short on Spot while still rendering R/R and volume", async () => {
    stubMarket(detail({ avg_leverage: 20, long_pct: 100, short_pct: 0, avg_rr: 2.0, avg_volume: 80 }));
    const view = render(<PerformancePage market="spot" />);
    toggleEye(view);
    await view.findByText("1:2.00");

    expect(within(statBox(view, "Đòn bẩy trung bình")).getByText("-")).toBeInTheDocument();
    expect(within(statBox(view, "Tỷ lệ Long/Short")).getByText("-")).toBeInTheDocument();
    expect(within(statBox(view, "R/R trung bình")).getByText("1:2.00")).toBeInTheDocument();
    expect(within(statBox(view, "Khối lượng trung bình")).getByText("80.00 USDT")).toBeInTheDocument();
  });
});

describe("PerformancePage tables", () => {
  it("no longer renders the per-agent table", async () => {
    stubMarket(detail());
    const view = render(<PerformancePage market="futures" />);
    toggleEye(view);
    await view.findByText("x30");

    expect(view.queryByText("Theo Agent")).not.toBeInTheDocument();
    expect(view.queryByText("ToTo")).not.toBeInTheDocument();
    expect(view.queryByText("BoBo")).not.toBeInTheDocument();
  });

  it("titles the per-coin table «Hiệu suất từng mã» and ONLY shows coins that have trade data", async () => {
    stubMarket(detail());
    const view = render(<PerformancePage market="futures" />);
    toggleEye(view);
    await view.findByText("x30");

    expect(view.getByText("Hiệu suất từng mã")).toBeInTheDocument();
    expect(view.queryByText("Theo Coin")).not.toBeInTheDocument();
    // Fixture trades only touch BTCUSDT and ETHUSDT: those two appear, idle coins do NOT.
    expect(view.getByText("BTC")).toBeInTheDocument();
    expect(view.getByText("ETH")).toBeInTheDocument();
    for (const idleCoin of ["BNB", "XRP", "SOL"]) {
      expect(view.queryByText(idleCoin)).not.toBeInTheDocument();
    }
  });
});

describe("mapPnlDetail", () => {
  it("keeps all period metrics and turns absent/NaN values into null (→ '-')", () => {
    const mapped = mapPnlDetail({
      today: {
        pnl: 10,
        trades: 2,
        win_rate: 50,
        avg_leverage: 30,
        long_pct: 50,
        short_pct: 50,
        avg_rr: 2.25,
        avg_volume: 120,
        points: [{ kind: "trade", label: "09:15", value: 10, pnl: 10, trades: [trade("p1", 10, 30, 1)] }],
      },
      all: { pnl: 0, trades: 0, win_rate: null, points: [] },
    });

    expect(mapped?.today.avg_leverage).toBe(30);
    expect(mapped?.today.long_pct).toBe(50);
    expect(mapped?.today.short_pct).toBe(50);
    expect(mapped?.today.avg_rr).toBe(2.25);
    expect(mapped?.today.avg_volume).toBe(120);
    expect(mapped?.today.points[0]?.trades?.[0]?.leverage).toBe(30);
    expect(mapped?.all.avg_leverage).toBeNull();
    expect(mapped?.all.long_pct).toBeNull();
    expect(mapped?.all.short_pct).toBeNull();
    expect(mapped?.all.avg_rr).toBeNull();
    expect(mapped?.all.avg_volume).toBeNull();
    expect(mapped?.all.win_rate).toBeNull();
    expect(mapPnlDetail(undefined)).toBeNull();
    expect(mapPnlDetail({ nope: 1 })).toBeNull();
  });
});
