import { useEffect, useMemo, useRef, useState, type ComponentType, type ReactNode } from "react";
import {
  ChevronLeft,
  Coins,
  Eye,
  EyeOff,
  Gauge,
  Percent,
  Scale,
  Target,
  Activity,
  TrendingUp,
  TrendingDown,
  Trophy,
} from "lucide-react";
import { Area, AreaChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Link } from "@tanstack/react-router";
import { AppShell } from "@/components/futures/AppShell";
import { MaxLossIcon } from "@/components/futures/MaxLossIcon";
import { Mask } from "@/components/futures/Mask";
import { cn } from "@/lib/utils";
import {
  initDataHeader,
  isJsonResponse,
  mapPnlDetail,
  recallMarketPayload,
  type PnlDetail,
  type PnlPeriod,
} from "@/lib/api";
import { formatUsdt } from "@/lib/futures";

type Period = PnlPeriod;
type Market = "futures" | "spot";
const PERIODS: { id: Period; label: string }[] = [
  { id: "today", label: "Hôm nay" },
  { id: "7d", label: "7 ngày" },
  { id: "30d", label: "30 ngày" },
  { id: "all", label: "Trọn đời" },
];

export function PerformancePage({ market = "futures" }: { market?: Market }) {
  const label = market === "spot" ? "Spot" : "Futures";
  const [period, setPeriod] = useState<Period>("today");
  const [hidden, setHidden] = useState(true);
  const [detail, setDetail] = useState<PnlDetail | null>(null);

  useEffect(() => {
    // Paint from the payload the dashboard already fetched — the chart shows
    // immediately instead of waiting ~1s for a second heavy /api/market call.
    const cached = mapPnlDetail(recallMarketPayload(market)?.["pnl_detail"]);
    if (cached) setDetail(cached);
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`/api/market?market=${market}`, { headers: initDataHeader() });
        if (cancelled || !res.ok || !isJsonResponse(res)) return;
        const json = (await res.json()) as { pnl_detail?: unknown };
        const next = mapPnlDetail(json.pnl_detail);
        if (!cancelled && next) setDetail(next);
      } catch {
        /* keeps the empty state */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [market]);

  const stats = detail?.[period] ?? null;
  const points = stats?.points ?? [];
  const events = useMemo(
    () => points.flatMap((point) => point.trades ?? []),
    [points],
  );
  // No orders in the period → say so instead of drawing a flat line of zeros.
  const noData = !stats || stats.trades === 0 || points.length === 0;

  const total = stats?.pnl ?? 0;
  const tone = hidden
    ? "text-foreground"
    : total > 0
      ? "text-long"
      : total < 0
        ? "text-short"
        : "text-foreground";
  const periodLabel = PERIODS.find((p) => p.id === period)!.label;
  const orders = stats?.trades ?? 0;
  const winRate = stats?.win_rate ?? 0;
  const wins = Math.round((orders * winRate) / 100);
  const best = events.reduce((max, event) => Math.max(max, event.pnl), 0);
  const worst = events.reduce((min, event) => Math.min(min, event.pnl), 0);
  const mask = (value: string): ReactNode => (hidden ? <Mask /> : value);
  // Same path as every other stat, except that the empty state "-" carries no
  // number at all, so it stays readable while the eye is closed.
  const maskStat = (value: string): ReactNode => (value === "-" ? value : mask(value));
  const valueTone = (v: number) =>
    hidden ? "text-foreground" : v > 0 ? "text-long" : v < 0 ? "text-short" : "text-foreground";
  const signed = (v: number) =>
    hidden ? "*****" : v > 0 ? `+${formatUsdt(v)}` : formatUsdt(v);

  // Period metrics computed by the backend for the selected window (`today` / `7d` / `30d` / `all`).
  // Privacy-masked by the page's single eye toggle; "-" is the empty state (no trade / unknown /
  // Spot-only N/A) and is never masked.
  const leverageText = formatLeverage(orders ? stats?.avg_leverage ?? null : null, market);
  const longShortText = formatLongShort(
    orders ? stats?.long_pct ?? null : null,
    orders ? stats?.short_pct ?? null : null,
    market,
  );
  const avgRrText = formatAvgRr(orders ? stats?.avg_rr ?? null : null);
  const avgVolumeText = formatAvgVolume(orders ? stats?.avg_volume ?? null : null);

  // Per-coin totals for the selected period: ONLY coins that actually have trade data in this
  // period are shown; coins without data are omitted.
  const coinRows = useMemo(() => {
    const totals = new Map<string, number>();
    for (const event of events) {
      const coin = String(event.symbol || "").replace(/USDT$/, "").toUpperCase();
      if (!coin) continue;
      totals.set(coin, (totals.get(coin) ?? 0) + event.pnl);
    }
    return [...totals.entries()].map(([name, pnl]) => ({ name, pnl }));
  }, [events]);

  return (
    <AppShell
      header={
        <div className="flex items-center gap-2">
          <Link
            to={market === "spot" ? "/spot" : "/"}
            aria-label="Quay lại"
            className="grid size-9 place-items-center rounded-lg bg-surface-2 text-primary-ink"
          >
            <ChevronLeft className="size-5" />
          </Link>
          <div>
            <p className="eyebrow text-primary-ink">Hiệu suất giao dịch</p>
            <h1 className="text-2xl font-extrabold tracking-tight">
              <span className="text-gradient-brand">{label}</span> Agent
            </h1>
          </div>
        </div>
      }
    >
          {/* PNL summary */}
          <section className="rounded-2xl border border-border bg-card bg-gradient-card p-4 shadow-card">
            <div className="flex items-center gap-1.5 text-sm font-semibold text-muted-foreground">
              PNL {periodLabel.toLowerCase()}
              <button
                type="button"
                aria-label={hidden ? "Hiện số" : "Ẩn số"}
                onClick={() => setHidden((h) => !h)}
                className="text-subtle-foreground hover:text-primary-ink"
              >
                {hidden ? <EyeOff className="size-3.5" /> : <Eye className="size-3.5" />}
              </button>
            </div>
            <p className={cn("num mt-1 text-4xl font-bold tracking-tight", tone)}>
              {mask(`${total > 0 ? "+" : ""}${formatUsdt(total)}`)}
              {!hidden && (
                <span className="ml-1.5 text-sm font-semibold text-muted-foreground">USDT</span>
              )}
            </p>

            {/* Period tabs */}
            <div role="tablist" className="mt-4 grid grid-cols-4 gap-1 rounded-xl bg-surface p-1">
              {PERIODS.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  role="tab"
                  aria-selected={period === p.id}
                  onClick={() => setPeriod(p.id)}
                  className={cn(
                    "h-9 rounded-lg text-[13px] font-semibold transition-colors",
                    period === p.id
                      ? "bg-primary/12 text-primary-ink"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {p.label}
                </button>
              ))}
            </div>

            {/* Chart: max 7 points per page, swipe for older pages */}
            {noData ? (
              <div className="mt-4 flex h-56 items-center justify-center rounded-xl border border-dashed border-border text-sm text-muted-foreground">
                Không có dữ liệu
              </div>
            ) : (
              <PnlChart
                key={period}
                series={points.map((point) => ({
                  label: point.label,
                  pnl: point.value,
                  day: point.pnl,
                  planId: point.trades?.[0]?.plan_id,
                }))}
                period={period}
                hidden={hidden}
              />
            )}
          </section>

          {/* Stats */}
          {/* Counts and rates are NOT money: they stay neutral. Only PNL amounts are coloured. */}
          <section className="mt-3 grid grid-cols-2 gap-3">
            <Stat icon={Activity} label="Số lệnh" value={mask(`${orders}`)} />
            <Stat icon={Target} label="Tỷ lệ thắng" value={mask(`${winRate}%`)} />
          </section>

          <section className="mt-3 grid grid-cols-2 gap-3">
            <Stat icon={TrendingUp} label="Lệnh thắng" value={mask(`${wins}`)} />
            <Stat icon={TrendingDown} label="Lệnh thua" value={mask(`${orders - wins}`)} />
            <Stat
              icon={Trophy}
              label="Lãi lớn nhất"
              value={mask(orders ? `+${formatUsdt(best)}` : "0.00")}
              tone={hidden ? "text-foreground" : best > 0 ? "text-long" : undefined}
            />
            <Stat
              icon={MaxLossIcon}
              label="Lỗ lớn nhất"
              value={mask(orders ? formatUsdt(worst) : "0.00")}
              tone={hidden ? "text-foreground" : worst < 0 ? "text-short" : undefined}
            />
            {/* Same grid, same card tokens, same eye toggle as the two boxes above. */}
            <Stat
              icon={Gauge}
              label="Đòn bẩy trung bình"
              value={maskStat(leverageText)}
              tone={
                hidden
                  ? "text-foreground"
                  : leverageText === "-"
                    ? "text-muted-foreground"
                    : undefined
              }
            />
            <Stat
              icon={Percent}
              label="Tỷ lệ Long/Short"
              value={maskStat(longShortText)}
              tone={
                hidden
                  ? "text-foreground"
                  : longShortText === "-"
                    ? "text-muted-foreground"
                    : undefined
              }
            />
            <Stat
              icon={Scale}
              label="R/R trung bình"
              value={maskStat(avgRrText)}
              tone={
                hidden
                  ? "text-foreground"
                  : avgRrText === "-"
                    ? "text-muted-foreground"
                    : undefined
              }
            />
            <Stat
              icon={Coins}
              label="Khối lượng trung bình"
              value={maskStat(avgVolumeText)}
              tone={
                hidden
                  ? "text-foreground"
                  : avgVolumeText === "-"
                    ? "text-muted-foreground"
                    : undefined
              }
            />
          </section>

          {coinRows.length > 0 && (
            <>
              <h2 className="mb-2.5 mt-6 text-base font-bold">Hiệu suất từng mã</h2>
              <section className="divide-y divide-border rounded-2xl border border-border bg-card bg-gradient-card shadow-card">
                {coinRows.map((row) => (
                  <div key={row.name} className="flex items-center justify-between px-4 py-3.5">
                    <p className="text-[15px] font-bold">{row.name}</p>
                    <p className={cn("num text-[15px] font-bold", valueTone(row.pnl))}>
                      {mask(signed(row.pnl))}
                    </p>
                  </div>
                ))}
              </section>
            </>
          )}

    </AppShell>
  );
}

