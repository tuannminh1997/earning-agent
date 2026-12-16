/**
 * A2 — proof that the Binance API key + secret only ever exist in React state.
 *
 * The answer to "is the Binance key stored in the frontend?" is NO, and these
 * tests are the guard rails: no Web Storage, no IndexedDB, no cookie, no query
 * string, no console, no analytics, one same-origin POST, and the fields are
 * wiped from state the moment the value has been handed to the backend.
 */
import { fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiKeyModal,
  SettingsPage,
  resetSettingsCache,
} from "@/components/futures/SettingsPage";

const API_KEY = "AKIA1234567890ABCDEFGHIJKLMNOP";
const SECRET = "SECRET9876543210ZYXWVUTSRQPONM";

vi.mock("@/components/futures/BottomNav", () => ({
  BottomNav: () => <nav aria-label="Điều hướng" />,
}));

type FetchCall = { url: string; init: RequestInit | undefined };
type StorageWrite = { area: "local" | "session"; key: string; value: string };

/** Every entry currently persisted in a Storage area, key + value. */
function dumpStorage(area: Storage): { key: string; value: string }[] {
  const entries: { key: string; value: string }[] = [];
  for (let index = 0; index < area.length; index += 1) {
    const key = area.key(index);
    if (key === null) continue;
    entries.push({ key, value: area.getItem(key) ?? "" });
  }
  return entries;
}

/**
 * Records every Web Storage write while still performing it.
 *
 * The spy MUST live on `Storage.prototype`. jsdom's `window.localStorage` is a
 * proxy whose named properties become storage entries, so `vi.spyOn(window
 * .localStorage, "setItem")` defines an own property — which jsdom stores as an
 * entry literally named "setItem" holding the spy's source text. That made
 * `localStorage.length` 1 for a completely credential-free render. A prototype
 * spy observes the same calls without creating an entry.
 */
function spyStorageWrites(): StorageWrite[] {
  const writes: StorageWrite[] = [];
  const proto = Storage.prototype;
  const originalSetItem = proto.setItem;
  vi.spyOn(proto, "setItem").mockImplementation(function (
    this: Storage,
    key: string,
    value: string,
  ) {
    writes.push({
      area: this === window.localStorage ? "local" : "session",
      key: String(key),
      value: String(value),
    });
    originalSetItem.call(this, key, value);
  });
  return writes;
}

function stubSettings(json: Record<string, unknown> = { api_status: "missing" }) {
  const calls: FetchCall[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        json: async () => json,
      });
    }),
  );
  return calls;
}

/** Every console method as a spy so a stray log of the secret fails the test. */
function spyConsole() {
  const spies = {
    log: vi.spyOn(console, "log").mockImplementation(() => {}),
    info: vi.spyOn(console, "info").mockImplementation(() => {}),
    debug: vi.spyOn(console, "debug").mockImplementation(() => {}),
    warn: vi.spyOn(console, "warn").mockImplementation(() => {}),
    error: vi.spyOn(console, "error").mockImplementation(() => {}),
  };
  return spies;
}

