import { belongsToRun } from "./run-scope.ts";
import type { ExecutionEvent } from "./execution-event.ts";
import type {
  CanonicalRunStreamEnd,
  TransientRunToken,
  TransientRunTokenGap,
} from "./run-event-stream.ts";
import { mergeCanonicalRunEvents } from "./run-event-reader.ts";

export type RunEventRegistrySnapshot = {
  events: ExecutionEvent[];
  assistantDraft: string;
  assistantDraftIncomplete: boolean;
  phase: "connecting" | "live" | "reconnecting" | "terminal" | "error";
  error?: unknown;
  end?: CanonicalRunStreamEnd;
};

export type RunEventRegistryOptions = {
  key: string;
  sessionId: string;
  runId: string;
  initialEvents: readonly ExecutionEvent[];
  readStream: (
    afterSequence: number,
    signal: AbortSignal,
    onEvent: (event: ExecutionEvent) => void,
    onToken: (token: TransientRunToken) => void,
    onTokenGap: (gap: TransientRunTokenGap) => void,
  ) => Promise<CanonicalRunStreamEnd>;
  readFallback: (afterSequence: number) => Promise<ExecutionEvent[]>;
  onEvents: (events: ExecutionEvent[]) => void;
  onTerminal: (end: CanonicalRunStreamEnd) => void | Promise<void>;
  maxReconnectAttempts?: number;
  waitBeforeReconnect?: (attempt: number, signal: AbortSignal) => Promise<void>;
};

type RegistryEntry = {
  options: RunEventRegistryOptions;
  snapshot: RunEventRegistrySnapshot;
  listeners: Set<(snapshot: RunEventRegistrySnapshot) => void>;
  controller: AbortController;
  running: boolean;
  idleTimer?: ReturnType<typeof globalThis.setTimeout>;
  /**
   * 连续失败的次数，**挂在条目上而不是一次 follow 的局部变量上**。
   * 从前每次 follow 从 0 数起：五次失败进 error 之后，任何一次重渲染的 acquire
   * 都会再起一次 follow、再数五次 —— 一条永远契约失败的流就这样以渲染的节奏
   * 无限重开（2026-09-09 node20）。退避与上限必须跨重启生效；收到一条事件才清零。
   */
  reconnectFailures: number;
};

function defaultReconnectDelay(attempt: number, signal: AbortSignal) {
  const milliseconds = Math.min(4_000, 250 * (2 ** (attempt - 1)));
  return new Promise<void>((resolve, reject) => {
    const timeout = globalThis.setTimeout(resolve, milliseconds);
    signal.addEventListener("abort", () => {
      globalThis.clearTimeout(timeout);
      reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
    }, { once: true });
  });
}

/**
 * App-lifetime registry for active durable Run subscriptions.
 *
 * Brief unmounts (StrictMode double-mount, quick route toggles) keep the stream
 * alive during `idleGraceMs` with zero reconnects, while leaving a session for
 * good or switching to another active session releases the idle transport socket
 * so browser HTTP/1.1 connection pools are never exhausted. Cached events stay
 * in memory so returning resumes cleanly from the last cursor.
 */
export class CanonicalRunEventRegistry {
  private entries = new Map<string, RegistryEntry>();
  private readonly idleGraceMs: number;

  constructor(options?: { idleGraceMs?: number }) {
    this.idleGraceMs = options?.idleGraceMs ?? 2_000;
  }

  private clearIdleTimer(entry: RegistryEntry) {
    if (entry.idleTimer !== undefined) {
      globalThis.clearTimeout(entry.idleTimer);
      entry.idleTimer = undefined;
    }
  }

  private pauseIdleEntry(entry: RegistryEntry, reason: string) {
    this.clearIdleTimer(entry);
    if (entry.running) {
      entry.controller.abort(new DOMException(reason, "AbortError"));
      entry.running = false;
    }
  }

  acquire(
    options: RunEventRegistryOptions,
    listener: (snapshot: RunEventRegistrySnapshot) => void,
  ) {
    // Switching to another active run frees any idle observer socket immediately.
    for (const [otherKey, other] of this.entries.entries()) {
      if (otherKey !== options.key && other.listeners.size === 0 && other.running) {
        this.pauseIdleEntry(other, "run-event-observer-superseded");
      }
    }

    let entry = this.entries.get(options.key);
    if (!entry) {
      const events = mergeCanonicalRunEvents(
        [],
        options.initialEvents,
        options.sessionId,
        options.runId,
      );
      entry = {
        options,
        snapshot: {
          events,
          assistantDraft: "",
          assistantDraftIncomplete: false,
          phase: "connecting",
        },
        listeners: new Set(),
        controller: new AbortController(),
        running: false,
        reconnectFailures: 0,
      };
      this.entries.set(options.key, entry);
    } else {
      this.clearIdleTimer(entry);
      entry.options = options;
      entry.snapshot = {
        ...entry.snapshot,
        events: mergeCanonicalRunEvents(
          entry.snapshot.events,
          options.initialEvents,
          options.sessionId,
          options.runId,
        ),
      };
    }

    entry.listeners.add(listener);
    options.onEvents(entry.snapshot.events);
    listener(entry.snapshot);
    const maximum = options.maxReconnectAttempts ?? 5;
    if (
      !entry.running
      && entry.snapshot.phase !== "terminal"
      && entry.reconnectFailures < maximum
    ) {
      entry.controller = new AbortController();
      entry.running = true;
      void this.follow(entry);
    }

    const currentEntry = entry;
    return () => {
      currentEntry.listeners.delete(listener);
      if (currentEntry.listeners.size === 0 && currentEntry.running) {
        this.clearIdleTimer(currentEntry);
        if (this.idleGraceMs <= 0) {
          this.pauseIdleEntry(currentEntry, "run-event-observer-idle");
        } else {
          currentEntry.idleTimer = globalThis.setTimeout(() => {
            currentEntry.idleTimer = undefined;
            if (currentEntry.listeners.size === 0 && currentEntry.running) {
              this.pauseIdleEntry(currentEntry, "run-event-observer-idle");
            }
          }, this.idleGraceMs);
          (currentEntry.idleTimer as { unref?: () => void }).unref?.();
        }
      }
    };
  }

