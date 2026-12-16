import { fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SettingsPage, resetSettingsCache } from "@/components/futures/SettingsPage";

vi.mock("@/components/futures/BottomNav", () => ({
  BottomNav: () => <nav aria-label="Điều hướng" />,
}));

afterEach(() => {
  vi.unstubAllGlobals();
  resetSettingsCache();
});

function mockSettings(data: Record<string, unknown>) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => data,
    }),
  );
}

describe("Settings roles", () => {
  it("renders the last known API key and admin status instantly when reopened", async () => {
    mockSettings({ is_admin: true, api_status: "ok" });
    const first = render(<SettingsPage />);
    await first.findByRole("region", { name: "Khu vực Admin" });
    first.unmount();

    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const view = render(<SettingsPage />);
    expect(view.getByRole("region", { name: "Khu vực Admin" })).toBeInTheDocument();
    expect(view.queryByRole("button", { name: "Thêm API key" })).not.toBeInTheDocument();
  });

  it("keeps the admin area hidden until the backend confirms is_admin", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const view = render(<SettingsPage />);

    expect(view.queryByRole("region", { name: "Khu vực Admin" })).not.toBeInTheDocument();
    expect(view.getByRole("region", { name: "Khu vực User" })).toBeInTheDocument();
    expect(view.queryByRole("status")).not.toBeInTheDocument();
  });

  it("shows both admin and user areas for an admin", async () => {
    mockSettings({ is_admin: true });
    const view = render(<SettingsPage />);

    expect(await view.findByRole("region", { name: "Khu vực Admin" })).toBeInTheDocument();
    expect(view.getByRole("region", { name: "Khu vực User" })).toBeInTheDocument();
  });

  it("hides the admin area but keeps user settings for a non-admin", async () => {
    mockSettings({ is_admin: false });
    const view = render(<SettingsPage />);

    expect(await view.findByRole("region", { name: "Khu vực User" })).toBeInTheDocument();
    expect(view.queryByRole("region", { name: "Khu vực Admin" })).not.toBeInTheDocument();
  });

  it("hides server info from a user the admin has not added", async () => {
    mockSettings({ is_admin: false, authorized: false });
    const view = render(<SettingsPage />);

    expect(await view.findByRole("region", { name: "Khu vực User" })).toBeInTheDocument();
    expect(view.queryByRole("region", { name: "Thông tin máy chủ" })).not.toBeInTheDocument();
  });

  it("shows server info once the admin has added the user", async () => {
    mockSettings({ is_admin: false, authorized: true, bot_ip: "174.138.24.111" });
    const view = render(<SettingsPage />);

    expect(await view.findByRole("region", { name: "Thông tin máy chủ" })).toBeInTheDocument();
    expect(view.getByText("174.138.24.111")).toBeInTheDocument();
  });

  it("keeps server info hidden until the backend answers", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    const view = render(<SettingsPage />);

    expect(view.getByRole("region", { name: "Khu vực User" })).toBeInTheDocument();
    expect(view.queryByRole("region", { name: "Thông tin máy chủ" })).not.toBeInTheDocument();
  });

  it("tells a user outside the admin list that the account is not activated", async () => {
    mockSettings({ authorized: false, is_admin: false });
    const view = render(<SettingsPage />);

    expect(await view.findByText("Tài khoản chưa được kích hoạt.")).toBeInTheDocument();
    // The User ID is still visible so it can be sent to the admin.
    expect(view.getByRole("region", { name: "Khu vực User" })).toBeInTheDocument();
    expect(view.queryByRole("region", { name: "Khu vực Admin" })).not.toBeInTheDocument();
  });

  it("hides the activation banner once the user is authorized", async () => {
    mockSettings({ authorized: true, is_admin: false });
    const view = render(<SettingsPage />);

    expect(await view.findByRole("region", { name: "Khu vực User" })).toBeInTheDocument();
    expect(view.queryByText("Tài khoản chưa được kích hoạt.")).not.toBeInTheDocument();
    // The Admin area is still for admins only.
    expect(view.queryByRole("region", { name: "Khu vực Admin" })).not.toBeInTheDocument();
  });

  it("asks for confirmation before removing a user", async () => {
    // The user list comes from the API — the bundle carries no sample row.
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url === "/api/users") {
          return Promise.resolve({
            ok: true,
            headers: { get: () => "application/json" },
            json: async () => ({ users: [{ user_id: 9057620102, username: "Ha" }] }),
          });
        }
        return Promise.resolve({
          ok: true,
          headers: { get: () => "application/json" },
          json: async () => ({ is_admin: true }),
        });
      }),
    );
    const view = render(<SettingsPage />);

    fireEvent.click(await view.findByRole("button", { name: "Thêm/Xóa user" }));
    fireEvent.click(await view.findByRole("button", { name: "Xóa" }));

    expect(view.getByRole("dialog", { name: "Xác nhận xóa Ha" })).toBeInTheDocument();
    expect(view.getByText("Bạn có muốn xóa Ha khỏi danh sách không?")).toBeInTheDocument();
    fireEvent.click(view.getByRole("button", { name: "Huỷ" }));
    expect(view.getByText("Ha")).toBeInTheDocument();
  });

  it("shows an empty user list instead of a hard-coded sample user", async () => {
    mockSettings({ is_admin: true });
    const view = render(<SettingsPage />);

    fireEvent.click(await view.findByRole("button", { name: "Thêm/Xóa user" }));

    expect(await view.findByText("Chưa có user nào.")).toBeInTheDocument();
    expect(view.queryByRole("button", { name: "Xóa" })).not.toBeInTheDocument();
  });

  it("keeps the agent stepper read-only and limited from 1 to 5", async () => {
    mockSettings({ is_admin: true });
    const view = render(<SettingsPage />);

    fireEvent.click(await view.findByRole("button", { name: "Kích hoạt agent" }));
    const input = view.getByLabelText("Số lượng agent");
    const decrease = view.getByRole("button", { name: "Giảm số lượng agent" });

    expect(input).toHaveAttribute("readonly");
    expect(input).toHaveValue("5");
    expect(view.getByRole("button", { name: "Tăng số lượng agent" })).toBeDisabled();
    for (let i = 0; i < 5; i += 1) fireEvent.click(decrease);
    expect(input).toHaveValue("1");
    expect(decrease).toBeDisabled();
  });

  it("enables Add only after the admin enters a user ID", async () => {
    mockSettings({ is_admin: true });
    const view = render(<SettingsPage />);

    fireEvent.click(await view.findByRole("button", { name: "Thêm/Xóa user" }));
    const addButton = view.getByRole("button", { name: "Thêm" });
    expect(addButton).toBeDisabled();

    fireEvent.change(view.getByLabelText("Thêm User ID"), { target: { value: "123456" } });
    expect(addButton).toBeEnabled();

    fireEvent.change(view.getByLabelText("Thêm User ID"), { target: { value: "   " } });
    expect(addButton).toBeDisabled();
  });

  it("shows the backend's nonexistent-user message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url === "/api/users") {
          return Promise.resolve({
            ok: false,
            status: 404,
            headers: { get: () => "application/json" },
            json: async () => ({ error: "user_not_found" }),
          });
        }
        return Promise.resolve({ ok: true, json: async () => ({ is_admin: true }) });
      }),
    );
    const view = render(<SettingsPage />);

    fireEvent.click(await view.findByRole("button", { name: "Thêm/Xóa user" }));
    fireEvent.change(view.getByLabelText("Thêm User ID"), { target: { value: "123456" } });
    fireEvent.click(view.getByRole("button", { name: "Thêm" }));

    expect(await view.findByRole("alert")).toHaveTextContent("User không tồn tại.");
  });

  it("keeps the notification setting when the static preview has no API", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url === "/api/notification-settings") {
          return Promise.resolve({ ok: false, headers: { get: () => "text/html" } });
        }
        return Promise.resolve({ ok: true, json: async () => ({ is_admin: true }) });
      }),
    );
    const view = render(<SettingsPage />);
    const toggle = await view.findByRole("switch", { name: "Bật/Tắt thông báo" });

    fireEvent.click(toggle);

    await waitFor(() => expect(toggle).toBeEnabled());
    expect(toggle).toBeChecked();
  });

  it("restores the notification setting when the real API rejects it", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url === "/api/notification-settings") {
          return Promise.resolve({
            ok: false,
            headers: { get: () => "application/json" },
            json: async () => ({ error: "save_failed" }),
          });
        }
        return Promise.resolve({ ok: true, json: async () => ({ is_admin: true }) });
      }),
    );
    const view = render(<SettingsPage />);
    const toggle = await view.findByRole("switch", { name: "Bật/Tắt thông báo" });

    fireEvent.click(toggle);

    await waitFor(() => expect(toggle).toBeEnabled());
    expect(toggle).not.toBeChecked();
  });

  it("asks for confirmation before turning notifications OFF", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url === "/api/notification-settings") {
          return Promise.resolve({ ok: true, headers: { get: () => "application/json" }, json: async () => ({}) });
        }
        return Promise.resolve({ ok: true, json: async () => ({ is_admin: false, plan_notifications_enabled: true }) });
      }),
    );
    const view = render(<SettingsPage />);
    const toggle = await view.findByRole("switch", { name: "Bật/Tắt thông báo" });
    await waitFor(() => expect(toggle).toBeChecked());

    fireEvent.click(toggle);

    // Nothing is saved yet — the confirmation sheet is what blocks it.
    expect(view.getByRole("dialog", { name: "Xác nhận tắt thông báo" })).toBeInTheDocument();
    expect(view.getByText("Bạn có muốn tắt thông báo không?")).toBeInTheDocument();
    expect(toggle).toBeChecked();
  });

  it("keeps notifications ON when the mute confirmation is cancelled", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url === "/api/notification-settings") {
          return Promise.resolve({ ok: true, headers: { get: () => "application/json" }, json: async () => ({}) });
        }
        return Promise.resolve({ ok: true, json: async () => ({ is_admin: false, plan_notifications_enabled: true }) });
      }),
    );
    const view = render(<SettingsPage />);
    const toggle = await view.findByRole("switch", { name: "Bật/Tắt thông báo" });
    await waitFor(() => expect(toggle).toBeChecked());

    fireEvent.click(toggle);
    fireEvent.click(view.getByRole("button", { name: "Huỷ" }));

    expect(view.queryByRole("dialog", { name: "Xác nhận tắt thông báo" })).not.toBeInTheDocument();
    expect(toggle).toBeChecked();
  });

  it("saves OFF only after the mute confirmation is accepted", async () => {
    const calls: boolean[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url === "/api/notification-settings") {
          calls.push(JSON.parse(String(init?.body)).plan_notifications_enabled);
          return Promise.resolve({ ok: true, headers: { get: () => "application/json" }, json: async () => ({}) });
        }
        return Promise.resolve({ ok: true, json: async () => ({ is_admin: false, plan_notifications_enabled: true }) });
      }),
    );
    const view = render(<SettingsPage />);
    const toggle = await view.findByRole("switch", { name: "Bật/Tắt thông báo" });
    await waitFor(() => expect(toggle).toBeChecked());

    fireEvent.click(toggle);
    expect(calls).toHaveLength(0);

    fireEvent.click(view.getByRole("button", { name: "Tắt thông báo" }));

    await waitFor(() => expect(toggle).not.toBeChecked());
    expect(calls).toEqual([false]);
  });

  it("turns notifications ON without asking", async () => {
    const calls: boolean[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url === "/api/notification-settings") {
          calls.push(JSON.parse(String(init?.body)).plan_notifications_enabled);
          return Promise.resolve({ ok: true, headers: { get: () => "application/json" }, json: async () => ({}) });
        }
        return Promise.resolve({ ok: true, json: async () => ({ is_admin: false, plan_notifications_enabled: false }) });
      }),
    );
    const view = render(<SettingsPage />);
    const toggle = await view.findByRole("switch", { name: "Bật/Tắt thông báo" });
    await waitFor(() => expect(toggle).not.toBeChecked());

    fireEvent.click(toggle);

    await waitFor(() => expect(toggle).toBeChecked());
    expect(view.queryByRole("dialog", { name: "Xác nhận tắt thông báo" })).not.toBeInTheDocument();
    expect(calls).toEqual([true]);
  });

  it("toggles dark mode from Cài đặt and persists it on <html>", async () => {
    mockSettings({ is_admin: false });
    // Explicit: the suite's localStorage is shared, so pin the stored choice to the default.
    window.localStorage.removeItem("teopard-theme");
    document.documentElement.classList.add("dark");
    const view = render(<SettingsPage />);

    const toggle = await view.findByRole("switch", { name: "Bật/Tắt chế độ tối" });
    // Dark is the default.
    expect(toggle).toBeChecked();

    fireEvent.click(toggle);

    expect(document.documentElement.classList.contains("dark")).toBe(false);
    expect(window.localStorage.getItem("teopard-theme")).toBe("light");

    fireEvent.click(toggle);
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(window.localStorage.getItem("teopard-theme")).toBe("dark");
  });

  it("blurs API inputs and removes the scroll lock when the modal closes", async () => {
    mockSettings({ is_admin: false, api_status: "missing" });
    const view = render(<SettingsPage />);

    fireEvent.click(await view.findByRole("button", { name: "Thêm API key" }));
    const dialog = view.getByRole("dialog", { name: "Thêm API key" });
    const input = view.getByLabelText("Public API key");
    input.focus();

    expect(document.activeElement).toBe(input);
    expect(document.body).toHaveClass("drawer-open");
    expect(dialog.className).toMatch(/max-h-\[\d+dvh\]/);

    fireEvent.click(view.getByRole("button", { name: "Đóng" }));

    expect(view.queryByRole("dialog", { name: "Thêm API key" })).not.toBeInTheDocument();
    expect(document.activeElement).toBe(document.body);
    expect(document.body).not.toHaveClass("drawer-open");
  });

  it("distinguishes broken API keys from connected ones and renders permission_errors", async () => {
    mockSettings({
      is_admin: false,
      api_status: "broken",
      permissions: { futures: false, spot: false },
      permission_errors: { futures: "API key/secret sai hoặc thiếu quyền Futures." },
    });
    const view = render(<SettingsPage />);

    expect(await view.findByText("Cần nhập lại")).toBeInTheDocument();
    expect(view.queryByText("Đã kết nối")).not.toBeInTheDocument();
    expect(view.getByText("Không đọc được API key đã lưu — vui lòng nhập lại")).toBeInTheDocument();
    expect(view.getByRole("button", { name: "Nhập lại API key" })).toBeInTheDocument();
    expect(view.getByRole("button", { name: "Gỡ API key" })).toBeInTheDocument();
    expect(view.getByText("API key/secret sai hoặc thiếu quyền Futures.")).toBeInTheDocument();
  });
});
