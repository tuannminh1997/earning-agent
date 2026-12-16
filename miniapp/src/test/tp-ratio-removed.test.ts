import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * The per-user "Tỷ trọng TP1" control is gone.
 *
 * Every plan now closes 100 % of the position at ONE level, chosen by the model per plan
 * (`muc_tieu_chot`). Users configure only coin, volume, leverage (Futures) and mode (Spot), so
 * neither the settings drawer nor the agent card may show a ratio field. The "Lệnh hiện tại"
 * legs must still label the unused TP as "Không áp dụng" from the live plan's own ratio — that
 * behaviour lives in `lib/futures.ts:legStatus` and is covered by `futures.test.ts`.
 */
const src = (p: string) => readFileSync(path.resolve(__dirname, "..", p), "utf8");

describe("the TP-ratio slider is removed from the agent config UI", () => {
  it("the settings drawer has no TP-ratio field", () => {
    const drawer = src("components/futures/ConfigDrawer.tsx");
    expect(drawer).not.toContain('label="Tỷ trọng TP1"');
    expect(drawer).not.toContain("TP1: {cfg.tpRatio}%");
    expect(drawer).not.toContain("onValueChange={([value]) => set(\"tpRatio\"");
  });

  it("the agent card shows no TP-ratio cell in «Cấu hình Agent»", () => {
    const card = src("components/futures/AgentCard.tsx");
    expect(card).not.toContain('label: "Tỷ trọng TP1"');
  });

  it("the live-plan legs render ONE TP, never TP1 + TP2", () => {
    const card = src("components/futures/AgentCard.tsx");
    // Entry / SL / the single TP the position exits at.
    for (const leg of ["Entry", "SL", "TP"]) {
      expect(card).toContain(`label="${leg}"`);
    }
    expect(card).not.toContain('label="TP1"');
    expect(card).not.toContain('label="TP2"');
    expect(card).toContain("legStatus(position,");
  });

  it("the Performance page replaces Tỷ trọng TP1 with Tỷ lệ Long/Short, R/R trung bình and Khối lượng trung bình", () => {
    const perf = src("components/futures/PerformancePage.tsx");
    expect(perf).not.toContain("Tỷ trọng TP1");
    expect(perf).toContain('label="Đòn bẩy trung bình"');
    expect(perf).toContain('label="Tỷ lệ Long/Short"');
    expect(perf).toContain('label="R/R trung bình"');
    expect(perf).toContain('label="Khối lượng trung bình"');
  });

  it("the drawer still saves the other fields", () => {
    const drawer = src("components/futures/ConfigDrawer.tsx");
    for (const field of ["coin", "volume", "leverage"]) {
      expect(drawer).toContain(`${field}:`);
    }
  });
});
