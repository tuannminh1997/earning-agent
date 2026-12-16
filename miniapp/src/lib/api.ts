import type {
  Agent,
  AgentCapital,
  CapitalPart,
  CapitalPreview,
  LegStatus,
  Position,
  SpotMode,
} from "@/lib/futures";
import { normalizeSpotMode } from "@/lib/futures";

/** Shared Telegram auth header for every Mini App API call. */
export function initDataHeader(): Record<string, string> {
  const tg = (window as any)?.Telegram?.WebApp;
  return { "X-Telegram-Init-Data": tg?.initData || "" };
}

/** True when the response carries JSON (static previews answer with HTML). */
export function isJsonResponse(response: Response): boolean {
  return (response.headers?.get("content-type") ?? "").includes("application/json");
}

export type Market = "futures" | "spot";

/**
 * Last /api/market payload per tab. The dashboard already pays for it
 * (balance, PNL, orders…) every minute; the performance page reads it on
 * mount so its chart paints at once instead of waiting ~1s for a second,
 * much heavier request.
 */
let lastMarket: { market: Market; payload: Record<string, unknown> } | null = null;

export function rememberMarket(market: Market, payload: Record<string, unknown>): void {
  lastMarket = { market, payload };
}

export function recallMarketPayload(market: Market): Record<string, unknown> | undefined {
  return lastMarket?.market === market ? lastMarket.payload : undefined;
}

/* ─────────── Avatar per agent name ─────────── */

const AVATARS: Record<string, string> = {
  toto: "agent-toto.jpg",
  bobo: "agent-bobo.jpg",
  nini: "agent-nini.jpg",
  bebe: "agent-bebe.jpg",
  zozo: "agent-zozo.jpg",
  mimi: "agent-mimi.jpg",
  kiki: "agent-kiki.jpg",
  lulu: "agent-lulu.jpg",
  nana: "agent-nana.jpg",
  coco: "agent-coco.jpg",
};

const avatarModules = import.meta.glob("../assets/*.jpg", {
  eager: true,
  query: "?url",
  import: "default",
}) as Record<string, string>;

export function avatarForAgent(name: string): string {
  const file = AVATARS[name.trim().toLowerCase()];
  if (file) {
    const hit = Object.entries(avatarModules).find(([path]) => path.endsWith(`/${file}`));
    if (hit) return hit[1];
  }
  const fallback = Object.entries(avatarModules).find(([path]) => path.endsWith("/teopard-bot-avatar.jpg"));
  return fallback ? fallback[1] : "";
}

/* ─────────── /api/market → Agent[] ─────────── */

/** Shape of one agent row returned by GET /api/market. */
export interface ApiAgentRow {
  name?: string;
  symbol?: string;
  state?: string;
  has_plan?: boolean;
  entry?: string;
  sl?: string;
  tp1?: string;
  tp2?: string;
  entry_status?: string;
  sl_status?: string;
  tp1_status?: string;
  tp2_status?: string;
  pnl?: string;
  last_scan_at?: string;
  leverage?: number | string;
  qty?: number | string;
  tp1_share?: number | null;
  configured?: boolean;
  /** Spot only: "short" | "long" — the "Chế độ" saved with the card (missing → "long"). */
  mode?: SpotMode | string | null;
  /** Live last price of the traded coin, refreshed by /api/agent-status. */
  mark_price?: number | null;
  /**
   * The SERVER's capital numbers for the stored config (`core.analyze.capital_needs`,
   * the same engine as the save gate): `required`, `reserved` (the exchange's equity),
   * `need` (what the wallet must still hold) and the per-coin `capital_parts`.
   * `null` = the coin could not be scored.
   */
  required?: number | null;
  reserved?: number | null;
  need?: number | null;
  capital_parts?: CapitalPart[] | null;
}

function legStatusOf(text: unknown): LegStatus {
  const value = String(text ?? "");
  if (value === "Đã khớp") return "filled";
  if (value === "Đã hủy") return "canceled";
  if (value === "Chưa khớp") return "pending";
  // "Not applicable", "-" and any empty value mean the leg is unused.
  return "na";
}

