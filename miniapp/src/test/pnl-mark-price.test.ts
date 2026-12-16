import { describe, expect, it } from "vitest";
import { mapApiAgent, type ApiAgentRow } from "@/lib/api";
import { calcPnl, type Position } from "@/lib/futures";

/**
 * Regression: an unreadable live price used to be mapped to 0, and `calcPnl`
 * turned (0 − entry) into a fabricated −100% loss. Cards without a price must
 * show "—", never a made-up PnL.
 */
const selected = new Set(["ETHUSDT"]);

const filledPlan: ApiAgentRow = {
  name: "NiNi",
  symbol: "ETHUSDT",
  state: "Long",
  has_plan: true,
  entry: "3,000.00",
  sl: "2,900.00",
  tp1: "3,200.00",
  tp2: "-",
  entry_status: "Đã khớp",
  sl_status: "Chưa khớp",
  tp1_status: "Chưa khớp",
  tp2_status: "-",
  pnl: "-",
  qty: "100",
  leverage: 20,
  tp1_share: 1,
  configured: true,
};

describe("mark price mapping", () => {
  it("keeps an absent mark price unknown (NaN), not 0", () => {
    const withoutPrice = mapApiAgent(filledPlan, "futures", selected);
    expect(Number.isNaN(withoutPrice.position?.markPrice as number)).toBe(true);

    const withNull = mapApiAgent(
      { ...filledPlan, mark_price: null },
      "futures",
      selected,
    );
    expect(Number.isNaN(withNull.position?.markPrice as number)).toBe(true);
  });

  it("carries a real mark price through untouched", () => {
    const mapped = mapApiAgent({ ...filledPlan, mark_price: 3012.5 }, "futures", selected);
    expect(mapped.position?.markPrice).toBe(3012.5);
  });

  it("treats a non-positive or garbage price as unknown", () => {
    // The backend contract is number|null, but a proxy/old payload can send text.
    for (const raw of [0, -1, "abc"]) {
      const row = { ...filledPlan, mark_price: raw } as unknown as ApiAgentRow;
      const mapped = mapApiAgent(row, "futures", selected);
      expect(Number.isNaN(mapped.position?.markPrice as number)).toBe(true);
    }
  });
});

describe("calcPnl with an unknown price", () => {
  const plan: Position = {
    entry: 3000,
    sl: 2900,
    tp1: 3200,
    tp2: NaN,
    markPrice: Number.NaN,
    status: { entry: "filled", sl: "pending", tp1: "pending", tp2: "na" },
  };

  it("returns null instead of a fake −100% loss", () => {
    expect(calcPnl(plan, 100, 20)).toBeNull();
    expect(calcPnl({ ...plan, markPrice: 0 }, 100, 20)).toBeNull();
  });

  it("still reports a real PnL once the price arrives", () => {
    expect(calcPnl({ ...plan, markPrice: 3100 }, 100, 20)).toBeCloseTo(66.67, 1);
  });

  it("maps an unknown-price card to no local PnL at all", () => {
    const agent = mapApiAgent(filledPlan, "futures", selected);
    expect(agent.pnlText).toBeUndefined();
    expect(
      calcPnl(agent.position as Position, agent.volume, agent.leverage || 1),
    ).toBeNull();
  });
});
