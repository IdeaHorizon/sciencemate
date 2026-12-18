import assert from "node:assert/strict";
import test from "node:test";
import type { ResearchSession, SessionMessage } from "../sessions/types";
import { quickReport } from "./quick-report.ts";

test("quick download runs without cached data, network, a token or a version request", () => {
  const report = quickReport({ online: false, attempts: [], build: "0.5.27", agent: "Windows private" });
  assert.equal(report.os, "Windows");
  assert.equal(report.version, "0.5.27");
  assert.equal(report.session, undefined);
  assert.equal(report.browser_online, false);
  assert.doesNotMatch(JSON.stringify(report), /private/);
});

test("a blocked, failed or successful export leaves a bounded record without raw errors or chat", () => {
  const detail = { projectId: "p", id: "s", title: "private", runCount: 19, execution: {
    runId: "r", phase: "interrupted", error: { message: "private" }, label: "private",
    observation: { observer: "recovering", disconnectCount: 3 },
  } } as unknown as ResearchSession;
  const messages = Array.from({ length: 100_000 }, (_, n) => ({
    sessionId: n === 99999 ? "other" : "s", id: "m-" + n, sequence: n, role: "assistant",
    content: "private", actorUserId: "private",
  } as SessionMessage));
  const report = quickReport({ project: "p", session: "s", detail, messages, agent: "Linux", online: true,
    attempts: [
      { scope: "detailed", status: "error", http: 503, code: "diagnostics_deadline", elapsed: 45032, requestId: "deadbeef", started: 4000 },
      { scope: "summary", status: "error", code: "private", elapsed: 100, requestId: "private", started: 6000 },
      { scope: "summary", status: "pending", started: 9000, elapsed: 400 },
      { scope: "summary", status: "success", started: 8000, elapsed: 300 },
    ],
  });
  assert.equal(report.session?.cached_message_count, 100_000);
  assert.equal(report.session?.recent_messages?.length, 11);
  assert.equal(report.session?.run?.disconnects, 3);
  assert.equal(report.recent_exports[0].request_id, "deadbeef");
  assert.equal(report.recent_exports[0].duration_ms, 45032);
  assert.deepEqual(report.recent_exports.map(e => e.code), ["diagnostics_deadline", "network", "pending", "save_requested"]);
  assert.doesNotMatch(JSON.stringify(report), /private|m-99999/);
  assert.ok(JSON.stringify(report).length < 4096);
});