/** "64,800" → 64800; "-" / "" → NaN (renders as "-"). */
function toPrice(value: unknown): number {
  if (typeof value === "number") return Number.isFinite(value) ? value : NaN;
  const cleaned = String(value ?? "").replace(/[^\d.-]/g, "");
  const parsed = Number(cleaned);
  return cleaned !== "" && Number.isFinite(parsed) ? parsed : NaN;
}

/**
 * Live mark price of the plan's coin; NaN = UNKNOWN.
 *
 * ``/api/market`` never carries the price and ``/api/agent-status`` only fills it
 * for the focused agent, so `null`/missing is normal. It must stay NaN instead of
 * collapsing to 0 — `calcPnl` would read (0 − entry) as a −100% loss and paint a
 * fabricated PnL on a healthy position.
 */
function toMarkPrice(value: unknown): number {
  if (value === null || value === undefined || value === "") return Number.NaN;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : Number.NaN;
}

function formatLastScan(value: unknown): string {
  if (!value) return "—";
  const date = new Date(String(value));
  if (Number.isNaN(date.getTime())) return "—";
  // Every time in the Mini App is Vietnam time, whatever the device is set to.
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Ho_Chi_Minh",
    hour: "2-digit",
    minute: "2-digit",
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour12: false,
  }).formatToParts(date);
  const get = (type: Intl.DateTimeFormatPartTypes) =>
    parts.find((part) => part.type === type)?.value ?? "";
  return `${get("hour")}:${get("minute")} · ${get("day")}/${get("month")}/${get("year")}`;
}

/**
 * Maps one `/api/market` agent row onto the UI's Agent shape.
 * `selected` holds the tab's active symbols — an agent is enabled when its
 * symbol is in that set.
 */
export function mapApiAgent(
  row: ApiAgentRow,
  market: "futures" | "spot",
  selected: Set<string>,
): Agent {
  const name = String(row.name ?? "");
  const symbol = String(row.symbol ?? "").toUpperCase();
  const hasPlan = Boolean(row.has_plan);
  const position: Position | null = hasPlan
    ? {
        entry: toPrice(row.entry),
        sl: toPrice(row.sl),
        tp1: toPrice(row.tp1),
        tp2: toPrice(row.tp2),
        // Realtime mark price when the 5s status poll supplied one; NaN = unknown.
        markPrice: toMarkPrice(row.mark_price),
        status: {
          entry: legStatusOf(row.entry_status),
          sl: legStatusOf(row.sl_status),
          tp1: legStatusOf(row.tp1_status),
          tp2: legStatusOf(row.tp2_status),
        },
      }
    : null;

  const pnl = String(row.pnl ?? "");
  const state = String(row.state ?? "Nghỉ ngơi");
  const capital = capitalOfRow(row);
  return {
    id: name.toLowerCase() || symbol.toLowerCase(),
    name,
    avatar: avatarForAgent(name),
    enabled: selected.has(symbol),
    // A switched-off agent keeps its config but must not show a stale scan time.
    lastScan: state === "Nghỉ ngơi" ? "—" : formatLastScan(row.last_scan_at),
    state,
    ...(pnl && pnl !== "-" ? { pnlText: pnl } : {}),
    coin: symbol.replace(/USDT$/, ""),
    // Spot has no leverage — the backend saves 0 there, mirror it regardless of the row.
    leverage: market === "spot" ? 0 : Number(row.leverage) || 1,
    volume: Number(row.qty) || 0,
    tpRatio: row.tp1_share == null ? 0 : Math.round(Number(row.tp1_share) * 100),
    // Spot-only "Chế độ": the drawer must reopen on the SAVED mode, so a row without
    // one falls back to "long" (today's behaviour) instead of showing no selection.
    ...(market === "spot" ? { mode: normalizeSpotMode(row.mode) } : {}),
    position,
    configured: Boolean(row.configured),
    ...(capital ? { capital } : {}),
  };
}

/**
 * The row's server-side capital numbers, or `undefined` when the backend could not
 * score the coin (`required`/`need` are `null`). Never derived locally: an educated
 * guess is exactly what under-stated the money needed for a losing position.
 */
function capitalOfRow(row: ApiAgentRow): AgentCapital | undefined {
  const required = row.required;
  const need = row.need;
  if (typeof required !== "number" || typeof need !== "number") return undefined;
  return {
    required,
    reserved: typeof row.reserved === "number" ? row.reserved : 0,
    need,
    parts: Array.isArray(row.capital_parts) ? row.capital_parts : [],
  };
}

