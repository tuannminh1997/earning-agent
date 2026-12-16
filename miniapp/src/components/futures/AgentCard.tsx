import { Clock, Moon, Power, Radar, Settings2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { AgentStateBadge } from "./AgentStateBadge";
import { cn } from "@/lib/utils";
import {
  LEG_STATUS_LABEL,
  SPOT_MODE_LABEL,
  agentStatusMessage,
  agentVisualState,
  calcPnl,
  formatPrice,
  formatUsdt,
  getSide,
  legStatus,
  normalizeSpotMode,
  type Agent,
  type LegStatus,
} from "@/lib/futures";

interface Props {
  agent: Agent;
  /** Tab this card lives in: «Chế độ» is Spot-only, so Futures never shows it. */
  market: "futures" | "spot";
  /** False when the admin activation limit has locked this agent (i.e. NOT activated). */
  editable?: boolean;
  onEdit: () => void;
}

export function AgentCard({ agent, market, editable = true, onEdit }: Props) {
  const { position } = agent;
  // The plan exits 100% at ONE level (`muc_tieu_chot` → tpRatio 100 = TP1, 0 = TP2): the card
  // shows a single TP cell for the level the position actually exits at.
  const tpLeg: "tp1" | "tp2" =
    agent.tpRatio === 0 && Number.isFinite(position?.tp2 ?? NaN) ? "tp2" : "tp1";
  // The three-way design, derived from the SAME helper the sheet and the slider use:
  // `locked` (admin never activated it) is the only state that gets dimmed — an agent
  // the owner merely switched off keeps full contrast and carries the "Đang tắt" badge.
  const visual = agentVisualState(agent, editable);
  const locked = visual === "locked";
  // Spot rows are stored unleveraged (leverage 0) — no Perp/x-ladder there.
  const unleveraged = agent.leverage === 0;
  // Spot-only «Chế độ» (short = scans every 15 min, long = hourly). A row without a
  // mode is today's behaviour, so missing / undefined reads as "long" → «Dài hạn»
  // instead of leaving the cell blank.
  const isSpot = market === "spot";
  const spotMode = normalizeSpotMode(agent.mode);
  // The «Cấu hình Agent» cells, in reading order. Order and styling match the old
  // hard-coded row; Spot only ever ADDS «Chế độ» (Futures keeps its 4 fields).
  const configCells: ConfigCellProps[] = [
    { label: "Coin", value: agent.coin },
    { label: "Khối lượng", value: `${agent.volume}`, unit: "USDT" },
    ...(unleveraged ? [] : [{ label: "Đòn bẩy", value: `x${agent.leverage}` }]),
    ...(isSpot ? [{ label: "Chế độ", value: SPOT_MODE_LABEL[spotMode], numeric: false }] : []),
  ];

  return (
    <article
      data-state={visual}
      className={cn(
        "flex h-full flex-col overflow-hidden rounded-2xl border bg-card bg-gradient-card shadow-card transition-colors",
        // Locked is the quietest frame; an activated agent — on OR off — keeps the
        // stronger border so a "turned off by you" card never reads as "not activated".
        locked ? "border-border" : "border-border-strong",
      )}
    >
      {/* Header */}
      <header className="flex items-center gap-3 px-4 pb-3 pt-4">
        <div className="relative shrink-0">
          <img
            src={agent.avatar}
            alt={agent.name}
            width={52}
            height={52}
            loading="eager" decoding="sync"
            className={cn(
              "block size-13 rounded-full object-cover ring-2 ring-offset-2 ring-offset-card",
              // A: live accent · B: full contrast, muted ring (the sheet's "off" switch) ·
              // C: the dimmed/grayscale locked look.
              visual === "on"
                ? "ring-primary/70"
                : locked
                  ? "opacity-50 ring-border-strong grayscale"
                  : "ring-border-strong",
            )}
          />
          {/* The card's Power glyph, at the avatar's BOTTOM-RIGHT corner: a DIRECT child
              of this `relative shrink-0` box, pinned with `-bottom-1 -right-1` (4px past
              the avatar's edge). No `absolute inset-*` positioning wrapper and no
              `bottom-1.5 right-1.5` inner offsets — those variants are gone for good.

              The disc is painted with the card's OWN surface (`bg-card`) so the solid
              fill separates it from the avatar; there is no ring/border any more.
              ONLY the glyph colour follows the state (green for «on», muted for «off»
              AND «locked»; locked is told apart by the grayscale avatar +
              «Chưa kích hoạt», not by an icon colour). */}
          <AgentStateBadge state={visual} surface="card" size="lg" />
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <h3
              className={cn(
                "text-lg font-extrabold leading-tight tracking-tight",
                // Only the admin-locked card greys its title out.
                locked && "text-muted-foreground",
              )}
            >
              {agent.name}
            </h3>
            {visual === "off" && (
              <span
                title="Đang tắt"
                className="inline-flex shrink-0 items-center gap-1 rounded-md bg-muted px-1.5 py-0.5 text-[10px] font-semibold leading-none text-muted-foreground"
              >
                <Power className="size-2.5" strokeWidth={3} aria-hidden />
                Đang tắt
              </span>
            )}
          </div>
          <p className="mt-1 flex items-center gap-1 text-[10px] text-subtle-foreground min-[380px]:text-[11px]">
            <Clock className="size-3 shrink-0" />
            <span className="shrink-0">Quét gần nhất</span>
            <span className="num whitespace-nowrap text-muted-foreground">{agent.lastScan}</span>
          </p>
        </div>
      </header>

      {/* Order: separated by space and rules, not another nested panel. */}
      <section className="flex flex-1 flex-col px-4 pb-4 pt-1">
        {position ? (
          <>
            <div className="mb-4 flex items-center gap-2">
              <SideBadge side={getSide(position)} />
              <span className="num text-sm font-semibold">{agent.coin}USDT</span>
              <span className="text-[11px] text-subtle-foreground">
                {unleveraged ? "Spot" : `Perp · x${agent.leverage}`}
              </span>
            </div>

            {/* 2 columns × 3 rows. After TP2 left, PNL moves into its slot:
                Entry | SL / TP | PNL / Giá hiện tại | — */}
            <dl className="grid grid-cols-2 gap-x-4 gap-y-4">
              <LegCell
                label="Entry"
                value={position.entry}
                status={legStatus(position, "entry", agent.tpRatio)}
              />
              <LegCell
                label="SL"
                value={position.sl}
                status={legStatus(position, "sl", agent.tpRatio)}
              />
              <LegCell
                label="TP"
                value={tpLeg === "tp2" ? position.tp2 : position.tp1}
                status={legStatus(position, tpLeg, agent.tpRatio)}
              />
              <LiveRow agent={agent} />
            </dl>
          </>
        ) : (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 py-8 text-center">
            {agent.state === "Nghỉ ngơi" ? (
              <Moon className="size-7 text-subtle-foreground" />
            ) : (
              <Radar className="size-7 text-subtle-foreground" />
            )}
            <p className="text-[15px] font-semibold leading-snug text-foreground/85">
              {agentStatusMessage(agent.state)}
            </p>
          </div>
        )}
      </section>

      {/* Agent config shares the same surface as the rest of the card. */}
      <section className="border-t border-border px-4 py-3.5">
        <div className="mb-3 flex items-center justify-between gap-2">
          <p className="eyebrow">Cấu hình Agent</p>
          <Button
            variant="surface"
            size="sm"
            className="h-8 rounded-lg px-3 shadow-none"
            disabled={!editable}
            aria-disabled={!editable}
            title={editable ? undefined : "Agent chưa được kích hoạt"}
            onClick={onEdit}
          >
            <Settings2 className="size-3.5 text-primary-ink" />
            Thay đổi
          </Button>
        </div>
        {/* Spot swaps «Đòn bẩy» for «Chế độ», so both tabs still hold 4 cells; the
            column count comes from the cells themselves so a 3-cell card never
            leaves a hole. */}
        <dl
          className={cn("grid gap-x-4", configCells.length === 3 ? "grid-cols-3" : "grid-cols-4")}
        >
          {configCells.map((cell) => (
            <ConfigCell key={cell.label} {...cell} />
          ))}
        </dl>
      </section>
    </article>
  );
}

function SideBadge({ side }: { side: "long" | "short" }) {
  return (
    <span
      className={cn(
        "rounded-md px-2 py-0.5 text-[10px] font-bold tracking-wider",
        side === "short" ? "bg-short/10 text-short" : "bg-long/10 text-long",
      )}
    >
      {side === "short" ? "SHORT" : "LONG"}
    </span>
  );
}

const STATUS_STYLE: Record<LegStatus, string> = {
  filled: "bg-long/10 text-long",
  pending: "bg-pending/12 text-pending",
  na: "bg-surface-2/60 text-subtle-foreground",
  canceled: "bg-surface-2/60 text-subtle-foreground",
};

function StatusChip({ status }: { status: LegStatus }) {
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center whitespace-nowrap rounded-md px-1.5 py-0.5 text-[9.5px] font-semibold",
        STATUS_STYLE[status],
      )}
    >
      {LEG_STATUS_LABEL[status]}
    </span>
  );
}

