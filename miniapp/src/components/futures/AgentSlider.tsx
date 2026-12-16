import { useEffect, useRef, useState } from "react";
import { Carousel, CarouselContent, CarouselItem, type CarouselApi } from "@/components/ui/carousel";
import { cn } from "@/lib/utils";
import { agentActivated, agentVisualState, type Agent } from "@/lib/futures";
import { TONE_CLASS, agentTone } from "./agentTone";
import { AgentCard } from "./AgentCard";
import { AgentStateBadge } from "./AgentStateBadge";

interface Props {
  agents: Agent[];
  /** Tab this slider belongs to — the card needs it to keep «Chế độ» Spot-only. */
  market: "futures" | "spot";
  onEdit: (id: string) => void;
  /** Only the first N agents may be edited; the rest are admin-locked. */
  maxAgents?: number;
  /** Reports the card currently on screen so only it is polled in realtime. */
  onFocusChange?: (agent: Agent) => void;
}

export function AgentSlider({ agents, market, onEdit, maxAgents, onFocusChange }: Props) {
  const [api, setApi] = useState<CarouselApi>();
  const [current, setCurrent] = useState(0);
  const stripRef = useRef<HTMLDivElement>(null);
  // Kept in a ref so a new inline callback never re-runs the effect below.
  const focusRef = useRef(onFocusChange);
  useEffect(() => {
    focusRef.current = onFocusChange;
  });

  const unlockedAgents = agents.filter((_, i) => agentActivated(i, maxAgents));
  const safeCurrent =
    unlockedAgents.length > 0 ? Math.min(current, unlockedAgents.length - 1) : 0;

  useEffect(() => {
    if (unlockedAgents.length > 0 && current >= unlockedAgents.length) {
      const clamped = unlockedAgents.length - 1;
      setCurrent(clamped);
      api?.scrollTo(clamped);
    }
  }, [api, current, unlockedAgents.length]);

  useEffect(() => {
    const agent = unlockedAgents[safeCurrent];
    if (agent) focusRef.current?.(agent);
  }, [unlockedAgents, safeCurrent]);

  useEffect(() => {
    if (!api) return;
    const onSelect = () => setCurrent(api.selectedScrollSnap());
    onSelect();
    api.on("select", onSelect);
    api.on("reInit", onSelect);
    return () => {
      api.off("select", onSelect);
      api.off("reInit", onSelect);
    };
  }, [api]);

  // Keep the selected avatar visible when there are more agents than fit.
  useEffect(() => {
    const el = stripRef.current?.children[safeCurrent] as HTMLElement | undefined;
    el?.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
  }, [safeCurrent]);

  return (
    <div>
      {/* Agent picker */}
      <div
        ref={stripRef}
        role="tablist"
        className="-mx-3 mb-3 flex gap-1 overflow-x-auto px-3 pb-1 [scrollbar-width:none] min-[380px]:-mx-4 min-[380px]:px-4 [&::-webkit-scrollbar]:hidden"
      >
        {agents.map((a, i) => {
          // Same three-way design as the "Chọn nhân viên" sheet (see agentVisualState):
          // only an agent the ADMIN never activated is dimmed — one the owner merely
          // switched off keeps full contrast and just shows the muted "Đang tắt" badge.
          // Admin-locked agents are disabled here and excluded from the carousel below so
          // only admin-enabled ("on" or "off") agents can be selected or swiped to.
          const state = agentVisualState(a, agentActivated(i, maxAgents));
          const locked = state === "locked";
          const selected = !locked && safeCurrent === i;
          const tag = agentTone(a);
          const tc = TONE_CLASS[tag.tone];
          return (
            <button
              key={a.id}
              type="button"
              role="tab"
              disabled={locked}
              aria-disabled={locked || undefined}
              aria-selected={selected}
              data-state={state}
              onClick={() => {
                if (!locked) api?.scrollTo(i);
              }}
              className={cn(
                "flex min-w-17 flex-1 flex-col items-center gap-1 rounded-xl px-1 py-2 transition-colors",
                // Selected = the `--selected` fill ONLY. No ring: the strip is `overflow-x-auto`,
                // which clips overflow on BOTH axes, so a ring's outer half was cut off at the top
                // of the row. Locked tabs cannot be hovered or selected.
                selected ? "bg-selected" : locked ? "cursor-not-allowed" : "hover:bg-surface",
              )}
            >
              {/*
               * The avatar WRAPPER owns the selected/focus ring: `p-0.5` around the
               * `size-10` avatar paints a 2px accent ring (44px outer disc). No extra
               * `mb-1`: the badge overlays the wrapper's corner, so nothing needs room
               * reserved below it on the name row. `relative shrink-0` is the badge's
               * positioning box.
               */}
              <span
                className={cn(
                  "relative shrink-0 rounded-full p-0.5 transition-all",
                  selected ? "bg-primary" : "bg-border-strong",
                )}
              >
                <img
                  src={a.avatar}
                  alt=""
                  width={40}
                  height={40}
                  className={cn(
                    "block size-10 rounded-full border-2 border-background object-cover",
                    // Locked keeps today's dimmed/grayscale treatment; "off" does not.
                    locked && "opacity-60 grayscale",
                  )}
                />
                {/*
                 * ONE badge for all three states (the owner's ask): green Power when the
                 * agent is running, the muted Power when the owner switched it off, and
                 * the SAME muted Power when the admin never activated it — the locked
                 * agent stays distinguishable by its grayscale avatar and its label.
                 *
                 * SMALL VARIANT (40px avatar): `size-4` disc, `size-2.5` glyph, pinned
                 * with `-bottom-0.5 -right-0.5`. The disc is painted with the PAGE
                 * surface (`bg-background`): the strip sits directly on the page — the
                 * tab itself is transparent (`hover:bg-surface` / selected
                 * `bg-surface-2`), not a card — which is also why this avatar keeps its
                 * `border-background` separator.
                 */}
                <AgentStateBadge state={state} surface="background" size="sm" />
              </span>
              <span
                className={cn(
                  "text-xs font-bold leading-none",
                  selected ? "text-foreground" : "text-muted-foreground",
                )}
              >
                {a.name}
              </span>
              <span className={cn("rounded px-1.5 py-0.5 text-[10px] font-semibold leading-none", tc.chip)}>
                {tag.text}
              </span>
            </button>
          );
        })}
      </div>

      <Carousel setApi={setApi} opts={{ align: "start" }}>
        <CarouselContent className="-ml-3">
          {unlockedAgents.map((a) => (
            <CarouselItem key={a.id} className="pl-3">
              <AgentCard
                agent={a}
                market={market}
                editable
                onEdit={() => onEdit(a.id)}
              />
            </CarouselItem>
          ))}
        </CarouselContent>
      </Carousel>

      {/* Dots — only for admin-activated (on/off) agents */}
      <div className="mt-3 flex items-center justify-center gap-1.5">
        {unlockedAgents.map((a, i) => (
          <button
            key={a.id}
            type="button"
            aria-label={`Xem ${a.name}`}
            onClick={() => api?.scrollTo(i)}
            className={cn(
              "h-1.5 rounded-full transition-all",
              safeCurrent === i ? "w-6 bg-primary" : "w-1.5 bg-border-strong",
            )}
          />
        ))}
      </div>
    </div>
  );
}
