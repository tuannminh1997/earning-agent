import type { Agent } from "@/lib/futures";

export type Tone = "off" | "scan" | "pending" | "long" | "short" | "locked";

/**
 * One colour per agent state. `text` is the label shown on the card — the
 * backend `state` key stays as-is for logic, only the wording differs here.
 */
export function agentTone(a: Agent): { tone: Tone; text: string } {
  const state = a.state || "Nghỉ ngơi";
  if (state === "Đang quét") return { tone: "scan", text: "Tìm kiếm" };
  if (state === "Lệnh chờ") return { tone: "pending", text: "Chờ đợi" };
  if (state === "Tạm khóa") return { tone: "locked", text: state };
  if (state === "Short") return { tone: "short", text: state };
  if (state === "Long") return { tone: "long", text: state };
  // Resting and any unknown state read as idle.
  return { tone: "off", text: state };
}

/**
 * Tone → colours for the state WORD (the chip under the slider's icon) and for the
 * progress bar. There is deliberately no `dot` entry any more: the round status dot
 * was replaced by `<AgentStateBadge>`, which owns the three agent-state colours
 * (state → icon text colour only) so the slider, the card and the sheet cannot drift.
 */
export const TONE_CLASS: Record<Tone, { chip: string; tone: string; bar: string }> = {
  off: {
    chip: "bg-muted text-muted-foreground",
    tone: "text-muted-foreground",
    bar: "bg-subtle-foreground/40",
  },
  scan: { chip: "bg-scan/12 text-scan", tone: "text-scan", bar: "bg-scan" },
  pending: { chip: "bg-pending/12 text-pending", tone: "text-pending", bar: "bg-pending" },
  locked: { chip: "bg-locked/12 text-locked", tone: "text-locked", bar: "bg-locked" },
  long: { chip: "bg-long/12 text-long", tone: "text-long", bar: "bg-long" },
  short: { chip: "bg-short/12 text-short", tone: "text-short", bar: "bg-short" },
};
