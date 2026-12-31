import test from "node:test";
import assert from "node:assert/strict";
import type { ExecutionEvent } from "./execution-event.ts";
import { activityForSnapshot, projectRunActivity } from "./run-activity-detail.ts";
import { ExecutionReadApiError, ExecutionReadContractError } from "./execution-read-client.ts";
import {
  CanonicalRunEventRegistry,
  type RunEventRegistryOptions,
} from "./run-event-registry.ts";

function event(sequence: number): ExecutionEvent {
  return {
    schemaVersion: 1,
    id: `event-${sequence}`,
    sequence,
    at: "2026-08-06T00:00:00Z",
    workspaceId: "workspace-a",
    projectId: "project-a",
    sessionId: "session-a",
    runId: "run-a",
    origin: "app_command",
    source: {},
    kind: "run.started",
    visibility: "summary",
    payload: {},
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

test("route release keeps one active observer and remount reads its in-memory events", async () => {
  const registry = new CanonicalRunEventRegistry();
  const stream = deferred<{ runId: string; status: string; nextAfterSequence: number }>();
  let streamCalls = 0;
  let streamSignal: AbortSignal | undefined;
  let emit: ((item: ExecutionEvent) => void) | undefined;
  let emitToken: ((item: { runId: string; text: string }) => void) | undefined;
  let emitTokenGap: ((item: { runId: string; recovery: "assistant_message" }) => void) | undefined;
  const cacheSnapshots: number[][] = [];
  const options: RunEventRegistryOptions = {
    key: "session-a:run-a",
    sessionId: "session-a",
    runId: "run-a",
    initialEvents: [event(1)],
    readStream(_cursor, signal, onEvent, onToken, onTokenGap) {
      streamCalls += 1;
      streamSignal = signal;
      emit = onEvent;
      emitToken = onToken;
      emitTokenGap = onTokenGap;
      return stream.promise;
    },
    async readFallback() { return []; },
    onEvents(items) { cacheSnapshots.push(items.map((item) => item.sequence)); },
    onTerminal() {},
  };

  const release = registry.acquire(options, () => {});
  await Promise.resolve();
  release();
  assert.equal(streamSignal?.aborted, false);

  emit?.(event(3));
  emitToken?.({ runId: "run-a", text: "Still working" });
  assert.deepEqual(cacheSnapshots.at(-1), [1, 3]);
  assert.equal(registry.snapshot(options.key)?.assistantDraft, "Still working");
  emit?.({ ...event(4), runId: "child", parentRunId: "run-a", kind: "agent.message" });
  assert.equal(registry.snapshot(options.key)?.assistantDraft, "Still working");
  emit?.({ ...event(5), kind: "agent.message" });
  assert.equal(registry.snapshot(options.key)?.assistantDraft, "");
  emitTokenGap?.({ runId: "run-a", recovery: "assistant_message" });
  emitToken?.({ runId: "run-a", text: "unreliable tail" });
  assert.equal(registry.snapshot(options.key)?.assistantDraft, "");
  assert.equal(registry.snapshot(options.key)?.assistantDraftIncomplete, true);

  const remount: number[][] = [];
  const releaseAgain = registry.acquire(options, (snapshot) => {
    remount.push(snapshot.events.map((item) => item.sequence));
  });
  assert.equal(streamCalls, 1);
  assert.deepEqual(remount[0], [1, 3, 4, 5]);
  assert.equal(registry.snapshot(options.key)?.assistantDraft, "");

  stream.resolve({ runId: "run-a", status: "completed", nextAfterSequence: 5 });
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(registry.snapshot(options.key)?.phase, "terminal");
  assert.equal(registry.snapshot(options.key)?.assistantDraft, "");
  assert.equal(registry.snapshot(options.key)?.assistantDraftIncomplete, false);
  releaseAgain();
  registry.stopAll();
});

test("a transport loss pages after the in-memory cursor before reconnecting", async () => {
  const registry = new CanonicalRunEventRegistry();
  const cursors: number[] = [];
  const fallbackCursors: number[] = [];
  let call = 0;
  const terminal = deferred<{ runId: string; status: string; nextAfterSequence: number }>();

  registry.acquire({
    key: "session-a:run-a",
    sessionId: "session-a",
    runId: "run-a",
    initialEvents: [event(2)],
    async readStream(cursor, _signal, onEvent) {
      cursors.push(cursor);
      call += 1;
      if (call === 1) {
        onEvent(event(4));
        throw new Error("network lost");
      }
      return terminal.promise;
    },
    async readFallback(cursor) {
      fallbackCursors.push(cursor);
      return [event(6)];
    },
    onEvents() {},
    onTerminal() {},
    waitBeforeReconnect: async () => {},
  }, () => {});

  for (let turn = 0; turn < 8 && cursors.length < 2; turn += 1) await Promise.resolve();
  assert.deepEqual(fallbackCursors, [4]);
  assert.deepEqual(cursors, [2, 6]);
  terminal.resolve({ runId: "run-a", status: "completed", nextAfterSequence: 6 });
  registry.stopAll();
});

test("long-history tokens notify drafts without republishing durable history", async () => {
  const registry = new CanonicalRunEventRegistry();
  const stream = deferred<{ runId: string; status: string; nextAfterSequence: number }>();
  let emitToken!: Parameters<RunEventRegistryOptions["readStream"]>[3];
  let emitEvent!: Parameters<RunEventRegistryOptions["readStream"]>[2];
  let cursor = -1;
  let historyWrites = 0;
  let draft = "";
  registry.acquire({
    key: "long-history",
    sessionId: "session-a",
    runId: "run-a",
    initialEvents: Array.from({ length: 4000 }, (_, index) => event(index + 1)),
    readStream(after, _signal, onEvent, onToken) {
      cursor = after;
      emitEvent = onEvent;
      emitToken = onToken;
      return stream.promise;
    },
    async readFallback() { return []; },
    onEvents() { historyWrites += 1; },
    onTerminal() {},
  }, (snapshot) => { draft = snapshot.assistantDraft; });
  assert.equal(cursor, 4000, "live stream must start after the seeded history");
  assert.equal(historyWrites, 1);
  for (let index = 0; index < 100; index += 1) {
    emitToken({ runId: "run-a", text: "a" });
  }
  assert.equal(draft.length, 100);
  assert.equal(historyWrites, 1, "text tokens must not re-merge 4000 durable events");
  emitEvent(event(4001));
  assert.equal(historyWrites, 2);
  emitEvent(event(4001));
  assert.equal(historyWrites, 2, "duplicate delivery must preserve history identity");
  stream.resolve({ runId: "run-a", status: "completed", nextAfterSequence: 4001 });
  await Promise.resolve();
  assert.equal(draft, "");
  assert.equal(historyWrites, 2);
  registry.stopAll();
});

test("after the reconnect limit, re-rendering shares one poller without reopening the stream", async () => {
  // 2026-09-09 node20：一条永远契约失败的流，五次失败进 error 后，每次重渲染的
  // acquire 又起一次 follow、又数五次 —— 以渲染的节奏无限重开，每次一条连接。
  const registry = new CanonicalRunEventRegistry({ idleGraceMs: 0 });
  const sleeping = deferred<void>();
  let polls = 0;
  let pollSignal: AbortSignal | undefined;
  let streamCalls = 0;
  const options: RunEventRegistryOptions = {
    key: "session-a:run-a",
    sessionId: "session-a",
    runId: "run-a",
    initialEvents: [event(1)],
    async readStream() {
      streamCalls += 1;
      throw new Error("transport unavailable");
    },
    async readFallback() {
      return [];
    },
    onEvents() {},
    onTerminal() {},
    maxReconnectAttempts: 2,
    waitBeforeReconnect: async () => undefined,
    waitBeforePoll: signal => {
      polls++;
      pollSignal = signal;
      return sleeping.promise;
    },
  };
  let phase = "";
  const release = registry.acquire(options, (snapshot) => { phase = snapshot.phase; });
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(streamCalls, 2);
  assert.equal(phase, "polling");
  const detach = registry.acquire(options, () => undefined);
  assert.equal(polls, 1);
  detach();
  release();
  assert.equal(pollSignal?.aborted, true);
  // 重渲染：再 acquire 一次
  registry.acquire(options, () => undefined);
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(streamCalls, 2, "超过上限后重渲染不许再开流");
  assert.equal(polls, 2);
  registry.stopAll();
  sleeping.resolve();
});

test("durable pages keep advancing through a stream outage and a failed poll, then resume live once", async () => {
  const registry = new CanonicalRunEventRegistry();
  const key = "session-a:run-a";
  const streamCursors: number[] = [];
  const reads: number[] = [];
  const finished = deferred<void>();
  let terminal = 0;
  registry.acquire({
    key, sessionId: "session-a", runId: "run-a", initialEvents: [event(1)],
    async readStream(after, _signal, onEvent) {
      streamCursors.push(after);
      if (streamCursors.length <= 5) throw new Error("disconnected");
      onEvent(event(after + 1));
      return { runId: "run-a", status: "completed", nextAfterSequence: after + 1 };
    },
    async readFallback(after) {
      reads.push(after);
      if (reads.length === 6) throw new ExecutionReadApiError({ status: 503, code: "database_busy", message: "test" });
      if (reads.length < 5) return [];
      return [event(after + 2)];
    },
    onEvents() {},
    onTerminal() { terminal++; finished.resolve(); },
    waitBeforeReconnect: async () => {},
    waitBeforePoll: async () => { assert.ok(reads.length <= 10); },
  }, () => {});
  await finished.promise;
  assert.equal(terminal, 1);
  assert.deepEqual(streamCursors, [1, 1, 1, 1, 1, 13]);
  assert.deepEqual(reads, [1, 1, 1, 1, 1, 3, 3, 5, 7, 9, 11]);
  const result = registry.snapshot(key)!;
  assert.deepEqual(result.events.map(e => e.sequence), [1, 3, 5, 7, 9, 11, 13, 14]);
  assert.equal(result.lastBackfillFailure?.http, 503);
  assert.equal(result.lastStreamFailure?.stage, "stream");
  assert.equal(result.phase, "terminal");
  assert.equal(result.error, undefined);
  registry.stopAll();
});

test("an invalid fallback page stops automatic reads, explicit retry keeps the last valid cursor", async () => {
  const registry = new CanonicalRunEventRegistry();
  const key = "session-a:run-a";
  const cursors: number[] = [];
  const ended = deferred<void>();
  const options: RunEventRegistryOptions = {
    key, sessionId: "session-a", runId: "run-a", initialEvents: [event(1)],
    async readStream(after, _signal, onEvent) {
      cursors.push(after);
      if (cursors.length === 1) {
        onEvent(event(2));
        throw new Error("network");
      }
      return { runId: "run-a", status: "completed", nextAfterSequence: after };
    },
    async readFallback() { return [{ ...event(3), sessionId: "other" }]; },
    onEvents() {}, onTerminal() { ended.resolve(); },
  };
  registry.acquire(options, () => {});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(registry.snapshot(key)?.phase, "error");
  assert.ok(registry.snapshot(key)?.error instanceof ExecutionReadContractError);
  registry.acquire(options, () => {});
  assert.deepEqual(cursors, [1]);
  registry.retry(key);
  registry.retry(key);
  await ended.promise;
  assert.deepEqual(cursors, [1, 2]);
  registry.stopAll();
});

test("leaving a session aborts idle streams after grace window and switching frees them immediately", async () => {
  const registry = new CanonicalRunEventRegistry({ idleGraceMs: 25 });
  const signals: Record<string, AbortSignal[]> = { a: [], b: [] };
  const cursors: Record<string, number[]> = { a: [], b: [] };
  const streamA1 = deferred<{ runId: string; status: string; nextAfterSequence: number }>();
  const streamA2 = deferred<{ runId: string; status: string; nextAfterSequence: number }>();
  const streamB1 = deferred<{ runId: string; status: string; nextAfterSequence: number }>();
  let emitA: ((item: ExecutionEvent) => void) | undefined;

  const optsA: RunEventRegistryOptions = {
    key: "session-a:run-a",
    sessionId: "session-a",
    runId: "run-a",
    initialEvents: [event(1)],
    readStream(cursor, signal, onEvent) {
      cursors.a.push(cursor);
      signals.a.push(signal);
      emitA = onEvent;
      return signals.a.length === 1 ? streamA1.promise : streamA2.promise;
    },
    async readFallback() { return []; },
    onEvents() {},
    onTerminal() {},
  };
  const optsB: RunEventRegistryOptions = {
    key: "session-b:run-b",
    sessionId: "session-b",
    runId: "run-b",
    initialEvents: [{ ...event(1), sessionId: "session-b", runId: "run-b" }],
    readStream(cursor, signal) {
      cursors.b.push(cursor);
      signals.b.push(signal);
      return streamB1.promise;
    },
    async readFallback() { return []; },
    onEvents() {},
    onTerminal() {},
  };

  const releaseA = registry.acquire(optsA, () => {});
  emitA?.(event(2));
  releaseA();
  assert.equal(signals.a[0].aborted, false, "brief unmount stays alive within grace window");

  // Switching to session B immediately frees idle session A's connection without waiting.
  const releaseB = registry.acquire(optsB, () => {});
  assert.equal(signals.a[0].aborted, true, "idle stream A must abort immediately when switching to B");
  assert.equal(signals.b[0].aborted, false);

  // Returning to session A resumes incrementally from its cached cursor (2), not 0.
  const releaseA2 = registry.acquire(optsA, () => {});
  assert.deepEqual(cursors.a, [1, 2]);
  releaseA2();
  releaseB();

  // After grace window expires with zero listeners, both streams abort cleanly.
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(signals.a[1].aborted, true);
  assert.equal(signals.b[0].aborted, true);
  registry.stopAll();
});

test("batched stream keeps identity checks, publishes deltas and flushes before decisions and terminal frames", async () => {
  const registry = new CanonicalRunEventRegistry({ batchMs: 500 });
  const stream = deferred<{ runId: string; status: string; nextAfterSequence: number }>();
  let emit!: (event: ExecutionEvent) => void;
  const writes: number[] = [];
  const added: number[] = [];
  let latest: ExecutionEvent[] | undefined;
  const key = "session-a:run-a";
  const release = registry.acquire({
    key, sessionId: "session-a", runId: "run-a", initialEvents: [event(1)],
    readStream(_after, _signal, onEvent, _token, _gap, onReady) {
      emit = onEvent;
      onReady();
      return stream.promise;
    },
    async readFallback() { return []; },
    onEvents(events, previous, delta) {
      if (latest) assert.equal(previous, latest);
      writes.push(events.length);
      added.push(delta?.length ?? 0);
      latest = events;
    },
    onTerminal() { assert.deepEqual(writes, [1, 52, 53]); },
  }, () => {});
  assert(registry.hasRecentActivity(key));
  for (let i = 2; i <= 51; i++) emit({ ...event(i), kind: "context.updated" });
  assert.deepEqual(writes, [1]);
  assert.throws(() => emit(event(10)), /conflicting/);
  assert.throws(() => emit({ ...event(52), sessionId: "other" }), /identity/);
  emit({ ...event(52), kind: "decision.required" });
  assert.deepEqual(writes, [1, 52]);
  emit({ ...event(53), kind: "context.updated" });
  stream.resolve({ runId: "run-a", status: "completed", nextAfterSequence: 53 });
  await Promise.resolve();
  assert.deepEqual(added, [0, 51, 1]);
  assert.equal(registry.hasRecentActivity(key), false);
  release();
  registry.stopAll();
});

test("live append reuses unchanged tools and preserves old snapshots across late events", () => {
  const registry = new CanonicalRunEventRegistry();
  const key = "session-a:run-a";
  let emit!: (item: ExecutionEvent) => void;
  const tool = { toolCallId: "a", toolName: "read_file", stepId: "s" };
  registry.acquire({
    key, sessionId: "session-a", runId: "run-a",
    initialEvents: [
      event(1),
      { ...event(2), kind: "tool.started", payload: tool },
      { ...event(3), kind: "tool.completed", payload: tool },
    ],
    readStream(_cursor, _signal, onEvent) {
      emit = onEvent;
      return new Promise(() => {});
    },
    async readFallback() { return []; },
    onEvents() {},
    onTerminal() {},
  }, () => {});
  const current = () => registry.snapshot(key)!.events;
  const original = current();
  const first = activityForSnapshot(original, false, "en");
  const check = () => {
    const detail = activityForSnapshot(current(), false, "en");
    assert.deepEqual(detail, projectRunActivity(current(), false, "en"));
    return detail;
  };
  emit({ ...event(5), kind: "tool.started", payload: { ...tool, toolCallId: "b" } });
  emit({ ...event(6), kind: "usage.updated" });
  assert.equal(check().steps[0].tools[0], first.steps[0].tools[0]);
  emit({ ...event(7), kind: "redaction.warning", payload: { sourceEventId: "event-2", codes: ["sensitive_value"] } });
  assert.deepEqual(check().steps[0].tools[0].notices, ["Sensitive values redacted"]);
  emit({ ...event(8), kind: "run.failed" });
  assert.equal(check().steps[0].tools[1].status, "interrupted");
  emit({ ...event(4), kind: "tool.started", payload: { ...tool, toolCallId: "c" } });
  assert.equal(check().toolCount, 3);
  for (const item of [event(9), { ...event(10), kind: "run.resumed" as const }]) {
    emit(item);
    check();
  }
  assert.deepEqual(first, projectRunActivity(original, false, "en"));
  assert.deepEqual(activityForSnapshot(original, true, "zh"), projectRunActivity(original, true, "zh"));
  registry.stopAll();
});