/**
 * "Đòn bẩy trung bình": the period's average leverage as `x30` / `x20.3` (at most ONE decimal,
 * trailing `.0` dropped). `-` when unknown / empty, and ALWAYS `-` on Spot.
 */
function formatLeverage(value: number | null, market: Market): string {
  if (market === "spot" || value === null || !Number.isFinite(value)) return "-";
  return `x${Math.round(value * 10) / 10}`;
}

/**
 * "Tỷ lệ Long/Short": percentage split of LONG vs SHORT orders in the period (`66.7% / 33.3%`,
 * `75% / 25%`). `-` on Spot or when the period has no directional trades.
 */
function formatLongShort(
  longPct: number | null,
  shortPct: number | null,
  market: Market,
): string {
  if (market === "spot" || longPct === null || !Number.isFinite(longPct)) return "-";
  const l = Math.round(longPct * 10) / 10;
  const s =
    shortPct !== null && Number.isFinite(shortPct)
      ? Math.round(shortPct * 10) / 10
      : Math.round((100 - l) * 10) / 10;
  return `${l}% / ${s}%`;
}

/**
 * "R/R trung bình": mean planned reward-to-risk formatted as `1:2.50` (matching `AgentCard`),
 * or `-` when unknown / no trade.
 */
function formatAvgRr(value: number | null): string {
  if (value === null || !Number.isFinite(value) || value <= 0) return "-";
  return `1:${value.toFixed(2)}`;
}

