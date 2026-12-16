import { fireEvent, render } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  PredictionsPage,
  resetPredictionsChatCache,
} from "@/components/futures/PredictionsPage";

vi.mock("@/components/futures/BottomNav", () => ({
  BottomNav: () => <nav aria-label="Điều hướng" />,
}));

describe("Predictions chat", () => {
  beforeEach(() => {
    // The chat lives across a remount (tab switch) — every test must start empty.
    resetPredictionsChatCache();
  });

  it("pins the newest message when the composer is tapped", () => {
    const view = render(<PredictionsPage />);
    const messages = view.getByLabelText("Tin nhắn Dự đoán");
    const container = messages.closest(".overflow-y-auto") as HTMLElement;
    Object.defineProperty(container, "scrollHeight", { configurable: true, value: 1200 });
    container.scrollTop = 0;

    fireEvent.focusIn(view.getByLabelText("Nhắn tin cho bot"));

    // Tapping the input must bring the latest message back into view (desktop/Telegram Web have
    // no keyboard resize to rely on); a second pin runs after the focus layout settles.
    expect(container.scrollTop).toBe(1200);
  });

  it("validates the coin as a Spot pair and asks for the horizon", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ valid: true, symbol: "ETH" }),
      }),
    );
    const view = render(<PredictionsPage />);
    const input = view.getByLabelText("Nhắn tin cho bot");

    fireEvent.change(input, { target: { value: "ETH" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));

    expect(view.getByText("ETH")).toBeInTheDocument();
    // The bot message types out at25ms/character → enough time is needed for90 characters to appear.
    // The wait must stay WELL BELOW this test's own timeout (the suite runs 14 files in
    // parallel, so a jsdom worker can starve the interval for a few seconds).
    expect(
      await view.findByText(/ngắn hạn hay dài hạn/, {}, { timeout: 30000 }),
    ).toBeInTheDocument();
    // The buttons unlock only AFTER the confirmation finishes typing, so wait for them.
    expect(
      await view.findByRole("button", { name: "Ngắn hạn" }, { timeout: 30000 }),
    ).toBeInTheDocument();
    expect(
      await view.findByRole("button", { name: "Dài hạn" }, { timeout: 30000 }),
    ).toBeInTheDocument();
    expect(input).toHaveValue("");
  }, 40000);

  it("rejects a coin that is not a Spot USDT pair", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          valid: false,
          symbol: "",
          message: "Không tìm thấy cặp XYZ hợp lệ với USDT. Ví dụ: BTC, ETH, SOL (hoặc BTCUSDT).",
        }),
      }),
    );
    const view = render(<PredictionsPage />);
    fireEvent.change(view.getByLabelText("Nhắn tin cho bot"), { target: { value: "XYZ" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));

    expect(
      await view.findByText(/không tìm thấy cặp XYZ/i, {}, { timeout: 30000 }),
    ).toBeInTheDocument();
    // No valid coin → the2 timeframe buttons are not shown.
    expect(view.queryByRole("button", { name: "Ngắn hạn" })).not.toBeInTheDocument();
  }, 40000);

  it("starts the analysis once the horizon is answered", async () => {
    const json = (body: unknown) =>
      Promise.resolve({
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => body,
      });
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (url.includes("/api/predict/coin")) return json({ valid: true, symbol: "ETH" });
        if (url.includes("/api/predict/start")) return json({ state: "running" });
        if (url.includes("/api/predict/status")) {
          return json({ state: "done", text: "KẾT QUẢ PHÂN TÍCH ETH" });
        }
        return Promise.resolve({
          ok: false,
          headers: { get: () => "application/json" },
          json: async () => ({}),
        });
      }),
    );
    const view = render(<PredictionsPage />);

    fireEvent.change(view.getByLabelText("Nhắn tin cho bot"), { target: { value: "ETH" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));
    fireEvent.click(await view.findByRole("button", { name: "Ngắn hạn" }, { timeout: 30000 }));

    expect(await view.findByText(/Đang kiểm tra khung/, {}, { timeout: 30000 })).toBeInTheDocument();
    expect(
      await view.findByText("KẾT QUẢ PHÂN TÍCH ETH", {}, { timeout: 30000 }),
    ).toBeInTheDocument();
  }, 60000);

  /** Every POST /api/predict/start body the page produced. */
  function stubPredictApi() {
    const starts: Array<{ coin?: string; horizon?: string }> = [];
    const json = (body: unknown) =>
      Promise.resolve({
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => body,
      });
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string, init?: RequestInit) => {
        if (url.includes("/api/predict/coin")) return json({ valid: true, symbol: "ETH" });
        if (url.includes("/api/predict/start")) {
          starts.push(JSON.parse(String(init?.body ?? "{}")));
          return json({ state: "running", symbol: "ETH", horizon: "short" });
        }
        if (url.includes("/api/predict/status")) {
          return json({ state: "done", text: "KẾT QUẢ PHÂN TÍCH ETH" });
        }
        return Promise.resolve({
          ok: false,
          headers: { get: () => "application/json" },
          json: async () => ({}),
        });
      }),
    );
    return starts;
  }

  it("sends the canonical short horizon for «Ngắn hạn»", async () => {
    const starts = stubPredictApi();
    const view = render(<PredictionsPage />);

    fireEvent.change(view.getByLabelText("Nhắn tin cho bot"), { target: { value: "ETH" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));
    fireEvent.click(await view.findByRole("button", { name: "Ngắn hạn" }, { timeout: 30000 }));

    expect(await view.findByText(/Đang kiểm tra khung/, {}, { timeout: 30000 })).toBeInTheDocument();
    // The backend picks the frame set from this value: short = the Futures set (4H/1H/15m).
    expect(starts).toEqual([{ coin: "ETH", horizon: "short" }]);
    // The chat shows the same label the Spot agent's "Chế độ" uses.
    expect(await view.findByText(/Đang kiểm tra khung "Ngắn hạn"/, {}, { timeout: 30000 }))
      .toBeInTheDocument();
  }, 60000);

  it("sends the canonical long horizon for «Dài hạn»", async () => {
    const starts = stubPredictApi();
    const view = render(<PredictionsPage />);

    fireEvent.change(view.getByLabelText("Nhắn tin cho bot"), { target: { value: "ETH" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));
    fireEvent.click(await view.findByRole("button", { name: "Dài hạn" }, { timeout: 30000 }));

    expect(await view.findByText(/Đang kiểm tra khung "Dài hạn"/, {}, { timeout: 30000 }))
      .toBeInTheDocument();
    expect(starts).toEqual([{ coin: "ETH", horizon: "long" }]);
  }, 60000);

  it("maps a typed horizon to the canonical value", async () => {
    const starts = stubPredictApi();
    const view = render(<PredictionsPage />);
    const input = view.getByLabelText("Nhắn tin cho bot");

    fireEvent.change(input, { target: { value: "ETH" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));
    // The user types the answer instead of tapping the button.
    fireEvent.change(await view.findByLabelText("Nhắn tin cho bot"), {
      target: { value: "dài hạn" },
    });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));

    expect(await view.findByText(/Đang kiểm tra khung "Dài hạn"/, {}, { timeout: 30000 }))
      .toBeInTheDocument();
    expect(starts).toEqual([{ coin: "ETH", horizon: "long" }]);
  }, 60000);

  it("keeps the coin and asks again when the answer is not a horizon", async () => {
    const starts = stubPredictApi();
    const view = render(<PredictionsPage />);
    const input = view.getByLabelText("Nhắn tin cho bot");

    fireEvent.change(input, { target: { value: "ETH" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));
    fireEvent.change(await view.findByLabelText("Nhắn tin cho bot"), {
      target: { value: "không biết" },
    });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));

    expect(
      await view.findByText(/Chọn "Ngắn hạn" hoặc "Dài hạn"/, {}, { timeout: 30000 }),
    ).toBeInTheDocument();
    // No job started, and the horizon buttons are still offered (the coin was kept).
    expect(starts).toEqual([]);
    expect(view.getByRole("button", { name: "Ngắn hạn" })).toBeInTheDocument();
    expect(view.getByRole("button", { name: "Dài hạn" })).toBeInTheDocument();
  }, 60000);

  it("clears the chat back to the greeting when asked with xoa / xoá", () => {
    const view = render(<PredictionsPage />);
    const input = view.getByLabelText("Nhắn tin cho bot");
    // Add1 message then clear → only the greeting remains.
    fireEvent.change(input, { target: { value: "BTC" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));
    expect(view.getAllByText("BTC").length).toBeGreaterThan(0);

    fireEvent.change(input, { target: { value: "xoá cho tôi" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));

    expect(view.getByText(/Xin chào! Mình là trợ lý Dự đoán/)).toBeInTheDocument();
    expect(view.queryByRole("button", { name: "Ngắn hạn" })).not.toBeInTheDocument();
    expect(input).toHaveValue("");
  });

  it("stamps the greeting with the real clock, not a fixed time", async () => {
    const view = render(<PredictionsPage />);
    expect(await view.findByText(/Xin chào!/)).toBeInTheDocument();

    const stamp = view.getAllByText(/^\d{2}:\d{2}$/)[0]?.textContent ?? "";
    const [h =0, m =0] = stamp.split(":").map(Number);
    const now = new Date();
    const diff = Math.abs(now.getHours() * 60 + now.getMinutes() - (h * 60 + m));
    expect(stamp).toMatch(/^\d{2}:\d{2}$/);
    expect(diff).toBeLessThanOrEqual(1);
  });

  it("limits typed or pasted predictions to 40 characters and sends only that value", () => {
    const view = render(<PredictionsPage />);
    const input = view.getByLabelText("Nhắn tin cho bot");
    fireEvent.change(input, { target: { value: "1".repeat(45) } });
    expect(input).toHaveValue("1".repeat(40));
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));
    expect(view.getByText("1".repeat(40))).toBeInTheDocument();
    expect(view.queryByText("1".repeat(41))).not.toBeInTheDocument();
  });

  it("preserves Vietnamese accents in predictions", () => {
    const view = render(<PredictionsPage />);
    const input = view.getByLabelText("Nhắn tin cho bot");
    fireEvent.change(input, { target: { value: "ằ" } });
    expect(input).toHaveValue("ằ");
  });

  it("does not clear chat when a coin ticker merely contains the substring xoa (e.g. XOAI)", async () => {
    const asked: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        const parsed = JSON.parse(String(init?.body ?? "{}")) as { coin?: string };
        if (parsed.coin) asked.push(parsed.coin);
        return Promise.resolve({
          ok: true,
          headers: { get: () => "application/json" },
          json: async () => ({ valid: false, symbol: "", message: "Không tìm thấy XOAI" }),
        });
      }),
    );
    const view = render(<PredictionsPage />);
    const input = view.getByLabelText("Nhắn tin cho bot");
    fireEvent.change(input, { target: { value: "XOAI" } });
    fireEvent.click(view.getByRole("button", { name: "Gửi tin nhắn" }));

    expect(view.getByText("XOAI")).toBeInTheDocument();
    expect(asked).toEqual(["XOAI"]);
  });
});