function LegCell({ label, value, status }: { label: string; value: number; status: LegStatus }) {
  // Backend sends "-" for a leg that has no price yet — never render "NaN".
  const text = Number.isFinite(value) ? formatPrice(value) : "—";
  return (
    <div className="min-w-0">
      <dt className="text-[11px] font-medium text-subtle-foreground">{label}</dt>
      <dd className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-1">
        <span className="num text-[15px] font-semibold text-foreground">{text}</span>
        <StatusChip status={status} />
      </dd>
    </div>
  );
}

function LiveRow({ agent }: { agent: Agent }) {
  const p = agent.position!;
  // Prefer the realised PNL the bot reports; fall back to the local estimate.
  // Spot has no leverage: its PNL is unleveraged, so fall back to x1.
  const computed = calcPnl(p, agent.volume, agent.leverage || 1);
  const display = agent.pnlText
    ? agent.pnlText.replace(/\s*USDT\s*$/i, "").trim() || "—"
    : computed === null
      ? "—"
      : `${computed > 0 ? "+" : ""}${formatUsdt(computed)}`;
  const numeric = agent.pnlText
    ? Number(agent.pnlText.replace(/[^\d.-]/g, ""))
    : computed;
  const pnlTone =
    numeric === null || !Number.isFinite(numeric)
      ? "text-subtle-foreground"
      : numeric > 0
        ? "text-long"
        : numeric < 0
          ? "text-short"
          : "";
  const showPrice = Number.isFinite(p.markPrice) && p.markPrice > 0;
  // R/R from the order itself: reward to the chosen TP vs risk to SL. Neutral (not money).
  const tpLeg: "tp1" | "tp2" = agent.tpRatio === 0 && Number.isFinite(p.tp2) ? "tp2" : "tp1";
  const tpPrice = tpLeg === "tp2" ? p.tp2 : p.tp1;
  const risk = Math.abs(p.entry - p.sl);
  const reward = Number.isFinite(tpPrice) ? Math.abs(tpPrice - p.entry) : NaN;
  const rrText = risk > 0 && Number.isFinite(reward) ? `1:${(reward / risk).toFixed(2)}` : "—";

  return (
    <>
      {/* Order: Entry | SL / TP | R/R / Giá hiện tại | PNL */}
      <div className="min-w-0">
        <dt className="text-[11px] font-medium text-subtle-foreground">R/R</dt>
        <dd className="num mt-0.5 text-[15px] font-semibold">{rrText}</dd>
      </div>
      <div className="min-w-0">
        <dt className="text-[11px] font-medium text-subtle-foreground">Giá hiện tại</dt>
        <dd className="num mt-0.5 text-[15px] font-semibold">
          {showPrice ? formatPrice(p.markPrice) : "—"}
        </dd>
      </div>
      <div className="min-w-0">
        <dt className="text-[11px] font-medium text-subtle-foreground">PNL</dt>
        <dd className={cn("mt-0.5 flex items-baseline gap-1", pnlTone)}>
          <span className="num text-[15px] font-semibold">{display}</span>
          {display !== "—" && <span className="text-[10px] text-muted-foreground">USDT</span>}
        </dd>
      </div>
    </>
  );
}

interface ConfigCellProps {
  label: string;
  value: string;
  unit?: string;
  /** Numbers use the mono/tabular `.num` face; text values ("Dài hạn") do not. */
  numeric?: boolean;
}

function ConfigCell({ label, value, unit, numeric = true }: ConfigCellProps) {
  return (
    <div className="min-w-0 text-center">
      <dt className="whitespace-nowrap text-[10px] font-medium text-subtle-foreground">{label}</dt>
      <dd
        className={cn(
          "mt-0.5 flex items-baseline justify-center whitespace-nowrap text-[13px] font-semibold",
          numeric && "num",
        )}
      >
        <span>{value}</span>
        {unit && <span className="ml-0.5 text-[9px] text-muted-foreground">{unit}</span>}
      </dd>
    </div>
  );
}
