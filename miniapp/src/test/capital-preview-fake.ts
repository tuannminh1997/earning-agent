import { vi } from "vitest";

/**
 * Test double for `GET /api/capital-preview`.
 *
 * The Config Drawer holds NO capital arithmetic: it prints the `required` / `need` /
 * `message` that `core.analyze.capital_save_plan` returns — the very function the save gate
 * (`POST /api/agent-settings`) runs. A component test therefore needs a stand-in for that
 * endpoint; this fake answers the server's documented contract
 * (`specifications/UD/capital_needs.md`):
 *
 *   required(sym) = qty × max(1, leverage × 7 %)   (Spot is scored at x1 → plain qty)
 *   reserved(sym) = what the exchange ALREADY holds — `equity` (isolatedWallet + uPnL) of a
 *                   funded position, `entry_margin` of a pending Futures order, the RESTING
 *                   quote of a partially filled Spot order (`_spot_open_order_locked`)
 *   need          = Σ max(0, required − reserved)  over the candidate coin + the tab's coins
 *
 * NOT modelled on purpose: the R3 taker-fee buffer (`executor.required_with_fee`, +0.1 % and
 * rounded up to the 0.01 USDT quantum). The fixtures below are whole USDT so the assertions
 * stay readable; the fee itself is pinned server-side by
 * `tests/test_capital_reserved.py::_demand` and the preview-vs-save route test.
 *
 * Everything that is not the preview endpoint keeps answering the generic `{ok: true}` the
 * other Config Drawer tests already relied on (no `/api/symbols` list → no coin error).
 */
export interface FakeCapitalOptions {
  /**
   * What the SERVER's wallet read answers (USDT, `null` = unreadable). The drawer prefers
   * the live `balance` prop and only falls back to this while the poll has no number.
   */
  balance?: number | null;
  /** USDT the exchange already holds per coin (`reserved`), e.g. `{ BTCUSDT: 100 }`. */
  holds?: Record<string, number>;
  /** Other enabled agents in the tab: exchange symbol → its stored requirement. */
  tab?: Record<string, number>;
  /** Serve this payload for every non-preview URL (default `{ok: true}`). */
  reply?: () => unknown;
  /** Make the preview endpoint fail (503) instead of answering. */
  failPreview?: boolean;
  /**
   * Milliseconds the preview endpoint takes to answer (default 0 = immediately). A pending
   * answer rejects with an `AbortError` when the caller's `AbortSignal` fires, exactly like
   * `fetch`, so a test can prove that a superseded request really was cancelled.
   */
  latencyMs?: number;
}

/** The query the drawer sent, parsed — handy to prove preview and save use one candidate. */
export interface PreviewCall {
  market: string;
  agent: string;
  symbol: string;
  qty: number;
  leverage: number;
  mode: string | null;
  need: number;
  required: number;
  reserved: number;
  balance: number | null;
  message: string;
}

function jsonResponse(payload: unknown, ok = true) {
  return {
    ok,
    status: ok ? 200 : 503,
    headers: { get: () => "application/json" },
    json: async () => payload,
  };
}

/** `executor._ceil_to_quantum` / `round(x, 2)` — two decimals, no float noise. */
function round2(value: number): number {
  return Math.round(value * 100) / 100;
}

