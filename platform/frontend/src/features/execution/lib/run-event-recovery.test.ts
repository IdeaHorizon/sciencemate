import assert from "node:assert/strict";
import test from "node:test";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { createExecutionReadClient, ExecutionReadApiError, ExecutionReadContractError } from "./execution-read-client.ts";
import { eventReadFailure, eventReadPolicy, historyRefreshInterval, retryableEventRead } from "./run-event-recovery.ts";
import { FixtureContractError } from "./execution-event.ts";

test("only transient read failures poll on a live run, never on completed history", () => {
  const http = (status: number) => new ExecutionReadApiError({ status, code: "error", message: "test" });
  for (const error of [new TypeError("network"), new DOMException("slow", "TimeoutError"), http(408), http(429), http(503)]) {
    assert.equal(historyRefreshInterval(true, error), 10_000);
    assert.equal(historyRefreshInterval(false, error), false);
  }
  for (const error of [http(401), http(403), http(404), http(422), new DOMException("left", "AbortError"),
    new ExecutionReadContractError("identity"), new FixtureContractError("unreadable")]) {
    assert.equal(retryableEventRead(error), false);
    assert.equal(historyRefreshInterval(true, error), false);
  }
  assert.equal(historyRefreshInterval(true, null), false);
});

test("a failed history read keeps only safe correlation fields and a later page can succeed", async () => {
  let calls = 0;
  const client = createExecutionReadClient({ fetchImpl: async () => {
    calls++;
    return calls === 1
      ? Response.json({ message: "private", code: "private" }, { status: 503, headers: { "X-Request-ID": "deafbeef" } })
      : Response.json({ items: [], afterSequence: 91, nextAfterSequence: 91, hasMore: false });
  } });
  const read = () => client.listSessionEvents("session", 91, 1000, "run", true, new AbortController().signal);
  await assert.rejects(read, error => {
    const failure = eventReadFailure("history", error);
    assert.deepEqual(failure, { stage: "history", kind: "http", at: failure.at, http: 503, requestId: "deafbeef" });
    return true;
  });
  assert.equal((await read()).nextAfterSequence, 91);
});

test("a second observer learning the run ID does not repeat a denied read, manual retry is shared", async () => {
  const client = new QueryClient();
  const queryKey = ["run", "r", "events", "s"];
  let calls = 0;
  const queryFn = async () => {
    if (++calls === 1) throw new ExecutionReadApiError({ status: 403, code: "forbidden", message: "test" });
    return [91];
  };
  const header = new QueryObserver(client, { queryKey, queryFn, ...eventReadPolicy(true, false) });
  const card = new QueryObserver(client, { queryKey: ["none"], queryFn, ...eventReadPolicy(false, false) });
  const release = card.subscribe(() => {});
  try {
    assert.ok((await header.refetch()).isError);
    card.setOptions({ queryKey, queryFn, ...eventReadPolicy(true, true) });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 1);
    assert.equal(card.getCurrentResult().isError, true);
    assert.deepEqual((await card.refetch()).data, [91]);
    assert.deepEqual(client.getQueryData(queryKey), [91]);
    assert.equal(calls, 2);
  } finally {
    release();
    client.clear();
  }
});