/**
 * "Khối lượng trung bình": mean per-order capital in USDT (`100.00 USDT`), or `-` when unknown.
 */
function formatAvgVolume(value: number | null): string {
  if (value === null || !Number.isFinite(value) || value <= 0) return "-";
  return `${formatUsdt(value)} USDT`;
}

function Stat({
  icon: Icon,
  label,
  value,
  tone,
}: {
  icon: ComponentType<{ className?: string }>;
  label: string;
  value: ReactNode;
  tone?: string | undefined;
}) {
  return (
    <div className="rounded-2xl border border-border bg-card bg-gradient-card p-4 shadow-card">
      <p className="flex items-center gap-1.5 text-[13px] font-semibold text-muted-foreground">
        <Icon className="size-3.5 text-primary-ink" />
        {label}
      </p>
      <p className={cn("num mt-1.5 text-[22px] font-bold", tone ?? "text-foreground")}>{value}</p>
    </div>
  );
}

type Point = { label: string; pnl: number; day: number; planId?: string | undefined };

/**
 * Dot message: date + a period-specific line + the running total.
 *   Today      → "Order PNL <plan id>"
 *   7/30 days  → "PNL for the day"
 *   Lifetime   → "PNL for the year"
 * Only the amount is coloured (green/red); the label stays neutral.
 */
