export type LegStatus = "filled" | "pending" | "na" | "canceled";
export type Leg = "entry" | "sl" | "tp1" | "tp2";

export const LEG_STATUS_LABEL: Record<LegStatus, string> = {
  filled: "Đã khớp",
  pending: "Chưa khớp",
  na: "Không áp dụng",
  canceled: "Đã hủy",
};

export interface Position {
  entry: number;
  sl: number;
  tp1: number;
  tp2: number;
  /** Live last price of the coin; NaN when the payload has none (see calcPnl). */
  markPrice: number;
  status: Record<Leg, LegStatus>;
}

/**
 * "Chế độ" for Spot agents (the Spot tab only — Futures has no mode):
 * `short` scans every 15 minutes on the Futures frame set, `long` keeps the
 * hourly Spot scan. Mirrors the backend `mode` field (default `long`).
 */
export type SpotMode = "short" | "long";

export const SPOT_MODE_LABEL: Record<SpotMode, string> = {
  short: "Ngắn hạn",
  long: "Dài hạn",
};

/** Today's behaviour is the long-term mode, so a missing value reads as `long`. */
export function normalizeSpotMode(value: unknown): SpotMode {
  return String(value ?? "").trim().toLowerCase() === "short" ? "short" : "long";
}

/**
 * Horizon of a Predictions ("Dự đoán") analysis. The bot backend picks the FRAME SET from this
 * value, and it is the very same choice the Spot "Chế độ" selector makes:
 * `short` = "Ngắn hạn" (the Futures frame set, 4H/1H/15m), `long` = "Dài hạn" (1D/1W/1M).
 */
export type PredictHorizon = SpotMode;

export const PREDICT_HORIZON_LABEL: Record<PredictHorizon, string> = SPOT_MODE_LABEL;

/**
 * Read the horizon a user typed in the Predictions chat ("ngắn", "Ngắn hạn", "dai", "long"…) and
 * return the canonical value `/api/predict/start` expects — or `null` when the text is not a
 * horizon. Mirrors the backend `parse_predict_horizon` (accent/case/space insensitive), so the
 * label the user sees and the value sent stay in sync.
 */
export function predictHorizonFromText(text: unknown): PredictHorizon | null {
  const folded = String(text ?? "")
    .toLowerCase()
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/[\s_-]+/g, "")
    .replace(/[?.,!…]+$/, "");
  if (folded === "short" || folded === "ngan" || folded === "nganhan") return "short";
  if (folded === "long" || folded === "dai" || folded === "daihan") return "long";
  return null;
}

export interface AgentConfig {
  coin: string;
  leverage: number;
  /** USDT margin per order */
  volume: number;
  /** % of the position closed at TP1; the rest closes at TP2 */
  tpRatio: number;
  /** Spot only: short-term vs long-term scanning mode. Absent on Futures. */
  mode?: SpotMode;
}

export type AgentConfigErrors = Partial<Record<keyof AgentConfig, string>>;

/** Validate the editable agent configuration; volume intentionally has no upper limit. */
export function validateAgentConfig(
  config: AgentConfig,
  market: "futures" | "spot" = "futures",
): AgentConfigErrors {
  const errors: AgentConfigErrors = {};

  if (!config.coin?.trim()) errors.coin = "Vui lòng nhập coin.";
  // Spot is unleveraged — there is no leverage range to validate there.
  if (
    market === "futures" &&
    (!Number.isInteger(config.leverage) || config.leverage < 1 || config.leverage > 50)
  ) {
    errors.leverage = "Đòn bẩy phải từ 1 đến 50.";
  }
  if (!Number.isFinite(config.volume) || config.volume <= 0) {
    errors.volume = "Khối lượng phải lớn hơn 0 USDT.";
  }
  if (!Number.isFinite(config.tpRatio) || config.tpRatio < 0 || config.tpRatio > 100) {
    errors.tpRatio = "Tỷ trọng TP1 phải từ 0 đến 100%.";
  }

  return errors;
}

export interface Agent extends AgentConfig {
  id: string;
  name: string;
  avatar: string;
  enabled: boolean;
  lastScan: string;
  /**
   * Uppercase state straight from the backend — the single source of truth:
   * Scanning / Pending order / SHORT / LONG / Resting.
   */
  state: string;
  /** Realised PNL text from the backend, e.g. "+20.00 USDT"; absent when unknown. */
  pnlText?: string | undefined;
  position: Position | null;
  progress?: number;
  /** Backend flag: the card has symbol + qty + tp1 (+ leverage on Futures). */
  configured?: boolean;
  /**
   * The SERVER's capital numbers for the stored config (`/api/market` rows:
   * `required` / `reserved` / `need` / `capital_parts`). Absent when the row could
   * not be scored — the UI never fills the gap with its own arithmetic.
   */
  capital?: AgentCapital;
}