function consoleOutput(spies: ReturnType<typeof spyConsole>): string {
  return Object.values(spies)
    .flatMap((spy) => spy.mock.calls)
    .flat()
    .map((arg) => (typeof arg === "string" ? arg : JSON.stringify(arg ?? "")))
    .join("\n");
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  resetSettingsCache();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

async function openAndFill(view: ReturnType<typeof render>) {
  fireEvent.click(await view.findByRole("button", { name: "Thêm API key" }));
  const dialog = await view.findByRole("dialog", { name: "Thêm API key" });
  fireEvent.change(view.getByLabelText("Public API key"), { target: { value: API_KEY } });
  fireEvent.change(view.getByLabelText("Secret API key"), { target: { value: SECRET } });
  return dialog;
}

describe("Binance credentials never leave React state", () => {
  it("POSTs the pair once to /api/key, in the body of a same-origin request", async () => {
    const calls = stubSettings({ api_status: "missing", is_admin: false });
    const view = render(<SettingsPage />);
    await openAndFill(view);

    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));

    await waitFor(() => {
      expect(calls.some((call) => call.url === "/api/key")).toBe(true);
    });
    const keyCall = calls.find((call) => call.url === "/api/key")!;
    expect(calls.filter((call) => call.url === "/api/key")).toHaveLength(1);
    expect(keyCall.init?.method).toBe("POST");
    expect(JSON.parse(String(keyCall.init?.body))).toEqual({
      api_key: API_KEY,
      secret: SECRET,
    });
    // Same origin only: a relative path can never be pointed elsewhere.
    expect(keyCall.url.startsWith("/")).toBe(true);
    expect(keyCall.url).not.toContain("?");
  });

  it("never writes the pair to Web Storage, IndexedDB or a cookie", async () => {
    stubSettings({ api_status: "missing", is_admin: false });
    const writes = spyStorageWrites();
    const idbOpen = vi.fn();
    vi.stubGlobal("indexedDB", { open: idbOpen });
    const view = render(<SettingsPage />);
    await openAndFill(view);

    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));
    await waitFor(() => expect(window.localStorage.length).toBe(0));

    // Nothing was written at all — no theme, no focus, no chat cache, nothing.
    expect(writes).toEqual([]);
    expect(idbOpen).not.toHaveBeenCalled();
    expect(document.cookie).toBe("");
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    // Belt and braces: WHATEVER ends up in either area later, no entry may carry
    // the key or the secret in its name or its value.
    const persisted = [
      ...dumpStorage(window.localStorage),
      ...dumpStorage(window.sessionStorage),
    ].flatMap((entry) => [entry.key, entry.value]);
    for (const text of persisted) {
      expect(text).not.toContain(API_KEY);
      expect(text).not.toContain(SECRET);
    }
    // Nothing was smuggled into the DOM either (a hidden input, a data attribute…).
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(document.body.innerHTML).not.toContain(API_KEY);
  });

  it("leaves the pair nowhere but the POST body once submitted", async () => {
    const calls = stubSettings({ api_status: "ok", is_admin: true });
    const writes = spyStorageWrites();
    const spies = spyConsole();
    // `open` stays true (onOpenChange is ignored) so the component's own state is
    // observable: a secret left in memory would still be in the inputs.
    const view = render(
      <ApiKeyModal open mode="add" onOpenChange={() => {}} onSuccess={() => {}} />,
    );
    const keyInput = view.getByLabelText("Public API key");
    const secretInput = view.getByLabelText("Secret API key");
    fireEvent.change(keyInput, { target: { value: API_KEY } });
    fireEvent.change(secretInput, { target: { value: SECRET } });
    // Before submit the pair is in React state / the inputs, by design.
    expect(keyInput).toHaveValue(API_KEY);
    expect(secretInput).toHaveValue(SECRET);

    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));
    await waitFor(() => expect(calls.some((call) => call.url === "/api/key")).toBe(true));

    // 1. React state is wiped: neither input still holds a credential.
    await waitFor(() => expect(view.getByLabelText("Secret API key")).toHaveValue(""));
    expect(view.getByLabelText("Public API key")).toHaveValue("");

    // 2. The pair travelled exactly once, in the body of that one POST.
    const keyCalls = calls.filter((call) => call.url === "/api/key");
    expect(keyCalls).toHaveLength(1);
    const keyCall = keyCalls[0]!;
    expect(keyCall.init?.method).toBe("POST");
    expect(JSON.parse(String(keyCall.init?.body))).toEqual({
      api_key: API_KEY,
      secret: SECRET,
    });

    // 3. …and appeared nowhere else: not in a URL, a header, the console, Web
    //    Storage, a cookie or the rendered DOM.
    const everywhereElse = [
      ...calls.map((call) => `${call.url} ${JSON.stringify(call.init?.headers ?? {})}`),
      ...writes.map((write) => `${write.area}:${write.key}=${write.value}`),
      ...dumpStorage(window.localStorage).flatMap((entry) => [entry.key, entry.value]),
      ...dumpStorage(window.sessionStorage).flatMap((entry) => [entry.key, entry.value]),
      document.cookie,
      document.body.innerHTML,
      consoleOutput(spies),
    ].join("\n");
    expect(everywhereElse).not.toContain(API_KEY);
    expect(everywhereElse).not.toContain(SECRET);
  });

  it("keeps the secret out of the console and out of the URL", async () => {
    const calls = stubSettings({ api_status: "missing", is_admin: false });
    const spies = spyConsole();
    const view = render(<SettingsPage />);
    await openAndFill(view);

    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));
    await waitFor(() => expect(calls.some((call) => call.url === "/api/key")).toBe(true));

    const output = consoleOutput(spies);
    expect(output).not.toContain(SECRET);
    expect(output).not.toContain(API_KEY);
    for (const call of calls) {
      expect(call.url).not.toContain(SECRET);
      expect(call.url).not.toContain(API_KEY);
      expect(call.url).not.toContain("initData");
    }
  });

  it("sends initData in a header, never as a query parameter", async () => {
    const calls = stubSettings({ api_status: "missing", is_admin: false });
    (window as unknown as { Telegram?: unknown }).Telegram = {
      WebApp: { initData: "auth_date=1&hash=abc&user=%7B%7D" },
    };
    const view = render(<SettingsPage />);
    await openAndFill(view);

    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));
    await waitFor(() => expect(calls.some((call) => call.url === "/api/key")).toBe(true));

    const keyCall = calls.find((call) => call.url === "/api/key")!;
    const headers = keyCall.init?.headers as Record<string, string>;
    expect(headers["X-Telegram-Init-Data"]).toBe("auth_date=1&hash=abc&user=%7B%7D");
    for (const call of calls) {
      expect(call.url.startsWith("/")).toBe(true);
      expect(call.url).not.toContain("auth_date");
      expect(call.url).not.toContain("hash=");
    }
    delete (window as unknown as { Telegram?: unknown }).Telegram;
  });

  it("marks the secret input as a masked field", async () => {
    stubSettings({ api_status: "missing", is_admin: false });
    const view = render(<SettingsPage />);
    await openAndFill(view);

    const secret = view.getByLabelText("Secret API key");
    expect(secret).toHaveAttribute("type", "password");
    expect(secret).toHaveAttribute("autocomplete", "new-password");
  });
});