  snapshot(key: string) {
    return this.entries.get(key)?.snapshot;
  }

  stopAll(reason = "Run event registry stopped") {
    for (const entry of this.entries.values()) {
      this.clearIdleTimer(entry);
      entry.controller.abort(new DOMException(reason, "AbortError"));
      entry.running = false;
    }
    this.entries.clear();
  }

  private publish(entry: RegistryEntry, snapshot: RunEventRegistrySnapshot) {
    const eventsChanged = entry.snapshot.events !== snapshot.events;
    entry.snapshot = snapshot;
    // Streaming text and transport state do not change durable history. Feeding
    // it back through Query for every token used to deep-merge the entire Run.
    if (eventsChanged) entry.options.onEvents(snapshot.events);
    for (const listener of entry.listeners) listener(snapshot);
  }

  private async follow(entry: RegistryEntry) {
    const maximum = entry.options.maxReconnectAttempts ?? 5;
    let cursor = entry.snapshot.events.at(-1)?.sequence ?? 0;

    while (!entry.controller.signal.aborted && entry.reconnectFailures < maximum) {
      this.publish(entry, { ...entry.snapshot, phase: entry.reconnectFailures ? "reconnecting" : "live", error: undefined });
      try {
        const end = await entry.options.readStream(
          cursor,
          entry.controller.signal,
          (event) => {
            const events = mergeCanonicalRunEvents(
              entry.snapshot.events,
              [event],
              entry.options.sessionId,
              entry.options.runId,
            );
            cursor = events.at(-1)?.sequence ?? cursor;
            entry.reconnectFailures = 0;
            // The conversation draft belongs to the owning run. Child notes
            // may arrive while the assistant is still writing its update.
            const recordedNarration = event.kind === "agent.message"
              && belongsToRun({ runId: event.runId }, entry.options.runId);
            this.publish(entry, {
              ...entry.snapshot,
              events,
              assistantDraft: recordedNarration ? "" : entry.snapshot.assistantDraft,
              phase: "live",
              error: undefined,
            });
          },
          (token) => {
            if (!belongsToRun(token, entry.options.runId)) return;
            if (entry.snapshot.assistantDraftIncomplete) return;
            this.publish(entry, {
              ...entry.snapshot,
              assistantDraft: entry.snapshot.assistantDraft + token.text,
              phase: "live",
            });
          },
          (gap) => {
            if (!belongsToRun(gap, entry.options.runId)) return;
            this.publish(entry, {
              ...entry.snapshot,
              assistantDraft: "",
              assistantDraftIncomplete: true,
              phase: "live",
            });
          },
        );
        this.publish(entry, {
          ...entry.snapshot,
          assistantDraft: "",
          assistantDraftIncomplete: false,
          phase: "terminal",
          end,
        });
        await entry.options.onTerminal(end);
        entry.running = false;
        return;
      } catch (error) {
        if (entry.controller.signal.aborted) {
          entry.running = false;
          return;
        }
        entry.reconnectFailures += 1;
        let failure: unknown = error;
        try {
          const missed = await entry.options.readFallback(cursor);
          if (missed.length > 0) {
            const events = mergeCanonicalRunEvents(
              entry.snapshot.events,
              missed,
              entry.options.sessionId,
              entry.options.runId,
            );
            cursor = events.at(-1)?.sequence ?? cursor;
            this.publish(entry, { ...entry.snapshot, events, phase: "reconnecting" });
          }
        } catch (fallbackError) {
          failure = fallbackError;
        }
        if (entry.reconnectFailures >= maximum) {
          this.publish(entry, { ...entry.snapshot, phase: "error", error: failure });
          entry.running = false;
          return;
        }
        try {
          await (entry.options.waitBeforeReconnect ?? defaultReconnectDelay)(
            entry.reconnectFailures,
            entry.controller.signal,
          );
        } catch {
          entry.running = false;
          return;
        }
      }
    }
    entry.running = false;
  }
}

export const canonicalRunEventRegistry = new CanonicalRunEventRegistry();
