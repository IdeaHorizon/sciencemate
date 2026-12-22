import type { ExecutionEvent } from "../../execution/lib/execution-event.ts";

/** Bound historical reads without occupying the entire pool needed by live runs. */
export function createHistoryQueue(limit = 3) {
  let active = 0;
  const waiting = new Set<() => void>();
  return async function read<T>(signal: AbortSignal, request: () => Promise<T>) {
    signal.throwIfAborted();
    if (active >= limit) {
      await new Promise<void>((resolve, reject) => {
        const abort = () => {
          waiting.delete(start);
          reject(signal.reason);
        };
        const start = () => {
          waiting.delete(start);
          signal.removeEventListener("abort", abort);
          resolve();
        };
        waiting.add(start);
        signal.addEventListener("abort", abort, { once: true });
      });
    } else active++;
    try {
      signal.throwIfAborted();
      return await request();
    } finally {
      const next = waiting.values().next().value;
      if (next) next();
      else active--;
    }
  };
}

const publicationKinds = new Set([
  "artifact.created", "artifact.versioned", "artifact.frozen",
  "run.completed", "run.incomplete", "run.failed", "run.cancelled",
]);

/** A newly loaded run establishes a baseline, even if its last event is a
 * publication. Only a change to an existing baseline is a live update. */
export function publicationChanged(
  latest: Map<string, string>,
  sessionId: string,
  ids: readonly string[],
  histories: readonly (ExecutionEvent[] | undefined)[],
) {
  let changed = false;
  histories.forEach((items, index) => {
    if (!items) return;
    const key = sessionId + ":" + ids[index];
    const id = items.findLast(event => publicationKinds.has(event.kind))?.id ?? "";
    if (latest.has(key) && latest.get(key) !== id) changed = true;
    latest.set(key, id);
  });
  return changed;
}
