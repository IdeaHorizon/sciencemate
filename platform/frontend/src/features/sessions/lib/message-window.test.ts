import test from "node:test";
import assert from "node:assert/strict";
import { readMessageWindow, prependHistory, unsettledInput } from "./message-window.ts";
import { splitSessionInputs } from "./turn-queue.ts";

const signal = new AbortController().signal;
const row = (sequence: number) => ({
  sequence, id: String(sequence), sessionId: "s", role: "user" as const,
  content: "input", createdAt: "2026-01-01", commandId: "c" + sequence,
});

test("cold opens read only the tail; pending inputs do not move the history boundary", async () => {
  const tail = await readMessageWindow("s", async (params, seen) => {
    assert.equal(seen, signal);
    assert.equal(params.get("latest"), "true");
    assert.equal(params.get("limit"), "60");
    return { items: [row(99), row(101)], pendingItems: [{ ...row(2), inputStatus: "queued" }], hasOlder: true };
  }, { signal });
  assert.equal(tail.before, 99);
  assert.equal(tail.after, 101);
  assert.deepEqual(splitSessionInputs(tail.items).queue.map(x => x.id), ["2"]);
  const older = await readMessageWindow("s", async params => {
    assert.equal(params.get("beforeSequence"), "99");
    assert(!params.has("latest"));
    return { items: [row(2), row(89)], hasOlder: false };
  }, { signal, before: 99 });
  const merged = prependHistory(tail, 99, older)!;
  assert.deepEqual(merged.items.map(x => x.id), ["2", "89", "99", "101"]);
  assert.equal(merged.before, null);
  assert.equal(merged.after, 101);
  assert.equal(merged.items[0].inputStatus, "queued");
});

test("an outage stays withdrawable and clears when the same command starts", async () => {
  const first = { ...row(1), inputStatus: "queued", routeRetry: 1, runId: null };
  const initial = await readMessageWindow("s", async () => ({ items: [first], hasOlder: false }), { signal });
  assert.equal(splitSessionInputs(initial.items).queue[0].routeRetry, 1);
  const waiting = await readMessageWindow("s", async () => ({
    items: [], updates: [{ ...first, routeRetry: 2 }],
  }), { signal, current: () => initial });
  assert.equal(waiting.items[0].routeRetry, 2);
  assert(unsettledInput(waiting.items[0]));
  const done = await readMessageWindow("s", async () => ({
    items: [], updates: [{ ...row(1), inputStatus: "started", runId: "r" }],
  }), { signal, current: () => waiting });
  assert.equal(done.items[0].routeRetry, undefined);
  assert.equal(splitSessionInputs(done.items).queue.length, 0);
});

test("incremental polls apply promotions, withdrawals, and newly appended messages exactly once", async () => {
  const baseline = await readMessageWindow("s", async () => ({
    items: [1, 4].map(n => ({ ...row(n), inputStatus: "queued" })), hasOlder: false,
  }), { signal });
  const moved = { ...row(1), sequence: 7, runId: "r", inputStatus: "started" };
  const delta = await readMessageWindow("s", async params => {
    assert.equal(params.get("afterSequence"), "4");
    assert.deepEqual(params.getAll("watch"), ["c1", "c4"]);
    return { items: [row(6), moved], updates: [
      moved, { ...row(4), inputStatus: "withdrawn", runId: null },
    ] };
  }, { signal, current: () => baseline });
  assert.equal(delta.after, 7);
  assert.deepEqual(splitSessionInputs(delta.items).transcript.map(x => x.id), ["6", "1"]);
  assert.equal(delta.items.at(-1)?.runId, "r");
  assert.equal(splitSessionInputs(delta.items).queue.length, 0);
});

test("a late status response never undoes an optimistic withdrawal", async () => {
  let current = await readMessageWindow("s", async () => ({
    items: [{ ...row(1), inputStatus: "queued" }], hasOlder: false,
  }), { signal });
  const delta = await readMessageWindow("s", async () => {
    current = { ...current, items: [{ ...current.items[0], inputStatus: "withdrawn" }] };
    return { items: [], updates: [{ ...row(1), inputStatus: "queued", runId: null }] };
  }, { signal, current: () => current });
  assert.equal(delta.items[0].inputStatus, "withdrawn");
});

test("legacy servers ignoring latest still return the whole conversation, unless cancelled", async () => {
  const first = Array.from({ length: 60 }, (_, n) => row(n + 1));
  const result = await readMessageWindow("s", async params =>
    ({ items: params.get("afterSequence") === "0" ? first : [row(80)] }), { signal });
  assert.equal(result.items.length, 61);
  assert(result.legacy);
  const controller = new AbortController();
  let calls = 0;
  await assert.rejects(readMessageWindow("s", async () => {
    calls += 1;
    controller.abort();
    return { items: first };
  }, { signal: controller.signal }), { name: "AbortError" });
  assert.equal(calls, 1);
  await assert.rejects(readMessageWindow("s", async () => ({ items: [{ ...row(1), sessionId: "other" }] }), { signal }));
});

test("late confirmations are observed without keeping the two-second timer alive", async () => {
  const previous = await readMessageWindow("s", async () => ({
    items: [{ ...row(1), inputStatus: "unconfirmed" }], hasOlder: false,
  }), { signal });
  assert.equal(unsettledInput(previous.items[0]), false);
  const latest = await readMessageWindow("s", async params => {
    assert.deepEqual(params.getAll("watch"), ["c1"]);
    return { items: [], updates: [{ ...row(1), inputStatus: "read", runId: "r" }] };
  }, { signal, current: () => previous });
  assert.equal(latest.items[0].inputStatus, "read");
});
