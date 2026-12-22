import test from "node:test";
import assert from "node:assert/strict";
import { deferRunHistory } from "./inspector-run-ids.ts";
import { createHistoryQueue, publicationChanged } from "./inspector-history.ts";
import type { ExecutionEvent } from "../../execution/lib/execution-event.ts";

test("only confirmed, successful history folds; live, failed and pending decisions stay visible", () => {
  const success = { phase: "ended", outcome: "ok" };
  assert.equal(deferRunHistory(success, false, false), "fold");
  assert.equal(deferRunHistory(undefined, true, false), "wait");
  assert.equal(deferRunHistory(success, true, true), "show");
  for (const view of [undefined, { phase: "alive" }, { ...success, waitingOn: {} },
    { ...success, outcome: "failed" }, { ...success, error: {} }, { ...success, transcriptIncomplete: true }]) {
    assert.equal(deferRunHistory(view, false, false), "show");
  }
});

test("historical publications do not repeatedly invalidate records, a new publication does", () => {
  const seen = new Map<string, string>();
  const ids = ["a", "b"];
  const a = [{ kind: "run.completed", id: "1" } as ExecutionEvent];
  const b = [{ kind: "artifact.created", id: "2" } as ExecutionEvent];
  assert.equal(publicationChanged(seen, "s", ids, [a, undefined]), false);
  assert.equal(publicationChanged(seen, "s", ids, [a, b]), false);
  assert.equal(publicationChanged(seen, "s", ids, [a, [...b, { kind: "run.completed", id: "3" } as ExecutionEvent]]), true);
});

test("inspector bounds parallel history reads and skips cancelled work", async () => {
  const read = createHistoryQueue(2);
  const controller = new AbortController();
  const cancelled = new AbortController();
  let active = 0;
  let peak = 0;
  const requests = [1, 2, 3, 4, 5].map(i => read(i === 3 ? cancelled.signal : controller.signal, async () => {
    active++;
    peak = Math.max(peak, active);
    await Promise.resolve();
    active--;
    return i;
  }));
  cancelled.abort();
  const results = await Promise.allSettled(requests);
  assert.equal(peak, 2);
  assert.deepEqual(results.map(r => r.status), ["fulfilled", "fulfilled", "rejected", "fulfilled", "fulfilled"]);
});