/* ─────────── /api/market → pnl_detail (Performance page) ─────────── */

/** One closed trade inside a chart point (`pnl_detail[period].points[].trades[]`). */
export interface ApiPnlTrade {
  day?: string;
  time?: string;
  pnl?: number;
  direction?: string;
  plan_id?: string;
  symbol?: string;
  agent?: string;
  /** Leverage the plan was PLACED with; `null`/missing = unknown (Spot never has one). */
  leverage?: number | null;
  /** TP1 share the plan was PLACED with (fraction 0…1); `null`/missing = unknown. */
  tp1_share?: number | null;
}

export interface ApiPnlPoint {
  kind?: string;
  label?: string;
  value?: number;
  pnl?: number;
  trades?: ApiPnlTrade[];
}

/** One period of `/api/market`'s `pnl_detail` (`api/readers._read_pnl_detail`). */
export interface ApiPnlPeriod {
  pnl?: number;
  trades?: number;
  win_rate?: number | null;
  /** Mean leverage of the period's trades — `null` for Spot / unknown / no trades. */
  avg_leverage?: number | null;
  /** Percentage of LONG vs SHORT trades in the period (Futures only; `null` on Spot / empty). */
  long_pct?: number | null;
  short_pct?: number | null;
  /** Mean planned R/R (`|chosen_tp - entry| / |entry - sl|`) — `null` when unknown / empty. */
  avg_rr?: number | null;
  /** Mean per-order capital in USDT — `null` when unknown / empty. */
  avg_volume?: number | null;
  points?: ApiPnlPoint[];
}

export const PNL_PERIODS = ["today", "7d", "30d", "all"] as const;
export type PnlPeriod = (typeof PNL_PERIODS)[number];

/** Normalized trade the page reads (numbers defaulted, never `undefined`). */
export interface PnlTrade {
  day: string;
  time: string;
  pnl: number;
  direction: string;
  plan_id: string;
  symbol: string;
  agent: string;
  leverage: number | null;
  tp1_share: number | null;
}

export interface PnlPoint {
  kind: string;
  label: string;
  /** Cumulative PNL up to this point — what the line plots. */
  value: number;
  /** PNL of this day/year/order — what the dot and message show. */
  pnl: number;
  trades?: PnlTrade[];
}

export interface PnlPeriodStats {
  pnl: number;
  trades: number;
  win_rate: number | null;
  /** "Đòn bẩy trung bình" box: mean leverage, `null` → the page paints "-". */
  avg_leverage: number | null;
  /** "Tỷ lệ Long/Short" box: LONG/SHORT % split on Futures, `null` → "-". */
  long_pct: number | null;
  short_pct: number | null;
  /** "R/R trung bình" box: mean planned reward/risk, `null` → "-". */
  avg_rr: number | null;
  /** "Khối lượng trung bình" box: mean per-order capital in USDT, `null` → "-". */
  avg_volume: number | null;
  points: PnlPoint[];
}

export type PnlDetail = Record<PnlPeriod, PnlPeriodStats>;

/** `"30"` → 30; `null` / `""` / NaN → `null` (unknown, never a fabricated 0). */
function optionalNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function mapPnlTrade(raw: unknown): PnlTrade {
  const trade = (raw ?? {}) as ApiPnlTrade;
  return {
    day: String(trade.day ?? ""),
    time: String(trade.time ?? ""),
    pnl: optionalNumber(trade.pnl) ?? 0,
    direction: String(trade.direction ?? ""),
    plan_id: String(trade.plan_id ?? ""),
    symbol: String(trade.symbol ?? ""),
    agent: String(trade.agent ?? ""),
    leverage: optionalNumber(trade.leverage),
    tp1_share: optionalNumber(trade.tp1_share),
  };
}

function mapPnlPoint(raw: unknown): PnlPoint {
  const point = (raw ?? {}) as ApiPnlPoint;
  return {
    kind: String(point.kind ?? ""),
    label: String(point.label ?? ""),
    value: optionalNumber(point.value) ?? 0,
    pnl: optionalNumber(point.pnl) ?? 0,
    ...(Array.isArray(point.trades) ? { trades: point.trades.map(mapPnlTrade) } : {}),
  };
}

