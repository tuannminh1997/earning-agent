import { fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CAPITAL_BALANCE_UNREADABLE_MESSAGE,
  CAPITAL_PREVIEW_DEBOUNCE_MS,
  CAPITAL_PREVIEW_PENDING_TEXT,
  ConfigDrawer,
} from "@/components/futures/ConfigDrawer";
import type { Agent } from "@/lib/futures";
import { previewCalls, stubCapitalFetch } from "./capital-preview-fake";

/**
 * A15 / A16 / A17 — the three guards the Config Drawer was missing around the server preview.
 *
 * The drawer holds NO capital arithmetic: `GET /api/capital-preview` runs the very function the
 * save gate runs (`core.analyze.capital_save_plan`), so every test below only checks WHAT the
 * drawer does with an answer — and what it refuses to do without one.
 */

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
  position: null,
  progress: 0,
};

/**
 * The row as `/api/market` paints it for the STORED config (`required` / `reserved` / `need`).
 * 100 @ x20 → 140. It belongs to the SAVED config, never to the candidate being edited.
 */
const storedCapital = { required: 140, reserved: 0, need: 140, parts: [] };

type FetchMock = ReturnType<typeof stubCapitalFetch>;

function renderDrawer(options: {
  balance?: number | null;
  fakeBalance?: number | null;
  latencyMs?: number;
  agentOverride?: Partial<Agent>;
}) {
  const fetchMock = stubCapitalFetch({
    balance: options.fakeBalance === undefined ? 100000 : options.fakeBalance,
    ...(options.latencyMs ? { latencyMs: options.latencyMs } : {}),
  });
  const onSave = vi.fn();
  const props = {
    agent: { ...agent, ...options.agentOverride },
    market: "futures" as const,
    balance: options.balance === undefined ? null : options.balance,
    onOpenChange: vi.fn(),
    onSave,
  };
  const view = render(<ConfigDrawer {...props} />);
  return { view, onSave, fetchMock, props };
}

function previewRequests(fetchMock: FetchMock) {
  return previewCalls(fetchMock);
}

function saveButton(view: ReturnType<typeof render>): HTMLButtonElement {
  return view.getByRole("button", { name: "Lưu thay đổi" }) as HTMLButtonElement;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("A15 — an unreadable wallet fails CLOSED", () => {
  it("disables Save and prints the server's « không đọc được số dư » line", async () => {
    // Neither the poll (`balance={null}`) nor the server's own read (the fake answers
    // `balance: null`) has a number → `_capital_preview_verdict` blocks, and so must the drawer.
    const { view, onSave, fetchMock } = renderDrawer({ balance: null, fakeBalance: null });
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });

    await waitFor(() =>
      expect(view.getByText(CAPITAL_BALANCE_UNREADABLE_MESSAGE)).toBeInTheDocument(),
    );
    // The candidate itself WAS scored (150 @ x20 = 210) — only the wallet is unknown.
    expect(view.getByDisplayValue("210.00")).toBeInTheDocument();
    // Dirty + valid + affordable-looking, and Save is STILL down: the wallet is unverified.
    const save = saveButton(view);
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(previewRequests(fetchMock)).toHaveLength(1);
    expect(onSave).not.toHaveBeenCalled();
  });

  it("keeps the same sentence when Save is pressed inside the debounce window", async () => {
    // The user hits Save before the debounced preview fired: `handleSave` asks once itself and
    // must block on the unreadable wallet instead of posting the config (it used to skip the
    // comparison when the wallet was null).
    const { view, onSave } = renderDrawer({ balance: null, fakeBalance: null });
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });
    fireEvent.click(saveButton(view));

    await waitFor(() =>
      expect(view.getByText(CAPITAL_BALANCE_UNREADABLE_MESSAGE)).toBeInTheDocument(),
    );
    expect(onSave).not.toHaveBeenCalled();
  });
});