/**
 * How an agent must be PAINTED. Exactly three states, and each one is visible on
 * screen at a glance:
 *
 *  - `on`     — admin-activated AND switched on by the owner → full contrast + live accent.
 *  - `off`    — admin-activated but the OWNER turned it off → full contrast (like `on`)
 *               with the muted "off" affordance (muted accent / "Đang tắt" badge).
 *  - `locked` — the admin never activated it → dimmed / grayscale, the "not activated"
 *               treatment (switch unusable, "Chưa kích hoạt").
 *
 * `off` and `locked` used to share one dimmed look, so an agent the owner had
 * merely switched off read as one the admin had never activated. The sheet, the
 * slider strip and the card all derive the state from `agentVisualState` below,
 * which is why they cannot drift apart again.
 */
export type AgentVisualState = "on" | "off" | "locked";

/**
 * Admin activation is POSITIONAL: the admin's `agent_count` covers the FIRST N
 * agents of the market payload, so an agent is activated when the limit does not
 * apply (`undefined` = unknown limit, nothing locked) or when its index is inside it.
 */
export function agentActivated(index: number, maxAgents?: number): boolean {
  return typeof maxAgents !== "number" || index < maxAgents;
}

/**
 * How many agents the ADMIN activated — the DENOMINATOR of every "x/y" counter
 * ("Chọn nhân viên" header chip and the sheet's «Đang chọn x/y nhân viên»).
 * `agentActivated()` is positional, so the activated slice is the first
 * `maxAgents` rows: `min(roster.length, maxAgents)`. An unknown limit means
 * nothing is locked, so the whole roster counts.
 *
 * The roster length is the full payload (5 rows) while the admin's `agent_count`
 * is the activation ceiling (2) — the ceiling is the denominator, never the
 * roster, otherwise the UI reads "1/5" for an admin who activated only 2.
 */
export function activatedAgentCount(rosterLength: number, maxAgents?: number): number {
  const roster = Number.isFinite(rosterLength) ? Math.max(0, Math.trunc(rosterLength)) : 0;
  if (typeof maxAgents !== "number" || !Number.isFinite(maxAgents)) return roster;
  return Math.max(0, Math.min(roster, Math.trunc(maxAgents)));
}

/**
 * The ONE quota pair both counters render, so the header chip and the sheet can
 * never disagree: the numerator is clamped to the activated denominator (a stale
 * payload that still marks 5 rows enabled can never paint "5/2", let alone "6/5").
 *
 * @param selected  Agents currently ON (the header's `enabled` count, or the
 *                  sheet's DRAFT count — same denominator either way).
 * @param rosterLength  Rows in the payload.
 * @param maxAgents     The admin's `agent_count` activation ceiling.
 */
export function agentQuota(
  selected: number,
  rosterLength: number,
  maxAgents?: number,
): { active: number; total: number } {
  const total = activatedAgentCount(rosterLength, maxAgents);
  const on = Number.isFinite(selected) ? Math.trunc(selected) : 0;
  return { active: Math.max(0, Math.min(on, total)), total };
}

/**
 * The single derivation of the three agent states — the ONLY place the
 * `enabled` flag and the admin activation limit are combined:
 * not activated → `locked` (wins over `enabled`, an admin can never leave a
 * locked agent looking alive), otherwise `enabled ? "on" : "off"`.
 *
 * @param agent      The agent row (`enabled` is the owner's on/off switch).
 * @param activated  Whether the admin activated this agent — pass
 *                   `agentActivated(index, maxAgents)` (or the card's `editable`).
 */
export function agentVisualState(
  agent: Pick<Agent, "enabled">,
  activated = true,
): AgentVisualState {
  if (!activated) return "locked";
  return agent.enabled ? "on" : "off";
}

export type Side = "long" | "short";

/** Stop-loss above entry means the agent is short. */
export function getSide(p: Position): Side {
  return p.sl > p.entry ? "short" : "long";
}

/**
 * Status of one leg. A take-profit that receives 0% of the position
 * (TP1 at ratio 0, TP2 at ratio 100) is "Not applicable".
 */
export function legStatus(p: Position, leg: Leg, tpRatio: number): LegStatus {
  // TP2 gets no allocation when everything closes at TP1.
  if (leg === "tp2" && tpRatio === 100) return "na";
  // 0% sends everything to TP2 — but only when a TP2 exists to receive it.
  // Without one the TP1 leg is the real exit and keeps its own status.
  if (leg === "tp1" && tpRatio === 0 && p.status.tp2 !== "na") return "na";
  return p.status[leg];
}