function PnlTooltip({
  active,
  payload,
  period,
  hidden,
}: {
  active?: boolean;
  payload?: Array<{ payload?: Point }>;
  period: Period;
  hidden: boolean;
}) {
  const point = payload?.[0]?.payload;
  if (!active || !point || point.pnl === undefined) return null;

  const headline =
    period === "today"
      ? `PNL lệnh ${point.planId ?? "—"}`
      : period === "all"
        ? "PNL trong năm"
        : "PNL trong ngày";
  const fmt = (v: number) =>
    hidden ? "*****" : v > 0 ? `+${formatUsdt(v)}` : formatUsdt(v);
  const tone = (v: number) =>
    hidden
      ? "var(--muted-foreground)"
      : v > 0
        ? "var(--long)"
        : v < 0
          ? "var(--short)"
          : "var(--foreground)";

  return (
    <div
      style={{
        background: "var(--popover)",
        border: "1px solid var(--border-strong)",
        borderRadius: 10,
        fontSize: 13,
        padding: "8px 10px",
      }}
    >
      <p style={{ color: "var(--muted-foreground)" }}>{point.label}</p>
      <p style={{ color: "var(--muted-foreground)" }}>
        {headline}:{" "}
        <span style={{ color: tone(point.day), fontWeight: 600 }}>{fmt(point.day)}</span>
      </p>
      <p style={{ color: "var(--muted-foreground)" }}>
        PNL lũy kế:{" "}
        <span style={{ color: tone(point.pnl), fontWeight: 600 }}>{fmt(point.pnl)}</span>
      </p>
    </div>
  );
}