describe("credential state is wiped", () => {
  it("clears both fields as soon as the pair has been submitted", async () => {
    // `open` stays true (onOpenChange is ignored) so the component's OWN state is
    // observable: a secret left in memory would still be in the inputs.
    stubSettings({ ok: true, api_status: "ok" });
    const view = render(
      <ApiKeyModal open mode="add" onOpenChange={() => {}} onSuccess={() => {}} />,
    );

    fireEvent.change(view.getByLabelText("Public API key"), { target: { value: API_KEY } });
    fireEvent.change(view.getByLabelText("Secret API key"), { target: { value: SECRET } });
    expect(view.getByLabelText("Secret API key")).toHaveValue(SECRET);

    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));

    await waitFor(() => expect(view.getByLabelText("Secret API key")).toHaveValue(""));
    expect(view.getByLabelText("Public API key")).toHaveValue("");
  });

  it("clears the fields after a rejected key and shows a curated message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve({
          ok: false,
          status: 400,
          headers: { get: () => "application/json" },
          json: async () => ({ error: "API key không hợp lệ" }),
        }),
      ),
    );
    const view = render(
      <ApiKeyModal open mode="add" onOpenChange={() => {}} onSuccess={() => {}} />,
    );

    fireEvent.change(view.getByLabelText("Public API key"), { target: { value: API_KEY } });
    fireEvent.change(view.getByLabelText("Secret API key"), { target: { value: SECRET } });
    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));

    expect(await view.findByText("API key không hợp lệ")).toBeInTheDocument();
    expect(view.getByLabelText("Secret API key")).toHaveValue("");
    expect(view.getByLabelText("Public API key")).toHaveValue("");
  });

  it("clears the fields when the sheet is closed", async () => {
    stubSettings({ api_status: "missing", is_admin: false });
    const view = render(<SettingsPage />);
    await openAndFill(view);

    fireEvent.click(view.getByRole("button", { name: "Đóng" }));
    fireEvent.click(await view.findByRole("button", { name: "Thêm API key" }));

    expect(view.getByLabelText("Secret API key")).toHaveValue("");
    expect(view.getByLabelText("Public API key")).toHaveValue("");
  });

  it("never paints raw backend internals", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve({
          ok: false,
          status: 500,
          headers: { get: () => "application/json" },
          json: async () => ({
            error:
              'Traceback (most recent call last): File "/opt/teopard_bot/api/server.py", line 12',
          }),
        }),
      ),
    );
    const view = render(
      <ApiKeyModal open mode="add" onOpenChange={() => {}} onSuccess={() => {}} />,
    );

    fireEvent.change(view.getByLabelText("Public API key"), { target: { value: API_KEY } });
    fireEvent.change(view.getByLabelText("Secret API key"), { target: { value: SECRET } });
    fireEvent.click(view.getByRole("button", { name: "Lưu API key" }));

    expect(await view.findByText("API key không hợp lệ")).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain("Traceback");
    expect(document.body.innerHTML).not.toContain("/opt/teopard_bot");
  });
});
