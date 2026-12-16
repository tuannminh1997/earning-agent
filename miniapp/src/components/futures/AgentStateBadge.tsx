import { Power } from "lucide-react";
import { cn } from "@/lib/utils";
import type { AgentVisualState } from "@/lib/futures";

/**
 * THE one round status badge every surface paints for an agent's three-way state
 * (see `agentVisualState()` in `@/lib/futures`): one Power glyph for all three
 * states, so there is no second shape to learn.
 *
 * The disc itself stays a plain surface-coloured ring — the owner does NOT want the
 * whole badge tinted ("cái badge status chỉ icon power là làm rõ chứ ... chi"). ONLY
 * the glyph carries the state:
 *  - `on`   → solid GREEN glyph at the heaviest stroke;
 *  - `off`  → MUTED glyph at a lighter stroke;
 *  - `locked`→ FAINT glyph (the faintest), matching its greyed-out avatar.
 *
 * Stroke weight is the second channel, so «on» vs «off» still reads without colour.
 */

export type AgentStateBadgeSurface = "card" | "background";
/** `lg` sits on the card's 52px avatar, `sm` on the slider strip's 40px avatar. */
export type AgentStateBadgeSize = "lg" | "sm";

/** Screen-reader / tooltip wording per state (the badge itself is `aria-hidden`). */
const AGENT_STATE_BADGE_TEXT: Record<AgentVisualState, string> = {
  on: "Đang bật",
  off: "Đang tắt",
  locked: "Chưa kích hoạt",
};

/**
 * State → the GLYPH colour only. The disc keeps the surface colour in every state, exactly
 * as the owner asked. `text-success` is the palette's single green (`--success` = `--long`).
 */
const AGENT_STATE_BADGE_CLASS: Record<AgentVisualState, string> = {
  on: "text-success",
  off: "text-muted-foreground",
  locked: "text-subtle-foreground",
};

/** Stroke weight per state: a running agent's glyph is visibly heavier. */
const AGENT_STATE_BADGE_STROKE: Record<AgentVisualState, number> = {
  on: 3,
  off: 2,
  locked: 2,
};

/** The solid surface the disc sits on — never state-dependent, never tinted by the state. */
const AGENT_STATE_BADGE_SURFACE: Record<AgentStateBadgeSurface, string> = {
  card: "bg-card",
  background: "bg-background",
};

/** `lg` = the card's 52px (`size-13`) avatar · `sm` = the 40px strip avatar. */
const AGENT_STATE_BADGE_SIZE: Record<
  AgentStateBadgeSize,
  { badge: string; offset: string; icon: string }
> = {
  lg: { badge: "size-4.5", offset: "-bottom-1 -right-1", icon: "size-3" },
  sm: { badge: "size-4", offset: "-bottom-0.5 -right-0.5", icon: "size-2.5" },
};

interface Props {
  state: AgentVisualState;
  /** The surface actually behind the avatar: the card, or the page background. */
  surface: AgentStateBadgeSurface;
  size: AgentStateBadgeSize;
  /**
   * `overlay` (default) pins the disc to the avatar's BOTTOM-RIGHT corner with the
   * variant's `-bottom-* -right-*` offsets. `inline` is for the call sites where the
   * badge is a normal flex child (the «Chọn nhân viên» row, the dashboard's status
   * chip) — same disc, same colours, no absolute offsets.
   */
  placement?: "overlay" | "inline";
}

export function AgentStateBadge({ state, surface, size, placement = "overlay" }: Props) {
  const variant = AGENT_STATE_BADGE_SIZE[size];
  return (
    <span
      // Query hook for the tests — `data-state` is NOT reused here because it is
      // already taken by the row/card/tab that owns the state.
      data-agent-state-badge={state}
      title={AGENT_STATE_BADGE_TEXT[state]}
      // Purely decorative: the state is announced by the row/label next to it.
      aria-hidden
      className={cn(
        "grid place-items-center rounded-full",
        variant.badge,
        AGENT_STATE_BADGE_SURFACE[surface],
        placement === "overlay" ? cn("absolute", variant.offset) : "shrink-0",
        AGENT_STATE_BADGE_CLASS[state],
      )}
    >
      <Power className={variant.icon} strokeWidth={AGENT_STATE_BADGE_STROKE[state]} />
    </span>
  );
}
