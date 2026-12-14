import test from "node:test";
import assert from "node:assert/strict";
import type { SessionMessage } from "../types";
import { recordQueueReceipt, restoreDraft, splitSessionInputs } from "./turn-queue.ts";

function input(id: string, sequence: number, inputStatus: string): SessionMessage {
  return {
    id, sessionId: "s", actorUserId: "u", role: "user", content: "same text", commandId: "cmd-" + id,
    sequence, inputStatus, runId: inputStatus === "started" ? "run-" + id : null,
    offerId: null, createdAt: "2026-12-14",
  };
}
const receipt = { messageId: "a", commandId: "cmd-a", messageSequence: 2 };

test("queue and transcript stay separate across receipts, reload and withdrawal", () => {
  const first = input("initial", 1, "started");
  const other = input("b", 3, "queued");
  const rows = recordQueueReceipt([first, other], receipt, "same text", "s", "u")!;
  const { queue, transcript } = splitSessionInputs(rows);
  assert.deepEqual(transcript, [first]);
  assert.deepEqual(queue.map(m => m.commandId), ["cmd-a", "cmd-b"]);
  const reloaded = [first, input("a", 2, "withdrawn"), other];
  assert.equal(recordQueueReceipt(reloaded, receipt, "same text", "s", "u"), reloaded);
  assert.deepEqual(splitSessionInputs(reloaded), { transcript: [first], queue: [other] });
  assert.equal(restoreDraft("draft", "line 1\nline 2"), "draft\nline 1\nline 2");
  assert.equal(restoreDraft("", "message"), "message");
});

test("a promoted input appears once, after the previous reply, even across page boundaries", () => {
  const previous = { ...input("previous", 4, "started"), role: "assistant" as const, inputStatus: null };
  const started = input("a", 5, "started");
  const next = input("b", 3, "queued");
  const rows = [input("a", 2, "queued"), next, previous, started];
  assert.deepEqual(splitSessionInputs(rows), { transcript: [previous, started], queue: [next] });
  assert.equal(recordQueueReceipt(rows, receipt, "same text", "s", "u"), rows);
});

test("current-turn updates and unsuccessful receipts stay available for editing", () => {
  const rows = ["read", "unused", "failed", "interrupted"].map((status, i) => input(status, i, status));
  assert.deepEqual(splitSessionInputs(rows), { transcript: rows, queue: [] });
});
