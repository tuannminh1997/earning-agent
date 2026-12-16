import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

// The dashboard only needs the navigator for the "Chi tiết" tap; rendering a real
// router (and the bottom nav's <Link>s) would need a RouterProvider.
vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => vi.fn(),
}));
// Only the wallet poll is under test here: stub the heavy children (carousel,
// drawers, settings page) so this file stays cheap to import for the whole suite.
vi.mock("@/components/futures/BottomNav", () => ({ BottomNav: () => null }));
vi.mock("@/components/futures/AgentSlider", () => ({ AgentSlider: () => null }));
vi.mock("@/components/futures/AgentSelectSheet", () => ({ AgentSelectSheet: () => null }));
vi.mock("@/components/futures/ConfigDrawer", () => ({ ConfigDrawer: () => null }));
vi.mock("@/components/futures/TelegramSheet", () => ({ TelegramSheet: () => null }));
vi.mock("@/components/futures/SettingsPage", () => ({
  getCachedSettings: () => null,
  prefetchSettings: () => Promise.resolve(null),
}));
// The narrow wallet payload must never replace the performance page's snapshot.
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, rememberMarket: vi.fn() };
});

import { TradingDashboard } from "@/components/futures/TradingDashboard";
import { rememberMarket } from "@/lib/api";

interface Stub {
  lightCalls: number;
  fullCalls: number;
  setBalance: (value: number) => void;
}

/**
 * `/api/market` answers two different ways:
 *  - the narrow `light=1` variant the wallet card polls every 3s (it carries a
 *    `light` marker so a test can tell the two payloads apart);
 *  - the full payload (`agents`, `pnl_series`, …) that stays on the 60s cadence.
 */
function stubFetch(): Stub {
  const state = { balance: 1234.5 };
  const stub: Stub = { lightCalls: 0, fullCalls: 0, setBalance: (v) => (state.balance = v) };
  const json = (body: unknown) => ({
    ok: true,
    headers: { get: () => "application/json" },
    json: async () => body,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) => {
      const target = String(url);
      // Only the Futures tab is counted: the mount also warms the Spot tab once.
      if (!target.includes("market=futures")) return Promise.resolve(json({}));
      if (target.includes("light=1")) {
        stub.lightCalls += 1;
        return Promise.resolve(
          json({ market: "futures", balance: state.balance, pnl_today: 42.5, light: true }),
        );
      }
      stub.fullCalls += 1;
      return Promise.resolve(
        json({
          market: "futures",
          balance: state.balance,
          pnl_today: 42.5,
          agents: [],
          symbols: [],
          pnl_series: [{ day: "2026-01-01", pnl: 1 }],
        }),
      );
    }),
  );
  return stub;
}

/** Let the mount effects (and their fetches) settle. */
async function flush() {
  await act(async () => {
    await Promise.resolve();
  });
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function mount() {
  return render(<TradingDashboard market="futures" initialAgents={[]} />);
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("TradingDashboard wallet poll", () => {
  it("refetches balance + PNL every 3s, and not before", async () => {
    vi.useFakeTimers();
    const stub = stubFetch();
    mount();
    await flush();

    // One narrow call on mount (plus one full payload on its own 60s timer).
    expect(stub.lightCalls).toBe(1);
    expect(stub.fullCalls).toBe(1);

    // Nothing fires before the 3s mark — the numbers no longer wait a whole minute.
    await advance(2_999);
    expect(stub.lightCalls).toBe(1);

    await advance(1);
    expect(stub.lightCalls).toBe(2);

    await advance(3_000);
    expect(stub.lightCalls).toBe(3);

    // The heavy payload never rides the 3s poll: still the single mount call.
    expect(stub.fullCalls).toBe(1);
  });

  it("keeps the full /api/market payload on the 60s cadence", async () => {
    vi.useFakeTimers();
    const stub = stubFetch();
    mount();
    await flush();

    expect(stub.fullCalls).toBe(1);

    // 60s of 3s ticks = 20 narrow polls, and exactly one more full payload.
    await advance(60_000);
    expect(stub.lightCalls).toBeGreaterThanOrEqual(20);
    expect(stub.fullCalls).toBe(2);
  });

  it("paints the refreshed numbers within 3s", async () => {
    vi.useFakeTimers();
    const stub = stubFetch();
    const view = mount();
    await flush();

    fireEvent.click(view.getByLabelText("Hiện số dư"));
    fireEvent.click(view.getByLabelText("Hiện PNL"));
    expect(view.getByText("1,234.50")).toBeInTheDocument();
    expect(view.getByText("+42.50")).toBeInTheDocument();

    stub.setBalance(2000);
    await advance(3_000);

    expect(view.getByText("2,000.00")).toBeInTheDocument();
  });

  it("never replaces the performance-page snapshot with the narrow payload", async () => {
    vi.useFakeTimers();
    stubFetch();
    mount();
    await flush();

    await advance(6_000);

    const remembered = vi.mocked(rememberMarket).mock.calls.map((call) => call[1]);
    expect(remembered.length).toBeGreaterThan(0);
    // Every remembered payload is the full one — the light poll never lands here.
    expect(remembered.every((payload) => payload["light"] === undefined)).toBe(true);
    expect(remembered.some((payload) => payload["pnl_series"] !== undefined)).toBe(true);
  });
});
