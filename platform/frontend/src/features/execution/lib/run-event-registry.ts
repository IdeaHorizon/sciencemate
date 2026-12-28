import { isCoordinatorStatement } from "./event-audience.ts";
import { belongsToRun } from "./run-scope.ts";
import type { ExecutionEvent } from "./execution-event.ts";
import type {
  CanonicalRunStreamEnd,
  TransientRunToken,
  TransientRunTokenGap,
} from "./run-event-stream.ts";
import { createRunEventIndex, mergeCanonicalRunEvents } from "./run-event-reader.ts";
import { eventReadFailure, retryableEventRead, type EventReadFailure } from "./run-event-recovery.ts";

export type RunEventRegistrySnapshot = {
  events: ExecutionEvent[];
  assistantDraft: string;
  assistantDraftIncomplete: boolean;
  phase: "connecting" | "live" | "reconnecting" | "polling" | "terminal" | "error";
  lastStreamFailure?: EventReadFailure;
  lastBackfillFailure?: EventReadFailure;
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
    onReady: () => void,
  ) => Promise<CanonicalRunStreamEnd>;
  readFallback: (afterSequence: number, signal: AbortSignal) => Promise<ExecutionEvent[]>;
  onEvents: (events: ExecutionEvent[], previous?: ExecutionEvent[], added?: ExecutionEvent[]) => void;
  onTerminal: (end: CanonicalRunStreamEnd) => void | Promise<void>;
  maxReconnectAttempts?: number;
  waitBeforeReconnect?: (attempt: number, signal: AbortSignal) => Promise<void>;
  waitBeforePoll?: (signal: AbortSignal) => Promise<void>;
};

type RegistryEntry = {
  options: RunEventRegistryOptions;
  snapshot: RunEventRegistrySnapshot;
  listeners: Set<(snapshot: RunEventRegistrySnapshot) => void>;
  controller: AbortController;
  running: boolean;
  lastActivity?: number;
  index?: ReturnType<typeof createRunEventIndex>;
  pending: ExecutionEvent[];
  batchTimer?: ReturnType<typeof globalThis.setTimeout>;
  idleTimer?: ReturnType<typeof globalThis.setTimeout>;
  /**
   * 连续失败的次数，**挂在条目上而不是一次 follow 的局部变量上**。
   * 从前每次 follow 从 0 数起：五次失败进 error 之后，任何一次重渲染的 acquire
   * 都会再起一次 follow、再数五次 —— 一条永远契约失败的流就这样以渲染的节奏
   * 无限重开（2026-09-09 node20）。退避与上限必须跨重启生效；收到一条事件才清零。
   */
  reconnectFailures: number;
};

function delay(milliseconds: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    signal.throwIfAborted();
    const timeout = globalThis.setTimeout(() => {
      signal.removeEventListener("abort", abort);
      resolve();
    }, milliseconds);
    function abort() {
      globalThis.clearTimeout(timeout);
      reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
    }
    signal.addEventListener("abort", abort, { once: true });
  });
}

function defaultReconnectDelay(attempt: number, signal: AbortSignal) {
  return delay(Math.min(4_000, 250 * (2 ** (attempt - 1))), signal);
}

