/**
 * Turning a backend error payload into text that is safe to SHOW.
 *
 * The bot's API answers with curated Vietnamese messages ("API key không hợp lệ",
 * "Tổng vốn cần 390 USDT…"), but the same field is also where a future 500 /
 * proxy / framework error would put internals — a stack trace, a DB path, an
 * exception repr, an upstream URL with a token in it. The UI must never paint
 * those, so every displayed message goes through here first.
 */

/** Control characters would break the layout and can hide a second line. */
const CONTROL_CHARS = /[\u0000-\u001f\u007f-\u009f]/g;
const MAX_LENGTH = 200;

/**
 * Signals that the payload is an internal failure rather than a user message.
 * Deliberately narrow: a real message may contain numbers, "USDT", parentheses.
 */
const INTERNAL_MARKERS = [
  /\btraceback\b/i,
  /\bstack trace\b/i,
  /\bat [\w$.<>]+\s*\(/i, // python/js stack frame
  /\.(py|ts|tsx|js|jsx|json|db|sqlite3?)\b/i,
  /\/(home|opt|var|usr|etc|root)\//i,
  /\bsqlite\w*\b/i,
  /\bdatabase is locked\b/i,
  /\b(select|insert|update|delete)\b\s+\w+\s+(from|into|set)\b/i,
  /https?:\/\//i,
  /\bbearer\s/i,
  /\beyJ[\w-]{6,}/i, // base64 JSON (JWT / initData payload)
  /\binternal error\b/i,
  /\[object /i,
];

function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null ? (value as Record<string, unknown>) : {};
}

/** The raw text a payload carries, or "" when there is none. */
export function serverErrorText(payload: unknown): string {
  const body = asRecord(payload);
  const raw = body["error"] ?? body["message"] ?? body["detail"];
  if (typeof raw !== "string") return "";
  return raw.replace(CONTROL_CHARS, " ").replace(/\s+/g, " ").trim();
}

/**
 * A displayable message: the backend's own text when it is a normal sentence,
 * otherwise `fallback`. Never returns an empty string.
 */
export function serverErrorMessage(payload: unknown, fallback: string): string {
  const text = serverErrorText(payload);
  if (!text || text.length > MAX_LENGTH) return fallback;
  if (INTERNAL_MARKERS.some((pattern) => pattern.test(text))) return fallback;
  return text;
}
