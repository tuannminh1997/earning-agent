import { describe, expect, it } from "vitest";
import { mapApiAgent } from "@/lib/api";
import type { ApiAgentRow } from "@/lib/api";

const selected = new Set(["BTCUSDT", "ETHUSDT"]);

const scanning: ApiAgentRow = {
  name: "ToTo",
  symbol: "BTCUSDT",
  state: "Đang quét",
  has_plan: false,
  qty: "100",
  leverage: 20,
  tp1_share: 0.8,
  configured: true,
  last_scan_at: "2026-11-19T10:00:00+00:00",
};

const managing: ApiAgentRow = {
  name: "NiNi",
  symbol: "ETHUSDT",
  state: "Short",
  has_plan: true,
  entry: "3,180.00",
  sl: "3,260.00",
  tp1: "3,050.00",
  tp2: "-",
  entry_status: "Đã khớp",
  sl_status: "Chưa khớp",
  tp1_status: "Chưa khớp",
  tp2_status: "-",
  pnl: "-12.40 USDT",
  qty: "75",
  leverage: 10,
  tp1_share: 0.6,
  configured: true,
  last_scan_at: "2026-11-19T10:07:00+00:00",
};

describe("mapApiAgent", () => {
  it("keeps the backend state verbatim so the UI only colours it", () => {
    expect(mapApiAgent(scanning, "futures", selected).state).toBe("Đang quét");
    expect(mapApiAgent(managing, "futures", selected).state).toBe("Short");
    expect(
      mapApiAgent(
        (() => {
          const { state: _state, ...rest } = scanning;
          return rest;
        })(),
        "futures",
        selected,
      ).state,
    ).toBe("Nghỉ ngơi");
  });

  it("marks an agent enabled only when its symbol is in the tab's selection", () => {
    expect(mapApiAgent(scanning, "futures", selected).enabled).toBe(true);
    expect(mapApiAgent({ ...scanning, symbol: "DOGEUSDT" }, "futures", selected).enabled).toBe(
      false,
    );
  });

  it("maps the four leg statuses, including Đã hủy and the '-' placeholder", () => {
    const agent = mapApiAgent(managing, "futures", selected);
    expect(agent.position?.status).toEqual({
      entry: "filled",
      sl: "pending",
      tp1: "pending",
      tp2: "na",
    });
  });

  it("parses formatted prices and renders '-' for a leg without a price", () => {
    const agent = mapApiAgent(managing, "futures", selected);
    expect(agent.position?.entry).toBe(3180);
    expect(agent.position?.sl).toBe(3260);
    expect(Number.isFinite(agent.position?.tp2 as number)).toBe(false);
    expect(mapApiAgent(scanning, "futures", selected).position).toBeNull();
  });

  it("carries the realised PNL text and drops it when the bot reports '-'", () => {
    expect(mapApiAgent(managing, "futures", selected).pnlText).toBe("-12.40 USDT");
    expect(mapApiAgent({ ...managing, pnl: "-" }, "futures", selected).pnlText).toBeUndefined();
  });

  it("reads sizing from the agent's own config row", () => {
    const agent = mapApiAgent(managing, "futures", selected);
    expect(agent.coin).toBe("ETH");
    expect(agent.leverage).toBe(10);
    expect(agent.volume).toBe(75);
    expect(agent.tpRatio).toBe(60);
    expect(agent.configured).toBe(true);
  });

  it("forces leverage 0 on the Spot tab and falls back to 1 on Futures", () => {
    expect(mapApiAgent(managing, "spot", selected).leverage).toBe(0);
    const { leverage: _leverage, ...noLeverage } = managing;
    expect(mapApiAgent(noLeverage, "futures", selected).leverage).toBe(1);
  });

  it("maps the Spot-only «Chế độ» onto the card model, defaulting to long", () => {
    // The saved mode drives the card's «Chế độ» item (short = scans every 15 min).
    expect(mapApiAgent({ ...managing, mode: "short" }, "spot", selected).mode).toBe("short");
    expect(mapApiAgent({ ...managing, mode: "long" }, "spot", selected).mode).toBe("long");
    // A row without one is today's behaviour.
    expect(mapApiAgent(managing, "spot", selected).mode).toBe("long");
    expect(mapApiAgent({ ...managing, mode: null }, "spot", selected).mode).toBe("long");
    // Futures has no mode at all — nothing spot-only may leak onto that card.
    expect(mapApiAgent({ ...managing, mode: "short" }, "futures", selected).mode).toBeUndefined();
    expect(mapApiAgent(managing, "futures", selected).mode).toBeUndefined();
  });

  it("resolves an avatar for every roster name and formats the scan time", () => {
    const agent = mapApiAgent(scanning, "futures", selected);
    expect(agent.avatar).toContain("agent-toto");
    expect(agent.lastScan).toMatch(/^\d{2}:\d{2} · \d{2}\/\d{2}\/\d{4}$/);
    const { last_scan_at: _scan, ...noScan } = scanning;
    expect(mapApiAgent(noScan, "futures", selected).lastScan).toBe("—");
  });

  it("clears the scan time while the agent is resting", () => {
    // A switched-off agent keeps its config but must not show a stale timestamp.
    const resting: ApiAgentRow = { ...scanning, state: "Nghỉ ngơi" };
    expect(mapApiAgent(resting, "futures", selected).lastScan).toBe("—");
    expect(mapApiAgent(scanning, "futures", selected).lastScan).not.toBe("—");
  });

  it("falls back to teopard-bot-avatar for an unknown agent name", () => {
    const unknown = mapApiAgent({ ...scanning, name: "UnknownBot" }, "futures", selected);
    expect(unknown.avatar).toContain("teopard-bot-avatar");
  });
});
