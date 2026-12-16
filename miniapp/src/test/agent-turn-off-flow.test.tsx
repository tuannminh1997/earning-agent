import { act, fireEvent, render, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => vi.fn(),
}));
vi.mock("@/components/futures/BottomNav", () => ({ BottomNav: () => null }));
vi.mock("@/components/futures/ConfigDrawer", () => ({ ConfigDrawer: () => null }));
vi.mock("@/components/futures/TelegramSheet", () => ({ TelegramSheet: () => null }));
vi.mock("@/components/futures/SettingsPage", () => ({
  getCachedSettings: () => ({
    has_key: true,
    api_key_masked: "ABCD...1234",
    permissions: { futures: true, spot: true },
    plan_notifications: true,
    telegram_linked: true,
  }),
  prefetchSettings: () => Promise.resolve(null),
}));
const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("sonner", () => ({
  toast: {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
  },
}));

import { TradingDashboard } from "@/components/futures/TradingDashboard";

function jsonResponse(body: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => "application/json" },
    json: async () => body,
  };
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("Turn off active agent flow — confirm popup → draft switch & badge flip → Save → user_controlled", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    toastSuccess.mockReset();
    toastError.mockReset();
  });

  it("asks confirmation for an agent with a live plan, flips switch + badge to OFF on OK, and saves cleanly", async () => {
    const postBodies: Array<Record<string, unknown>> = [];
    let totoEnabled = true;

    const buildMarketPayload = () => ({
      market: "futures",
      balance: 250,
      pnl_today: 12.4,
      max_agents: 2,
      user_enabled: true,
      symbols: totoEnabled ? ["BTCUSDT", "ETHUSDT"] : ["ETHUSDT"],
      pnl_series: [{ day: "2026-12-19", pnl: 12.4 }],
      agents: [
        {
          name: "ToTo",
          symbol: "BTCUSDT",
          enabled: totoEnabled,
          has_config: true,
          has_plan: totoEnabled,
          state: totoEnabled ? "Long" : "Nghỉ ngơi",
          leverage: 20,
          qty: "50",
          tp1_share: 1.0,
          last_scan_at: "2026-12-19T08:00:00+00:00",
          plan: totoEnabled
            ? {
                direction: "LONG",
                entry: 100000,
                sl: 97000,
                tp1: 104500,
                tp2: null,
                mark_price: 100500,
                entry_filled: true,
                sl_filled: false,
                tp1_filled: false,
                tp2_filled: false,
              }
            : null,
        },
        {
          name: "NiNi",
          symbol: "ETHUSDT",
          enabled: true,
          has_config: true,
          has_plan: false,
          state: "Đang quét",
          leverage: 10,
          qty: "50",
          tp1_share: 1.0,
          last_scan_at: "2026-12-19T08:00:00+00:00",
          plan: null,
        },
      ],
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const target = String(url);
        if (target.includes("/api/market-agents") && init?.method === "POST") {
          const parsed = JSON.parse(String(init.body || "{}")) as Record<string, unknown>;
          postBodies.push(parsed);
          if (parsed["dry_run"]) {
            return jsonResponse({ error: "Không được gọi dry_run khi chỉ tắt hoặc hoàn tác nháp!" }, 400);
          }
          totoEnabled = false;
          return jsonResponse({
            symbols: ["ETHUSDT"],
            user_enabled: true,
            user_controlled_symbols: ["BTCUSDT"],
          });
        }
        if (target.includes("market=spot")) {
          return jsonResponse({ market: "spot", balance: 0, pnl_today: 0, agents: [], symbols: [], pnl_series: [] });
        }
        return jsonResponse(buildMarketPayload());
      }),
    );

    const view = render(<TradingDashboard />);
    await flush();

    // 1. Open «Chọn nhân viên»
    fireEvent.click(view.getByRole("button", { name: /Chọn nhân viên/i }));
    await flush();

    const sheetDialog = view.getByRole("dialog", { name: "Chọn nhân viên" });
    const totoSwitch = within(sheetDialog).getByRole("switch", { name: "Bật/tắt ToTo" });
    const saveBtn = within(sheetDialog).getByRole("button", { name: "Lưu thay đổi" });
    expect(totoSwitch).toHaveAttribute("aria-checked", "true");
    expect(saveBtn).toBeDisabled();

    // 2. Click switch on ToTo (who holds a live Long order) -> confirm popup opens, switch stays ON
    fireEvent.click(totoSwitch);
    await flush();

    expect(view.getByText(/Tắt nhân viên ToTo đang có lệnh\?/)).toBeInTheDocument();
    expect(totoSwitch).toHaveAttribute("aria-checked", "true");

    // 3. Cancel first («Huỷ») -> switch & badge stay ON, Save remains disabled
    fireEvent.click(view.getByRole("button", { name: "Huỷ" }));
    await flush();
    expect(view.queryByText(/Tắt nhân viên ToTo đang có lệnh\?/)).toBeNull();
    expect(totoSwitch).toHaveAttribute("aria-checked", "true");
    expect(saveBtn).toBeDisabled();

    // 4. Click switch again and confirm («Tắt agent») -> BOTH switch and row/badge flip to OFF!
    fireEvent.click(totoSwitch);
    await flush();
    fireEvent.click(view.getByRole("button", { name: "Tắt agent" }));
    await flush();

    expect(totoSwitch).toHaveAttribute("aria-checked", "false");
    const rows = Array.from(sheetDialog.querySelectorAll<HTMLElement>("div[data-state]"));
    expect(rows[0]!.dataset["state"]).toBe("off");
    const totoBadge = rows[0]!.querySelector<HTMLElement>("[data-agent-state-badge]");
    expect(totoBadge).toHaveAttribute("data-agent-state-badge", "off");
    expect(totoBadge).toHaveAttribute("title", "Đang tắt");
    expect(within(sheetDialog).getByText(/Đang chọn/)).toHaveTextContent(/Đang chọn\s*1\s*\/\s*2\s*nhân viên/);
    expect(saveBtn).toBeEnabled();

    // 5. Reverting ToTo back to ON before saving flips locally without calling remote dry_run
    fireEvent.click(totoSwitch);
    await flush();
    expect(totoSwitch).toHaveAttribute("aria-checked", "true");
    expect(rows[0]!.dataset["state"]).toBe("on");
    expect(postBodies).toHaveLength(0);
    expect(toastError).not.toHaveBeenCalled();

    // 6. Toggle OFF again -> confirm «Tắt agent» -> click «Lưu thay đổi»
    fireEvent.click(totoSwitch);
    await flush();
    fireEvent.click(view.getByRole("button", { name: "Tắt agent" }));
    await flush();
    expect(totoSwitch).toHaveAttribute("aria-checked", "false");
    expect(saveBtn).toBeEnabled();

    fireEvent.click(saveBtn);
    await flush();
    await flush();

    expect(postBodies).toEqual([{ market: "futures", symbols: ["ETHUSDT"] }]);
    expect(toastSuccess).toHaveBeenCalledWith("Đã cập nhật: ToTo");
    expect(toastError).not.toHaveBeenCalled();
  });
});