function previewFor(rawUrl: string, options: FakeCapitalOptions) {
  const query = new URLSearchParams(rawUrl.slice(rawUrl.indexOf("?") + 1));
  const market = query.get("market") === "spot" ? "spot" : "futures";
  const agent = query.get("agent") ?? "";
  const rawSymbol = (query.get("symbol") ?? "").toUpperCase();
  const symbol = rawSymbol.endsWith("USDT") ? rawSymbol : `${rawSymbol}USDT`;
  const qty = Number(query.get("qty") ?? 0);
  // `executor.required_balance_usdt`: Spot ignores the leverage entirely (`_capital_leverage`).
  const leverage = market === "spot" ? 1 : Number(query.get("leverage") ?? 0);
  const required = qty * Math.max(1, leverage * 0.07);
  const holds = options.holds ?? {};
  const reserve = (sym: string, requirement: number) =>
    Math.min(requirement, Math.max(0, holds[sym] ?? 0));

  const rows = [{ symbol, required, reserved: reserve(symbol, required) }];
  for (const [sym, requirement] of Object.entries(options.tab ?? {})) {
    if (sym === symbol) continue;
    rows.push({ symbol: sym, required: requirement, reserved: reserve(sym, requirement) });
  }

  const parts = rows.map((row) => {
    const need = Math.max(0, row.required - row.reserved);
    return {
      symbol: row.symbol,
      required: round2(row.required),
      reserved: round2(row.reserved),
      need: round2(need),
      // `_capital_part_text`: a coin the exchange already holds needs no new money.
      text: need <= 0 ? `${row.symbol}=đã có lệnh` : `${row.symbol}=${Math.round(need)}`,
    };
  });
  const texts = parts.map((part) => part.text);
  const need = round2(parts.reduce((sum, part) => sum + part.need, 0));
  const mode = query.get("mode");

  return {
    ok: true,
    market,
    agent,
    symbol,
    ...(mode ? { mode } : {}),
    // This agent's own requirement / hold (the "Tổng vốn yêu cầu" field).
    required: parts[0]!.required,
    reserved: parts[0]!.reserved,
    need,
    parts,
    texts,
    // `capital_short_message`: the exact sentence the save gate would reject with.
    message: `Tổng vốn cần ${need.toFixed(2)} USDT (${texts.join(", ")}) — ví hiện tại không đủ.`,
    // The server's own wallet read. Default: a wallet the fixtures never exhaust, so a
    // drawer rendered with `balance={null}` (the poll has no number yet) can still save.
    balance: options.balance === undefined ? 100000 : options.balance,
  };
}

/** Install the fake and return the `fetch` mock (calls still inspectable). */
export function stubCapitalFetch(options: FakeCapitalOptions = {}) {
  const answered: PreviewCall[] = [];
  const fetchMock = vi.fn((input: string | URL | Request, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/api/capital-preview")) {
      if (options.failPreview) {
        return Promise.resolve(
          jsonResponse({ error: "Không tính được vốn lúc này, thử lại sau." }, false),
        );
      }
      const answer = previewFor(url, options);
      const query = new URLSearchParams(url.slice(url.indexOf("?") + 1));
      answered.push({
        market: answer.market,
        agent: answer.agent,
        symbol: answer.symbol,
        qty: Number(query.get("qty") ?? 0),
        leverage: Number(query.get("leverage") ?? 0),
        mode: query.get("mode"),
        need: answer.need,
        required: answer.required,
        reserved: answer.reserved,
        balance: answer.balance,
        message: answer.message,
      });
      // A slow answer still honours the caller's AbortSignal, like a real `fetch`.
      const latency = options.latencyMs ?? 0;
      if (!latency) return Promise.resolve(jsonResponse(answer));
      return new Promise((resolve, reject) => {
        const signal = (init as RequestInit | undefined)?.signal;
        const timer = setTimeout(() => resolve(jsonResponse(answer)), latency);
        signal?.addEventListener(
          "abort",
          () => {
            clearTimeout(timer);
            const error = new Error("The operation was aborted.");
            error.name = "AbortError";
            reject(error);
          },
          { once: true },
        );
      });
    }
    return Promise.resolve(jsonResponse(options.reply ? options.reply() : { ok: true }));
  });
  vi.stubGlobal("fetch", fetchMock);
  const withLog = fetchMock as typeof fetchMock & { previewAnswers: PreviewCall[] };
  withLog.previewAnswers = answered;
  return withLog;
}

/** Every `/api/capital-preview` answer the fake produced, in call order. */
export function previewCalls(fetchMock: ReturnType<typeof stubCapitalFetch>): PreviewCall[] {
  return fetchMock.previewAnswers;
}

/** The bodies the drawer POSTed to `/api/agent-settings`. */
export function savedBodies(fetchMock: ReturnType<typeof stubCapitalFetch>) {
  return fetchMock.mock.calls
    .filter((call) => String(call[0]).includes("/api/agent-settings"))
    .map(
      (call) =>
        JSON.parse(String((call[1] as { body?: unknown } | undefined)?.body ?? "{}")) as Record<
          string,
          unknown
        >,
    );
}
