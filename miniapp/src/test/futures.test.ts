import { describe, expect, it } from "vitest";
import {
  agentStatusMessage,
  calcPnl,
  getSide,
  legStatus,
  normalizeCoin,
  PREDICT_HORIZON_LABEL,
  predictHorizonFromText,
  validateAgentConfig,
  type Agent,
  type AgentConfig,
  type Position,
} from "@/lib/futures";
// The whole module, so a test can assert what it does NOT export any more.
import * as futuresModule from "@/lib/futures";
import { agentTone } from "@/components/futures/agentTone";

const short: Position = {
  entry: 64800,
  sl: 68348.8,
  tp1: 63300,
  tp2: 62050,
  markPrice: 64152,
  status: { entry: "filled", sl: "pending", tp1: "pending", tp2: "pending" },
};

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
  position: short,
  progress: 72,
};

describe("futures helpers", () => {
  it("treats a stop-loss above entry as a short", () => {
    expect(getSide(short)).toBe("short");
  });

  it("PNL of a short gains when price falls (100 USDT x20)", () => {
    expect(calcPnl(short, 100, 20)).toBeCloseTo(20, 1);
  });

  it("has no PNL while the limit entry is not filled", () => {
    expect(calcPnl({ ...short, status: { ...short.status, entry: "pending" } }, 100, 20)).toBeNull();
  });

  it("marks TP1 as not applicable when 0% closes at TP1", () => {
    expect(legStatus(short, "tp1", 0)).toBe("na");
    expect(legStatus(short, "tp2", 0)).toBe("pending");
  });

  it("marks TP2 as not applicable when 100% closes at TP1", () => {
    expect(legStatus(short, "tp2", 100)).toBe("na");
  });

  it("keeps TP1 applicable when the plan has no TP2", () => {
    // No TP2 + 0% closes the whole position at TP1 — TP1 is the real exit.
    const withoutTp2: Position = {
      ...short,
      status: { entry: "filled", sl: "pending", tp1: "pending", tp2: "na" },
    };
    const withTp2: Position = {
      ...short,
      status: { entry: "filled", sl: "pending", tp1: "pending", tp2: "pending" },
    };
    expect(legStatus(withoutTp2, "tp1", 0)).toBe("pending");
    expect(legStatus(withoutTp2, "tp2", 0)).toBe("na");
    // With a TP2 present, 0% really does hand everything to it.
    expect(legStatus(withTp2, "tp1", 0)).toBe("na");
    expect(legStatus(withTp2, "tp2", 0)).toBe("pending");
  });

  it("covers every TP1-share combination against TP1/TP2", () => {
    const both: Position = {
      ...short,
      status: { entry: "filled", sl: "pending", tp1: "filled", tp2: "filled" },
    };
    const noTp2: Position = {
      ...short,
      status: { entry: "filled", sl: "pending", tp1: "filled", tp2: "na" },
    };
    // Plan WITH TP2:0% → TP1 off;100% → TP2 off;50% → both on.
    expect(legStatus(both, "tp1", 0)).toBe("na");
    expect(legStatus(both, "tp2", 0)).toBe("filled");
    expect(legStatus(both, "tp1", 50)).toBe("filled");
    expect(legStatus(both, "tp2", 50)).toBe("filled");
    expect(legStatus(both, "tp1", 100)).toBe("filled");
    expect(legStatus(both, "tp2", 100)).toBe("na");
    // Plan WITHOUT TP2: TP1 is always where it closes, at every ratio.
    for (const share of [0, 50, 100]) {
      expect(legStatus(noTp2, "tp1", share)).toBe("filled");
      expect(legStatus(noTp2, "tp2", share)).toBe("na");
    }
  });

  it("normalizes a typed coin ticker", () => {
    expect(normalizeCoin(" sol-usdt ")).toBe("SOL");
    expect(normalizeCoin("btcusdt")).toBe("BTC");
    expect(normalizeCoin(" ethusdt ")).toBe("ETH");
    expect(normalizeCoin("BTC")).toBe("BTC");
  });

  it("formats sub-dollar micro-cap prices up to 8 decimals without collapsing to 0", () => {
    expect(futuresModule.formatPrice(64800)).toBe("64,800");
    expect(futuresModule.formatPrice(0.00001234)).toBe("0.00001234");
  });

  it("maps the backend state to the card label", () => {
    // The backend keeps the logic keys; the UI changes how the display label reads them.
    expect(agentTone({ ...agent, state: "Nghỉ ngơi" })).toEqual({
      tone: "off",
      text: "Nghỉ ngơi",
    });
    expect(agentTone({ ...agent, state: "Đang quét" })).toEqual({
      tone: "scan",
      text: "Tìm kiếm",
    });
    expect(agentTone({ ...agent, state: "Lệnh chờ" })).toEqual({
      tone: "pending",
      text: "Chờ đợi",
    });
    // On hold keeps its own violet so it never reads as Pending order (orange).
    expect(agentTone({ ...agent, state: "Tạm khóa" })).toEqual({
      tone: "locked",
      text: "Tạm khóa",
    });
    expect(agentTone({ ...agent, state: "Short" })).toEqual({ tone: "short", text: "Short" });
    expect(agentTone({ ...agent, state: "Long" })).toEqual({ tone: "long", text: "Long" });
    // An unknown or empty state must never crash the card.
    expect(agentTone({ ...agent, state: "" }).text).toBe("Nghỉ ngơi");
  });

  it("says a budget-locked agent is on strike, not resting", () => {
    expect(agentStatusMessage("Tạm khóa")).toBe(
      "Nhân viên đang đình công do thiếu ngân sách.",
    );
    expect(agentStatusMessage("Nghỉ ngơi")).toBe(
      "Nhân viên đang nghỉ ngơi, vui lòng đừng làm phiền.",
    );
    expect(agentStatusMessage("Đang quét")).toBe(
      "Nhân viên đang phân tích thị trường.",
    );
    expect(agentStatusMessage("Lệnh chờ")).toBe(
      "Nhân viên đã có kế hoạch, chỉ chờ gió đông.",
    );
  });

  it("leaves the capital formula to the server (no client re-derivation)", () => {
    // `requiredCapital` used to live here and mirrored `qty × max(1, L × 7 %)` — a second
    // implementation that drifted from the backend (no fee/step, no reserved/equity) and
    // under-stated the money a losing position still needs. The numbers now arrive from
    // `GET /api/capital-preview` / the `/api/market` agent rows, so the lib must not export
    // any capital formula.
    const lib = futuresModule as Record<string, unknown>;
    expect(lib["requiredCapital"]).toBeUndefined();
    expect(lib["needOf"]).toBeUndefined();
  });

  describe("agent config validation", () => {
    const valid: AgentConfig = { coin: "BTC", leverage: 20, volume: 100, tpRatio: 50 };

    it("accepts a valid configuration", () => {
      expect(validateAgentConfig(valid)).toEqual({});
    });

    it("requires a coin", () => {
      expect(validateAgentConfig({ ...valid, coin: "" }).coin).toBe("Vui lòng nhập coin.");
    });

    it("rejects leverage above 50", () => {
      expect(validateAgentConfig({ ...valid, leverage: 51 }).leverage).toBe(
        "Đòn bẩy phải từ 1 đến 50.",
      );
    });

    it("rejects leverage below 1", () => {
      expect(validateAgentConfig({ ...valid, leverage: 0 }).leverage).toBe(
        "Đòn bẩy phải từ 1 đến 50.",
      );
    });

    it("ignores leverage entirely on the Spot tab", () => {
      // Spot rows are stored unleveraged (leverage 0) — that must validate.
      expect(validateAgentConfig({ ...valid, leverage: 0 }, "spot")).toEqual({});
      expect(validateAgentConfig({ ...valid, leverage: 0 }, "futures").leverage).toBeTruthy();
    });

    it("requires volume greater than zero", () => {
      expect(validateAgentConfig({ ...valid, volume: 0 }).volume).toBe(
        "Khối lượng phải lớn hơn 0 USDT.",
      );
    });

    it("does not impose an upper volume limit", () => {
      expect(validateAgentConfig({ ...valid, volume: 1000 }).volume).toBeUndefined();
    });

    it("requires a TP ratio from 0 to 100", () => {
      expect(validateAgentConfig({ ...valid, tpRatio: -5 }).tpRatio).toBe(
        "Tỷ trọng TP1 phải từ 0 đến 100%.",
      );
      expect(validateAgentConfig({ ...valid, tpRatio: 105 }).tpRatio).toBe(
        "Tỷ trọng TP1 phải từ 0 đến 100%.",
      );
    });
  });
});

