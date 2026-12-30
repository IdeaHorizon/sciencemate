import { ContractViolation } from "../../../shared/contract-violation.ts";
import { adaptCanonicalMessages, type CanonicalMessagePayload } from "./session-adapter.ts";
import type { SessionMessage } from "../types";

export interface MessageWindow {
  items: SessionMessage[];
  // Only committed page boundaries are cursors. Neither queued receipts nor
  // promoted inputs can safely advance the append cursor.
  after: number;
  before: number | null;
  legacy?: boolean;
}

type InputUpdate = Pick<SessionMessage, "id" | "sequence" | "runId" | "inputStatus" | "commandId" | "routeRetry">;
type MessagePage = CanonicalMessagePayload[] | {
  items: CanonicalMessagePayload[];
  hasOlder?: boolean;
  pendingItems?: CanonicalMessagePayload[];
  updates?: InputUpdate[];
};

type ReadPage = (params: URLSearchParams, signal: AbortSignal) => Promise<MessagePage>;
export type WindowOptions = {
  signal: AbortSignal;
  before?: number;
  current?: () => MessageWindow | undefined;
};

export function unsettledInput(row: SessionMessage) {
  return ["queued", "recorded", "delivered", "awaiting_read", "processing"].includes(row.inputStatus ?? "");
}

function mergeMessages(first: SessionMessage[], last: SessionMessage[]) {
  const rows = new Map(first.map(row => [row.id, row]));
  for (const row of last) rows.set(row.id, row);
  return [...rows.values()].sort((a, b) => a.sequence - b.sequence);
}

export function prependHistory(current: MessageWindow | undefined, before: number, older: MessageWindow) {
  if (!current || current.before !== before) return current;
  return { ...current, before: older.before, items: mergeMessages(older.items, current.items) };
}

/** Initial tail, explicit older page, or catch-up after a committed cursor. */
export async function readMessageWindow(
  sessionId: string, read: ReadPage, { signal, before, current }: WindowOptions,
): Promise<MessageWindow> {
  const baseline = before ? undefined : current?.();
  const delta = baseline && !baseline.legacy;
  // A late receipt can still confirm a previously unconfirmed delivery.
  // Recheck it on normal refreshes without keeping an idle timer alive.
  const watch = delta ? Array.from(new Set(baseline.items.flatMap(row =>
    row.commandId && (unsettledInput(row) || row.inputStatus === "unconfirmed") ? [row.commandId] : [],
  ))) : [];
  const items: CanonicalMessagePayload[] = [];
  const updates = new Map<string, InputUpdate>();
  let after = delta ? baseline.after : 0;
  let legacy = Boolean(baseline?.legacy);
  let older: number | null = null;
  let more = true;
  do {
    signal.throwIfAborted();
    const tail = !delta && !legacy;
    const limit = tail ? 60 : 500;
    const params = new URLSearchParams({ limit: String(limit), afterSequence: String(after) });
    if (before) params.set("beforeSequence", String(before));
    else if (tail) params.set("latest", "true");
    for (const command of watch.splice(0, 48)) params.append("watch", command);
    const page = await read(params, signal);
    signal.throwIfAborted();
    const rows = Array.isArray(page) ? page : page.items;
    const pending = Array.isArray(page) ? [] : page.pendingItems ?? [];
    for (const row of [...rows, ...pending]) {
      if (row.sessionId !== sessionId || !row.id || !Number.isSafeInteger(row.sequence) || row.sequence < 1) {
        throw new ContractViolation("Invalid session message identity.");
      }
    }
    for (const update of Array.isArray(page) ? [] : page.updates ?? []) {
      if (!Number.isSafeInteger(update.sequence) || update.sequence < 1) {
        throw new ContractViolation("Invalid session input sequence.");
      }
      updates.set(update.id, update);
    }
    items.push(...pending, ...rows);
    if (rows.length) {
      const next = rows[rows.length - 1].sequence;
      if (next <= after || (before && next >= before)) {
        throw new ContractViolation("Session message cursor did not advance.");
      }
      after = next;
    }
    if (tail && !Array.isArray(page) && typeof page.hasOlder === "boolean") {
      if (page.hasOlder && !rows.length) throw new ContractViolation("Missing history cursor.");
      older = page.hasOlder ? rows[0].sequence : null;
      break;
    }
    // An older server ignores latest and returns the *first* page. Complete
    // that read rather than mistaking it for the end of the conversation.
    if (tail) legacy = true;
    more = !Array.isArray(page) && rows.length >= limit;
  } while (more || watch.length);

  const incoming = adaptCanonicalMessages(items);
  if (!baseline || !delta) return { items: incoming, after, before: older, legacy };
  const latest = current?.() ?? baseline;
  const hydrated = mergeMessages(latest.items, incoming).map(row => {
    const update = updates.get(row.id);
    if (!update || !row.commandId || update.commandId !== row.commandId || update.sequence < row.sequence) return row;
    return { ...row, inputStatus: update.inputStatus, runId: update.runId,
      routeRetry: update.routeRetry, sequence: update.sequence };
  });
  // A local withdrawal, queue receipt or promotion can race this request.
  // Keep those writes; a subsequent refresh will reconcile them on the server.
  if (latest !== baseline) {
    const previous = new Map(baseline.items.map(row => [row.id, row]));
    const changed = latest.items.filter(row => previous.get(row.id) !== row);
    return { ...latest, items: mergeMessages(hydrated, changed), after };
  }
  return { ...latest, items: hydrated.sort((a, b) => a.sequence - b.sequence), after };
}