const defaultPollDelay = (signal: AbortSignal) => delay(5_000, signal);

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

  private readonly batchMs: number;

  constructor(options?: { idleGraceMs?: number; batchMs?: number }) {
    this.batchMs = options?.batchMs ?? 0;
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
      this.flush(entry);
      entry.controller.abort(new DOMException(reason, "AbortError"));
      entry.running = false;
      entry.index = undefined;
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
        options.initialEvents,
        [],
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
        pending: [],
        reconnectFailures: 0,
      };
      this.entries.set(options.key, entry);
    } else {
      this.clearIdleTimer(entry);
      this.flush(entry);
      entry.options = options;
      const previous = entry.snapshot.events;
      entry.snapshot = {
        ...entry.snapshot,
        events: mergeCanonicalRunEvents(
          entry.snapshot.events,
          options.initialEvents,
          options.sessionId,
          options.runId,
        ),
      };
      if (entry.snapshot.events !== previous) entry.index = undefined;
    }

    entry.listeners.add(listener);
    options.onEvents(entry.snapshot.events);
    listener(entry.snapshot);
    if (!entry.running && entry.snapshot.phase !== "terminal" && entry.snapshot.phase !== "error") {
      this.start(entry);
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

  private start(entry: RegistryEntry) {
    entry.controller = new AbortController();
    entry.running = true;
    void this.follow(entry);
  }

  retry(key: string) {
    const entry = this.entries.get(key);
    if (!entry?.listeners.size || !["error", "polling", "reconnecting"].includes(entry.snapshot.phase)) return;
    this.pauseIdleEntry(entry, "run-event-reader-retry");
    entry.reconnectFailures = 0;
    this.start(entry);
  }

  hasRecentActivity(key: string) {
    const entry = this.entries.get(key);
    return Boolean(entry?.running && entry.listeners.size && entry.snapshot.phase === "live"
      && entry.lastActivity && Date.now() - entry.lastActivity < 20_000);
  }

  stopAll(reason = "Run event registry stopped") {
    for (const entry of this.entries.values()) {
      this.clearIdleTimer(entry);
      globalThis.clearTimeout(entry.batchTimer);
      entry.controller.abort(new DOMException(reason, "AbortError"));
      entry.running = false;
    }
    this.entries.clear();
  }

  private publish(entry: RegistryEntry, snapshot: RunEventRegistrySnapshot, added?: ExecutionEvent[]) {
    const previous = entry.snapshot.events;
    entry.snapshot = snapshot;
    if (previous !== snapshot.events) entry.options.onEvents(snapshot.events, previous, added);
    for (const listener of entry.listeners) listener(snapshot);
  }

  private flush(entry: RegistryEntry, clearDraft = false) {
    globalThis.clearTimeout(entry.batchTimer);
    entry.batchTimer = undefined;
    if (!entry.pending.length) return;
    const added = entry.pending;
    entry.pending = [];
    const current = entry.snapshot.events;
    const events = current.concat(added);
    if (added.some((event, i) => event.sequence <= (events[current.length + i - 1]?.sequence ?? 0))) {
      events.sort((a, b) => a.sequence - b.sequence);
    }
    this.publish(entry, {
      ...entry.snapshot, events,
      assistantDraft: clearDraft ? "" : entry.snapshot.assistantDraft,
    }, added);
  }

  private append(entry: RegistryEntry, event: ExecutionEvent) {
    if (!entry.index) {
      const index = createRunEventIndex(entry.options.sessionId, entry.options.runId);
      for (const known of entry.snapshot.events) index.accept(known);
      entry.index = index;
    }
    const accepted = entry.index.accept(event);
    if (!accepted) return;
    entry.pending.push(accepted);
    // Receipts, decisions and run lifecycle changes are interactive. Never
    // leave them waiting behind a frame's worth of trace/progress events.
    const narration = event.kind === "agent.message"
      && isCoordinatorStatement(event, entry.options.runId);
    if (!this.batchMs || narration || /^(run|decision|permission|interrupt|interject)\./.test(event.kind)) {
      this.flush(entry, narration);
    } else if (entry.batchTimer === undefined) {
      entry.batchTimer = globalThis.setTimeout(() => this.flush(entry), this.batchMs);
    }
  }

  // Keep one reader per run. After the fast reconnect budget, poll the
  // durable log every 5s and probe the stream once per 30s. An empty page
  // is a successful read, not evidence of either a failure or completion.
  private async backfill(entry: RegistryEntry, signal: AbortSignal, polling: boolean) {
    const { sessionId, runId, readFallback } = entry.options;
    try {
      const cursor = entry.snapshot.events.at(-1)?.sequence ?? 0;
      const missed = await readFallback(cursor, signal);
      if (signal.aborted) return;
      const current = entry.snapshot.events;
      const events = missed.length ? mergeCanonicalRunEvents(current, missed, sessionId, runId) : current;
      if (events !== current) entry.index = undefined;
      this.publish(entry, {
        ...entry.snapshot, events, phase: polling ? "polling" : "reconnecting", error: undefined,
      });
    } catch (error) {
      if (signal.aborted) return;
      this.publish(entry, {
        ...entry.snapshot, phase: retryableEventRead(error) ? "reconnecting" : "error",
        error, lastBackfillFailure: eventReadFailure("backfill", error),
      });
    }
  }

  private async follow(entry: RegistryEntry) {
    const maximum = Math.max(1, entry.options.maxReconnectAttempts ?? 5);
    const { signal } = entry.controller;
    const connected = () => {
      if (signal.aborted) return;
      entry.lastActivity = Date.now();
      if (entry.snapshot.phase !== "live") this.publish(entry, { ...entry.snapshot, phase: "live", error: undefined });
    };
    while (!signal.aborted) {
      if (entry.reconnectFailures >= maximum) {
        for (let tick = 0; tick < 6; tick++) {
          try {
            await (entry.options.waitBeforePoll ?? defaultPollDelay)(signal);
          } catch {
            if (!signal.aborted) entry.running = false;
            return;
          }
          if (signal.aborted) return;
          await this.backfill(entry, signal, true);
          if (signal.aborted) return;
          if (entry.snapshot.phase === "error") {
            entry.running = false;
            return;
          }
        }
      }
      if (!entry.reconnectFailures) this.publish(entry, { ...entry.snapshot, phase: "connecting", error: undefined });
      try {
        const end = await entry.options.readStream(
          entry.snapshot.events.at(-1)?.sequence ?? 0,
          signal,
          (event) => {
            if (signal.aborted) return;
            this.append(entry, event);
            entry.reconnectFailures = 0;
            connected();
          },
          (token) => {
            if (signal.aborted || !belongsToRun(token, entry.options.runId)) return;
            connected();
            if (entry.snapshot.assistantDraftIncomplete) return;
            this.publish(entry, {
              ...entry.snapshot,
              assistantDraft: entry.snapshot.assistantDraft + token.text,
              phase: "live",
            });
          },
          (gap) => {
            if (signal.aborted || !belongsToRun(gap, entry.options.runId)) return;
            connected();
            this.publish(entry, {
              ...entry.snapshot,
              assistantDraft: "",
              assistantDraftIncomplete: true,
              phase: "live",
            });
          },
          connected,
        );
        if (signal.aborted) return;
        this.flush(entry);
        entry.index = undefined;
        this.publish(entry, {
          ...entry.snapshot,
          assistantDraft: "",
          assistantDraftIncomplete: false,
          phase: "terminal", error: undefined,
          end,
        });
        entry.running = false;
        await entry.options.onTerminal(end);
        return;
      } catch (error) {
        if (signal.aborted || entry.snapshot.phase === "terminal") return;
        this.flush(entry);
        entry.lastActivity = undefined;
        entry.reconnectFailures = Math.min(maximum, entry.reconnectFailures + 1);
        entry.index = undefined;
        this.publish(entry, {
          ...entry.snapshot, phase: "reconnecting", assistantDraft: "", assistantDraftIncomplete: false,
          lastStreamFailure: eventReadFailure("stream", error),
        });
        await this.backfill(entry, signal, entry.reconnectFailures >= maximum);
        if (signal.aborted) return;
        if (entry.snapshot.phase === "error") {
          entry.running = false;
          return;
        }
        if (entry.reconnectFailures >= maximum) continue;
        try {
          await (entry.options.waitBeforeReconnect ?? defaultReconnectDelay)(
            entry.reconnectFailures,
            signal,
          );
        } catch {
          if (!signal.aborted) entry.running = false;
          return;
        }
      }
    }
    if (!signal.aborted) entry.running = false;
  }
}

export const canonicalRunEventRegistry = new CanonicalRunEventRegistry({ batchMs: 16 });