/**
 * Unrealised PNL in USDT; null while the entry order is still waiting.
 *
 * An UNREADABLE mark price (null in the payload → NaN here) must NOT be treated
 * as 0: `(0 − entry)` is a fake −100% loss, so a card without a live price would
 * show "−100.00 USDT" for a perfectly healthy position. Unknown price → null and
 * the card falls back to "—".
 */
export function calcPnl(p: Position, volume: number, leverage: number): number | null {
  if (p.status.entry !== "filled" || !p.entry) return null;
  if (!Number.isFinite(p.markPrice) || p.markPrice <= 0) return null;
  const dir = getSide(p) === "short" ? -1 : 1;
  return (dir * volume * leverage * (p.markPrice - p.entry)) / p.entry;
}

export function formatPrice(n: number): string {
  const abs = Math.abs(n);
  const maxDecimals = abs > 0 && abs < 1 ? 8 : 4;
  return n.toLocaleString("en-US", { maximumFractionDigits: maxDecimals });
}

export function formatUsdt(n: number): string {
  return n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/**
 * One coin of the server's capital computation (`GET /api/capital-preview`,
 * `/api/market` agent rows). Every number is produced by the backend
 * (`core.analyze.capital_needs`) — the client NEVER re-derives it: the drawer used to
 * subtract its own `agent.volume` / `locked / 2` estimate and under-stated the money a
 * position at a LOSS still needs (the exchange holds `equity = isolatedWallet + uPnL`).
 */
export interface CapitalPart {
  /** Exchange symbol, e.g. "BTCUSDT". */
  symbol: string;
  /** `qty × max(1, leverage × 7 %)` (Spot: plain qty). */
  required: number;
  /** What the exchange ALREADY holds for this coin (equity for a funded position). */
  reserved: number;
  /** `max(0, required − reserved)` + the taker fee, rounded up to the quote step. */
  need: number;
  /** Ready-to-render fragment from the server: "BTCUSDT=220". */
  text: string;
}

/**
 * Body of `GET /api/capital-preview` — the CANDIDATE config scored by the SAME function
 * the save gate runs (`core.analyze.capital_save_plan`), so the drawer's "còn thiếu" text
 * and the save can never disagree.
 */
export interface CapitalPreview {
  market: "futures" | "spot";
  agent: string;
  symbol: string;
  /** Spot only: the "Chế độ" the candidate was scored with (echoed by the server). */
  mode?: SpotMode | null;
  /** This agent's own requirement under the candidate config (the "Tổng vốn yêu cầu" field). */
  required: number;
  /** What the exchange holds for this agent's coin right now (equity at a loss). */
  reserved: number;
  /** Amount the wallet must STILL hold for everything the save gate checks. */
  need: number;
  /** Per-coin rows, in the server's order. */
  parts: CapitalPart[];
  /** `parts` fragments ("BTCUSDT=220", "ETHUSDT=140"). */
  texts: string[];
  /** The exact sentence the save would reject with (empty when nothing is missing). */
  message: string;
  /**
   * The wallet balance the SERVER reads for this market (USDT), or `null` when the
   * exchange could not be read. Only used when the drawer has no live balance yet —
   * the comparison itself stays `need > balance`, never a client-side estimate.
   */
  balance: number | null;
}

/**
 * The CURRENT stored config's numbers, as emitted on every `/api/market` agent row.
 * `undefined`/`null` = the server could not score the coin — never re-derived locally.
 */
export interface AgentCapital {
  required: number | null;
  reserved: number | null;
  need: number | null;
  parts: CapitalPart[];
}

/**
 * One sentence per agent state, shown in the card body so a card always says
 * what its agent is doing — never a generic "no orders" line.
 */
export function agentStatusMessage(state: string): string {
  switch (state) {
    case "Đang quét":
      return "Nhân viên đang phân tích thị trường.";
    case "Lệnh chờ":
      return "Nhân viên đã có kế hoạch, chỉ chờ gió đông.";
    case "Short":
      return "Đang giữ lệnh Short, chờ chốt theo kế hoạch.";
    case "Long":
      return "Đang giữ lệnh Long, chờ chốt theo kế hoạch.";
    case "Nghỉ ngơi":
      return "Nhân viên đang nghỉ ngơi, vui lòng đừng làm phiền.";
    case "Tạm khóa":
      return "Nhân viên đang đình công do thiếu ngân sách.";
    default:
      return "Chưa có lệnh nào đang mở.";
  }
}

export function normalizeCoin(input: string): string {
  const cleaned = input.normalize("NFC")
    .toUpperCase()
    .replace(/[^\p{L}\p{N}]/gu, "");
  // The UI appends the pair itself ("{coin}USDT") — drop a typed suffix so
  // "btcusdt" becomes "BTC" instead of rendering "BTCUSDTUSDT".
  const base = cleaned.endsWith("USDT") ? cleaned.slice(0, -4) : cleaned;
  return base.slice(0, 10);
}
