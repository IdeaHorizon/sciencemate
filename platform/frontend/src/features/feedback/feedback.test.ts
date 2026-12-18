import assert from "node:assert/strict";
import test from "node:test";
import { ApiClient } from "../../lib/api.ts";
import { disableMetrics, enableMetrics, measure, metricsView, receiver, requestStage } from "./metrics.ts";
import { exportTarget, feedbackReport, messageTarget, outputTarget } from "./report.ts";
import type { SessionMessage } from "../sessions/types";
import type { CatalogEntry } from "../../lib/api";

test("feedback pins the selected message, without chat text, identity or later run", () => {
  const message = { id: "m1", role: "assistant" as const, text: "sensitive", runId: "live" };
  const saved = { id: "m1", sessionId: "s", sequence: 43, content: "secret", actorUserId: "private",
    runId: "original", commandId: "c1", createdAt: "2026-12-07T12:01:22Z" } as SessionMessage;
  const target = messageTarget("p", "s", message, saved);
  assert.equal(target.run_id, "original");
  assert.equal(target.sequence, 43);
  assert.equal(messageTarget("p", "other", message, saved).run_id, "live");
  const report = feedbackReport(target, "0.5.25", { reportId: "example", created: new Date(), agent: "Windows",
    when: "2026-12-07T12:11:22Z", description: "lost message, token=secret", expected: "retry", consent: false });
  assert.equal(report.statistics_consent, false);
  assert.equal(report.os, "Windows");
  assert.doesNotMatch(JSON.stringify(report), /sensitive|private|secret/);
});

test("catalog keeps producer and viewing session separate and excludes paths", () => {
  const entry = { artifactId: "a", version: 5, producedByRunId: "run1", files: ["secret"], name: "private",
    recordPath: "/user/name/file" } as CatalogEntry;
  const target = outputTarget("project", "session2", entry);
  assert.equal(target.viewing_session_id, "session2");
  assert.equal(target.run_id, "run1");
  assert.equal(target.artifact_version, 5);
  assert.doesNotMatch(JSON.stringify(target), /secret|user|private/);
  assert.equal(outputTarget("p", "s", { ...entry, producedByRunId: "" }).run_id, undefined);
});

test("a failed export can be reported without the backend or its raw error message", () => {
  const target = exportTarget("p", "s", "summary", "diagnostics_deadline", "deadbeef");
  assert.deepEqual(target, { kind: "diagnostics", scope: "summary", project_id: "p", session_id: "s",
    code: "diagnostics_deadline", request_id: "deadbeef" });
  assert.doesNotMatch(JSON.stringify(exportTarget("p", "s", "detailed", "private", "private")), /private/);
});

test("consent is prospective, reversible, scoped to this window and limited to enumerated counts", () => {
  const old = measure("diagnostics");
  old("ok");
  assert.equal(metricsView(), undefined);
  enableMetrics("0.5.25", "Windows private");
  old("ok");
  assert.deepEqual(metricsView()?.snapshot.counts, []);
  const once = measure("diagnostics");
  once("diagnostics_deadline");
  once("ok");
  measure("artifact")("private code", "http_503");
  const pending = measure("chat");
  assert.deepEqual(metricsView()?.snapshot.counts, [
    { stage: "diagnostics", code: "diagnostics_deadline", count: 1 },
    { stage: "artifact", code: "http_503", count: 1 },
  ]);
  assert.doesNotMatch(JSON.stringify(metricsView()), /private/);
  const first = metricsView()?.snapshot.sample_id;
  disableMetrics();
  enableMetrics("bad/path", "Linux");
  pending("ok");
  assert.notEqual(first, metricsView()?.snapshot.sample_id);
  assert.deepEqual(metricsView()?.snapshot.counts, []);
  new ApiClient().clearToken();
  assert.equal(metricsView(), undefined);
});

test("never accept destinations with tokens, plaintext, credentials or unknown paths", () => {
  for (const url of ["", "http://host/v1/counts", "https://user:pass@host/v1/counts",
    "https://host/v1/counts?token=abc", "https://host/other"]) assert.equal(receiver(url), "");
  assert.equal(receiver("https://team.test/v1/counts"), "https://team.test/v1/counts");
  assert.equal(requestStage("https://a.test/api/v1/runs/secret?next=/auth/login", "POST"), undefined);
});

test("a 200 stream that ends early is one failure and does not expose payloads", async () => {
  enableMetrics("1.0.0", "Macintosh");
  try {
    const client = new ApiClient(async () => new Response('data: {"type":"token","text":"secret"}\n\n'));
    await new Promise<void>(resolve => {
      client.streamGlobalChat({} as never, () => {}, () => assert.fail(), () => resolve());
    });
    await client.fetchWithAuth("https://host.test/api/v1/projects/private/catalog?session_id=secret");
    const bad = new ApiClient(async () => { throw Error("secret"); });
    await assert.rejects(bad.fetchWithAuth("https://host.test/api/v1/projects/private/artifacts/a/content"));
    assert.deepEqual(metricsView()?.snapshot.counts, [
      { stage: "chat", code: "stream_closed", count: 1 },
      { stage: "artifact", code: "ok", count: 1 },
      { stage: "artifact", code: "network", count: 1 },
    ]);
    assert.doesNotMatch(JSON.stringify(metricsView()), /secret|private/);
  } finally { disableMetrics(); }
});
