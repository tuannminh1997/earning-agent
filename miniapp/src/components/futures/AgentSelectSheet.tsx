import { Check } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { TelegramSheet } from "@/components/futures/TelegramSheet";
import { AgentStateBadge } from "@/components/futures/AgentStateBadge";
import { cn } from "@/lib/utils";
import { agentActivated, agentQuota, agentVisualState, type Agent } from "@/lib/futures";

interface Props {
  agents: Agent[];
  /** Local edit; the parent persists it when the user presses Save. */
  draft: Record<string, boolean>;
  open: boolean;
  /**
   * Draft DIFFERS from the saved state — the Save button only lights up on a real change
   * (no enable/disable flicker while validating).
   */
  dirty: boolean;
  /** Admin activation limit: agents past it cannot be switched on. */
  maxAgents?: number;
  saving?: boolean;
  onOpenChange: (open: boolean) => void;
  onToggle: (id: string, enabled: boolean) => void;
  onSave: () => void;
}

/**
 * "Select employees" — the same sheet design as Agent settings: one row per
 * agent with a switch, and Cancel / Save changes in the footer. Nothing is
 * persisted until Save is pressed.
 */
export function AgentSelectSheet({
  agents,
  draft,
  open,
  dirty,
  maxAgents,
  saving = false,
  onOpenChange,
  onToggle,
  onSave,
}: Props) {
  if (!open) return null;

  // The counter counts against the agents the ADMIN activated (`agent_count`), never
  // the whole roster, and it is the SAME `agentQuota()` pair the header chip renders —
  // so the two can never disagree. Numerator = the draft (what the user is picking),
  // clamped to the activated denominator, so it can never read "6/5".
  const selected = agents.filter((agent) => draft[agent.id] ?? agent.enabled).length;
  const quota = agentQuota(selected, agents.length, maxAgents);

  return (
    <TelegramSheet
      title="Chọn nhân viên"
      description="Gạt để bật hoặc tắt nhân viên, rồi bấm Lưu thay đổi."
      ariaLabel="Chọn nhân viên"
      onClose={() => onOpenChange(false)}
      footer={
        <>
          <Button variant="surface" size="xl" onClick={() => onOpenChange(false)}>
            Huỷ
          </Button>
          <Button
            variant="default"
            className="bg-primary font-bold text-primary-foreground hover:bg-primary/90 disabled:opacity-40"
            size="xl"
            disabled={saving || !dirty}
            onClick={onSave}
          >
            <Check />
            {saving ? "Đang lưu…" : "Lưu thay đổi"}
          </Button>
        </>
      }
    >
      <div className="space-y-2 pt-1">
        <p className="eyebrow">
          Đang chọn <span className="num">{quota.active}</span>/{quota.total} nhân viên
        </p>
        {agents.map((agent, index) => {
          const activated = agentActivated(index, maxAgents);
          const checked = activated ? (draft[agent.id] ?? agent.enabled) : false;
          // Source of the three-way design: derive from `checked` (the live draft state) so
          // confirming "Tắt agent" immediately updates both the switch and the Power badge to "off".
          const state = agentVisualState({ enabled: checked }, activated);
          const locked = state === "locked";
          return (
            <div
              key={agent.id}
              data-state={state}
              className={cn(
                "flex items-center justify-between gap-3 rounded-xl border border-border bg-surface px-3 py-3",
                locked && "opacity-40 grayscale",
              )}
            >
              <div className="flex min-w-0 items-center gap-3">
                <img
                  src={agent.avatar}
                  alt=""
                  width={36}
                  height={36}
                  className="size-9 shrink-0 rounded-full object-cover"
                />
                <div className="min-w-0">
                  {/* Same round Power badge as the slider and the card — this row used
                      to carry no marker at all, so the three surfaces now agree. It is a
                      flex child here (no avatar overlay), so `placement="inline"`; the
                      row is a raised card-like surface, hence `surface="card"`. */}
                  <div className="flex min-w-0 items-center gap-1.5">
                    <p className="truncate text-sm font-semibold">{agent.name}</p>
                    <AgentStateBadge
                      state={state}
                      surface="card"
                      size="sm"
                      placement="inline"
                    />
                  </div>
                  <p className="num truncate text-[11px] text-muted-foreground">
                    {/* Spot is unleveraged (leverage 0) — only Futures shows the ladder. */}
                    {locked
                      ? "Chưa kích hoạt"
                      : agent.leverage === 0
                        ? agent.coin
                        : `${agent.coin} · x${agent.leverage}`}
                  </p>
                </div>
              </div>
              <Switch
                checked={locked ? false : checked}
                disabled={locked}
                aria-label={`Bật/tắt ${agent.name}`}
                onCheckedChange={(value) => {
                  if (!locked) onToggle(agent.id, value);
                }}
              />
            </div>
          );
        })}
      </div>
    </TelegramSheet>
  );
}
