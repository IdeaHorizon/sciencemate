import type { SessionMessage } from "../types";

/** Only admitted turns belong to the transcript. An input keeps its id on promotion. */
export function splitSessionInputs(rows: readonly SessionMessage[]) {
  const transcript: SessionMessage[] = [];
  const queue: SessionMessage[] = [];
  const latest = new Map<string, SessionMessage>();
  // A claim can move an input between pages during a paginated read.
  for (const row of rows) latest.set(row.id, row);
  for (const row of latest.values()) {
    if (row.inputStatus === "queued") queue.push(row);
    else if (row.inputStatus !== "withdrawn") transcript.push(row);
  }
  return { transcript: transcript.sort(bySequence), queue: queue.sort(bySequence) };
}

function bySequence(a: SessionMessage, b: SessionMessage) {
  return a.sequence - b.sequence;
}

/** A delayed POST receipt must never undo a newer GET (started or withdrawn). */
export function recordQueueReceipt(
  rows: SessionMessage[] | undefined,
  receipt: Record<string, unknown>,
  text: string,
  sessionId: string,
  actorUserId: string | null,
) {
  if (!rows || typeof receipt.messageId !== "string" || typeof receipt.commandId !== "string"
      || typeof receipt.messageSequence !== "number" || rows.some(row => row.id === receipt.messageId)) return rows;
  return [...rows, {
    id: receipt.messageId, commandId: receipt.commandId, sequence: receipt.messageSequence,
    sessionId, actorUserId, role: "user", content: text, inputStatus: "queued",
    runId: null, offerId: null, createdAt: new Date().toISOString(),
  } satisfies SessionMessage];
}

export function restoreDraft(current: string, text: string) {
  return current ? current + "\n" + text : text;
}
