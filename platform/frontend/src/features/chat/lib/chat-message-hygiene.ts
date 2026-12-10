import type { ChatMessage } from "../types.ts";

/**
 * Identifies redundant earlier assistant messages that share the exact same
 * non-empty `offerId` with a later assistant message in the same conversation
 * (e.g., when a legacy backend persisted a second offer row on `run.rejoined`).
 *
 * Only the text body of earlier duplicates is suppressed — their run-segment
 * accessories remain mounted so no execution activity is ever dropped.
 */
export function redundantOfferBodyIds(
  messages: readonly Pick<ChatMessage, "id" | "role" | "offerId" | "text">[],
): Set<string> {
  const latestByOffer = new Map<string, string>();
  for (const message of messages) {
    if (message.role !== "assistant") continue;
    const offerId = message.offerId?.trim();
    if (!offerId) continue;
    latestByOffer.set(offerId, message.id);
  }
  const redundant = new Set<string>();
  for (const message of messages) {
    if (message.role !== "assistant") continue;
    const offerId = message.offerId?.trim();
    if (!offerId) continue;
    if (latestByOffer.get(offerId) !== message.id) {
      redundant.add(message.id);
    }
  }
  return redundant;
}

/**
 * Legacy choice-only HITL answers persisted `role="user", content=""`.
 * Suppress rendering an empty user pill bubble while preserving its accessory slot.
 */
export function isBlankUserMessage(
  message: Pick<ChatMessage, "role" | "text">,
): boolean {
  return message.role === "user" && message.text.trim().length === 0;
}

/**
 * Strips standalone internal harness protocol markers and cleans raw microsecond
 * UTC timestamps inside platform boilerplate before displaying assistant prose,
 * without touching substantive scientific content.
 */
export function cleanAssistantDisplayText(text: string): string {
  if (!text) return text;
  // 1. Remove standalone harness protocol control lines like `CONTINUOUS_STATUS: complete`.
  const cleanedLines = text
    .split(/\r?\n/)
    .filter((line) => !/^\s*CONTINUOUS_STATUS:\s*[a-zA-Z0-9_-]+\s*$/.test(line));
  let out = cleanedLines.join("\n");
  // 2. Replace verbose microsecond ISO timestamps (e.g. `2026-12-09T03:05:12.950101+00:00`)
  //    with a compact readable timestamp (`2026-12-09 03:05 UTC`).
  out = out.replace(
    /\b(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}):\d{2}\.\d+(?:Z|\+00:00)\b/g,
    "$1 $2 UTC",
  );
  // Collapse triple+ blank lines left behind by removed control lines.
  return out.replace(/\n{3,}/g, "\n\n").trim();
}