/**
 * Maps `payload.pnl_detail` onto the page's shape, keeping the period metrics the
 * Performance page adds ("Đòn bẩy trung bình" / "Tỷ lệ Long/Short" / "R/R trung bình"
 * / "Khối lượng trung bình"): absent/NaN fields become `null` so the boxes paint "-"
 * instead of fabricated zeros. `null` = the payload has no usable period at all.
 */
export function mapPnlDetail(raw: unknown): PnlDetail | null {
  if (!raw || typeof raw !== "object") return null;
  const source = raw as Record<string, unknown>;
  const detail: Partial<Record<PnlPeriod, PnlPeriodStats>> = {};
  for (const period of PNL_PERIODS) {
    const entry = source[period];
    if (!entry || typeof entry !== "object") continue;
    const stats = entry as ApiPnlPeriod;
    detail[period] = {
      pnl: optionalNumber(stats.pnl) ?? 0,
      trades: optionalNumber(stats.trades) ?? 0,
      win_rate: optionalNumber(stats.win_rate),
      avg_leverage: optionalNumber(stats.avg_leverage),
      long_pct: optionalNumber(stats.long_pct),
      short_pct: optionalNumber(stats.short_pct),
      avg_rr: optionalNumber(stats.avg_rr),
      avg_volume: optionalNumber(stats.avg_volume),
      points: Array.isArray(stats.points) ? stats.points.map(mapPnlPoint) : [],
    };
  }
  return Object.keys(detail).length > 0 ? (detail as PnlDetail) : null;
}

/* ─────────── GET /api/capital-preview ─────────── */

/**
 * Score a CANDIDATE agent config on the server (`qty` / `leverage`, nothing persisted).
 *
 * The endpoint runs the very same function the save gate runs
 * (`core.analyze.capital_save_plan`), so the "còn thiếu X USDT" text the drawer paints is
 * the authoritative number: a stale local estimate can never make an unaffordable
 * configuration look affordable (`null` = the server could not answer; the drawer then
 * shows no number instead of a guessed one).
 */
export async function fetchCapitalPreview(params: {
  market: Market;
  agent: string;
  symbol: string;
  qty: number;
  leverage: number;
  /** Spot only ("Chế độ"): echoed by the server; it never changes the requirement. */
  mode?: SpotMode | undefined;
  /**
   * Cancels the HTTP request. The drawer aborts the previous candidate as soon as the user
   * types another one, so only the LAST value can answer (an aborted call resolves `null`
   * and the caller knows not to paint it).
   */
  signal?: AbortSignal | undefined;
}): Promise<CapitalPreview | null> {
  const query = new URLSearchParams({
    market: params.market,
    agent: params.agent,
    symbol: params.symbol,
    qty: String(params.qty),
    // Spot is unleveraged: the server forces x1 (`_capital_leverage`).
    leverage: String(params.market === "spot" ? 0 : params.leverage),
  });
  if (params.market === "spot" && params.mode) query.set("mode", params.mode);
  try {
    const res = await fetch(`/api/capital-preview?${query.toString()}`, {
      headers: initDataHeader(),
      ...(params.signal ? { signal: params.signal } : {}),
    });
    if (!res.ok || !isJsonResponse(res)) return null;
    const json = (await res.json()) as Partial<CapitalPreview> | null;
    if (!json || typeof json.required !== "number" || typeof json.need !== "number") {
      return null;
    }
    return {
      market: json.market === "spot" ? "spot" : "futures",
      agent: String(json.agent ?? params.agent),
      symbol: String(json.symbol ?? ""),
      ...(json.mode ? { mode: normalizeSpotMode(json.mode) } : {}),
      required: json.required,
      reserved: typeof json.reserved === "number" ? json.reserved : 0,
      need: json.need,
      parts: Array.isArray(json.parts) ? json.parts : [],
      texts: Array.isArray(json.texts) ? json.texts.map(String) : [],
      message: String(json.message ?? ""),
      // Unreadable wallet → null: the drawer only compares when it has a number.
      balance:
        typeof json.balance === "number" && Number.isFinite(json.balance)
          ? json.balance
          : null,
    };
  } catch {
    return null;
  }
}