function PnlChart({
  series,
  period,
  hidden,
}: {
  series: Point[];
  period: Period;
  hidden: boolean;
}) {
  const pages = useMemo(() => chunk(series), [series]);
  const ref = useRef<HTMLDivElement>(null);
  const [page, setPage] = useState(pages.length - 1);
  // Focus a dot: first tap shows cursor line + big dot + tooltip; tapping the
  // SAME dot again dismisses all three; another dot moves the focus (mouse + touch).
  const [focused, setFocused] = useState<number | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const touchedAt = useRef(0);
  const justTouched = () => Date.now() - touchedAt.current < 800;
  const handleChartClick = (state: { activeTooltipIndex?: number }) => {
    const index = state.activeTooltipIndex ?? -1;
    if (index < 0) return;
    if (index === focused) setDismissed((d) => !d);
    else {
      setFocused(index);
      setDismissed(false);
    }
  };
  const handleChartMove = (state: { activeTooltipIndex?: number }) => {
    if (justTouched()) return;
    const index = state.activeTooltipIndex ?? -1;
    if (index >= 0 && index !== focused) {
      setFocused(index);
      setDismissed(false);
    }
  };
  const handleChartLeave = () => {
    if (justTouched()) return;
    setFocused(null);
  };
  const values = series.map((p) => p.pnl);
  const min = Math.min(...values, 0);
  const max = Math.max(...values, 0);
  const pad = Math.max((max - min) * 0.15, 5);
  // One flat value (Lifetime has a single year, Today a single order) would
  // otherwise hug the top edge — give it a symmetric domain so it sits centred.
  const low = values.length ? Math.min(...values) : 0;
  const high = values.length ? Math.max(...values) : 0;
  const flat = values.length > 0 && low === high;
  const half = Math.max(Math.abs(low) * 0.25, 10);
  const domain: [number, number] = flat
    ? [low - half, high + half]
    : [min - pad, max + pad];

  useEffect(() => {
    const el = ref.current;
    if (el) el.scrollLeft = el.scrollWidth;
  }, []);

  return (
    <div className="mt-4">
      <div
        ref={ref}
        onTouchStart={() => {
          // Mobile fires an emulated mousemove right after a tap; stamp the
          // touch so handleChartMove ignores it and tap 1 only focuses.
          touchedAt.current = Date.now();
        }}
        onScroll={(e) => {
          const el = e.currentTarget;
          setPage(Math.round(el.scrollLeft / el.clientWidth));
        }}
        className="-mx-1 flex snap-x snap-mandatory overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      >
        {pages.map((data, pi) => (
          // Real points only: they spread across the full width, a lone dot
          // lands in the middle, and the line always reaches both edges.
          <div key={pi} className="h-56 w-full shrink-0 snap-center">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart
                onClick={handleChartClick}
                onMouseMove={handleChartMove}
                onMouseLeave={handleChartLeave} data={data} margin={{ top: 12, right: 4, left: 4, bottom: 0 }}>
                <defs>
                  <linearGradient id={`pnlFill${pi}`} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="var(--primary)" stopOpacity={0.14} />
                    <stop offset="100%" stopColor="var(--primary)" stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid stroke="var(--border)" strokeDasharray="3 4" vertical={false} />
                <XAxis
                  dataKey="label"
                  interval={0}
                  tickLine={false}
                  axisLine={false}
                  padding={{ left: 18, right: 18 }}
                  tick={{ fill: "var(--muted-foreground)", fontSize: 12 }}
                />
                <YAxis hide domain={domain} />
                <Tooltip
                  active={dismissed ? false : undefined}
                  cursor={{ stroke: "var(--border-strong)" }}
                  content={<PnlTooltip period={period} hidden={hidden} />}
                />
                <Area
                  type="monotone"
                  dataKey="pnl"
                  connectNulls={false}
                  isAnimationActive={false}
                  stroke="color-mix(in oklab, var(--primary) 25%, transparent)"
                  strokeWidth={1.5}
                  fill={`url(#pnlFill${pi})`}
                  dot={(props: { cx?: number; cy?: number; payload?: { day?: number; pnl?: number }; index?: number }) => {
                    if (props.payload?.pnl === undefined || props.cx == null) return <g key={props.index} />;
                    const d = props.payload.day ?? 0;
                    // Neutral dots sit on the dimmer token so they never
                    // outshine the coloured (green/red) ones.
                    const fill = d > 0 ? "var(--long)" : d < 0 ? "var(--short)" : "var(--subtle-foreground)";
                    return (
                      <circle
                        key={props.index}
                        cx={props.cx}
                        cy={props.cy}
                        r={7.5}
                        fill={fill}
                        stroke="var(--card)"
                        strokeWidth={3}
                      />
                    );
                  }}
                  activeDot={
                    dismissed
                      ? false
                      : { r: 9, fill: "var(--primary)", stroke: "var(--card)", strokeWidth: 2.5 }
                  }
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        ))}
      </div>
      {pages.length > 1 && (
        <div className="mt-2 flex items-center justify-center gap-1.5">
          {pages.map((_, i) => (
            <span key={i} className={cn("h-1.5 rounded-full transition-all", i === page ? "w-5 bg-primary" : "w-1.5 bg-muted")} />
          ))}
        </div>
      )}
    </div>
  );
}

const PAGE = 7;

function chunk<T>(arr: T[]): T[][] {
  // Pages of 7, newest page last and full; oldest page may be short.
  const out: T[][] = [];
  for (let end = arr.length; end > 0; end -= PAGE) out.unshift(arr.slice(Math.max(0, end - PAGE), end));
  return out;
}