describe("Telex typing in coin field", () => {
  it("preserves accents instead of inventing extra Telex keys when saving", () => {
    expect(normalizeCoin("ằ")).toBe("Ằ");
    expect(normalizeCoin("â")).toBe("Â");
    expect(normalizeCoin("đoge")).toBe("ĐOGE");
    expect(normalizeCoin("sól")).toBe("SÓL");
  });
});

describe("predictions horizon", () => {
  it("labels the two horizons exactly like the Spot agent's «Chế độ»", () => {
    expect(PREDICT_HORIZON_LABEL.short).toBe("Ngắn hạn");
    expect(PREDICT_HORIZON_LABEL.long).toBe("Dài hạn");
  });

  it("maps every spelling the chat accepts to the canonical API value", () => {
    // The buttons send the label itself.
    expect(predictHorizonFromText("Ngắn hạn")).toBe("short");
    expect(predictHorizonFromText("Dài hạn")).toBe("long");
    // Canonical values (what /api/predict/start receives) round-trip.
    expect(predictHorizonFromText("short")).toBe("short");
    expect(predictHorizonFromText("LONG")).toBe("long");
    // Typed answers: accents/case/spaces/trailing punctuation optional.
    expect(predictHorizonFromText("ngắn")).toBe("short");
    expect(predictHorizonFromText("ngan han")).toBe("short");
    expect(predictHorizonFromText("dai")).toBe("long");
    expect(predictHorizonFromText("dài hạn?")).toBe("long");
  });

  it("returns null for anything that is not a horizon", () => {
    expect(predictHorizonFromText("")).toBeNull();
    expect(predictHorizonFromText("btcusdt")).toBeNull();
    expect(predictHorizonFromText("không biết")).toBeNull();
    expect(predictHorizonFromText(undefined)).toBeNull();
  });
});
