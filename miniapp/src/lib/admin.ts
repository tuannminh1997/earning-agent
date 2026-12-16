import { serverErrorMessage } from "@/lib/serverMessage";

export const MIN_AGENT_COUNT = 1;
export const MAX_AGENT_COUNT = 5;

export function clampAgentCount(value: number): number {
  if (!Number.isFinite(value)) return MIN_AGENT_COUNT;
  return Math.min(MAX_AGENT_COUNT, Math.max(MIN_AGENT_COUNT, Math.round(value)));
}

/**
 * Admin sheet errors: the backend's message when it is a user-facing sentence,
 * a curated fallback when it is an internal/unknown failure. "not found" means
 * the Telegram id does not exist, whatever wording the API used.
 */
export function adminUserError(payload: unknown, status: number): string {
  const body = typeof payload === "object" && payload !== null ? payload as Record<string, unknown> : {};
  const raw = String(body["error"] ?? body["message"] ?? "");
  if (status === 404 || /not[ _-]?found|not[ _-]?exist|không tồn tại|khong ton tai/i.test(raw)) {
    return "User không tồn tại.";
  }
  return serverErrorMessage(payload, "Không thêm được user. Vui lòng thử lại.");
}