describe("A16 — the field paints the CANDIDATE's answer only", () => {
  it("shows « đang tính… » then the candidate's 700, never the stored config's 140", async () => {
    // A slow endpoint: the mount preview has not answered yet when the user types 500.
    const { view } = renderDrawer({
      balance: 1000,
      latencyMs: 800,
      agentOverride: { capital: storedCapital },
    });
    // `agent.capital` (the STORED 100 @ x20 → 140) is another candidate's answer: no paint.
    expect(view.queryByDisplayValue("140.00")).toBeNull();
    expect(view.getByDisplayValue("—")).toBeInTheDocument();

    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "500" },
    });

    // Pending: an EXPLICIT state, and still no stored 140 passing for the candidate.
    expect(view.getByText(CAPITAL_PREVIEW_PENDING_TEXT)).toBeInTheDocument();
    expect(view.queryByDisplayValue("140.00")).toBeNull();

    await waitFor(() => expect(view.getByDisplayValue("700.00")).toBeInTheDocument(), {
      timeout: 6000,
    });
    expect(view.queryByText(CAPITAL_PREVIEW_PENDING_TEXT)).toBeNull();
    // 500 @ x20 = 500 × max(1, 20 × 7 %) = 700 — the CANDIDATE's number.
    expect(view.queryByDisplayValue("140.00")).toBeNull();
  });

  it("never reuses a previous verdict's balance for the candidate on screen", async () => {
    // The first answer (100 @ x20) is scored against the server's wallet read of 145; the poll
    // then hands over NO balance and the endpoint's own read fails for the next candidate. The
    // stale 145 of candidate #1 must not be compared with candidate #2's need.
    const options: { balance: number | null } = { balance: 145 };
    const fetchMock = stubCapitalFetch(options);
    const props = {
      agent: { ...agent, capital: storedCapital },
      market: "futures" as const,
      balance: null as number | null,
      onOpenChange: vi.fn(),
      onSave: vi.fn(),
    };
    const view = render(<ConfigDrawer {...props} />);
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "100" },
    });
    await waitFor(() => expect(view.getByDisplayValue("140.00")).toBeInTheDocument());
    expect(document.body.textContent).not.toContain("ví hiện tại không đủ");
    const answered = previewRequests(fetchMock).length;

    // The endpoint's wallet read now fails (A13 → the answer carries `balance: null`).
    options.balance = null;
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "50" },
    });

    await waitFor(() => expect(previewRequests(fetchMock).length).toBeGreaterThan(answered), {
      timeout: 4000,
    });
    await waitFor(() =>
      expect(view.getByText(CAPITAL_BALANCE_UNREADABLE_MESSAGE)).toBeInTheDocument(),
    );
    // 50 @ x20 = 70 would have "fit" the stale 145 — the drawer must not say so.
    expect(view.getByDisplayValue("70.00")).toBeInTheDocument();
    expect(saveButton(view)).toBeDisabled();
  });
});

describe("A17 — one request per settled candidate", () => {
  it("coalesces two keystrokes inside a second into ONE request", async () => {
    const { view, fetchMock } = renderDrawer({ balance: 1000 });
    const volume = view.getByLabelText("Khối lượng mỗi lệnh");

    fireEvent.change(volume, { target: { value: "50" } });
    // A second keystroke 200 ms later — well inside the one-second window a human types in.
    await new Promise((resolve) => setTimeout(resolve, CAPITAL_PREVIEW_DEBOUNCE_MS - 100));
    fireEvent.change(volume, { target: { value: "500" } });

    await waitFor(() => expect(previewRequests(fetchMock)).toHaveLength(1), {
      timeout: 4000,
    });
    expect(previewRequests(fetchMock)[0]!.qty).toBe(500);
    // …and nothing else is fired during the following second.
    await new Promise((resolve) => setTimeout(resolve, 1000));
    expect(previewRequests(fetchMock)).toHaveLength(1);
    expect(view.getByDisplayValue("700.00")).toBeInTheDocument();
  });

  it("does not re-fire when the wallet drifts by 0.005", async () => {
    const { view, fetchMock, props } = renderDrawer({ balance: 500 });
    fireEvent.change(view.getByLabelText("Khối lượng mỗi lệnh"), {
      target: { value: "150" },
    });
    await waitFor(() => expect(view.getByDisplayValue("210.00")).toBeInTheDocument());
    const settled = previewRequests(fetchMock).length;

    // The 3 s poll re-hands a wallet that moved by half a cent: the verdict cannot differ.
    view.rerender(<ConfigDrawer {...props} balance={500.005} />);
    await new Promise((resolve) => setTimeout(resolve, CAPITAL_PREVIEW_DEBOUNCE_MS + 400));
    expect(previewRequests(fetchMock)).toHaveLength(settled);

    // A REAL move (two cents) does re-fire, with the same candidate.
    view.rerender(<ConfigDrawer {...props} balance={499.98} />);
    await waitFor(() => expect(previewRequests(fetchMock).length).toBe(settled + 1), {
      timeout: 4000,
    });
    expect(previewRequests(fetchMock).at(-1)!.qty).toBe(150);
  });
});
