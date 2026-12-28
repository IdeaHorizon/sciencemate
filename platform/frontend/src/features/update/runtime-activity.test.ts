import assert from "node:assert/strict";
import test from "node:test";
import { ApiClient } from "../../lib/api.ts";
import { readRuntimeActivity } from "./runtime-activity.ts";

test("busy settings read only the selected runtime and link each active session once", async () => {
  const requests: string[] = [];
  const client = new ApiClient(async (input, init) => {
    const path = String(input);
    const headers = new Headers(init?.headers);
    assert.equal(headers.get("X-Remote-Server"), "remote:lab");
    assert.equal(headers.has("X-Project"), false);
    assert.equal(init?.method ?? "GET", "GET");
    requests.push(path);
    if (path.endsWith("/projects/")) return Response.json([
      { id: "p", name: "Remote study" }, { id: "unavailable" },
    ]);
    if (path.includes("/runs?")) return Response.json({ items: [{ id: "old" }] });
    if (path.includes("/unavailable/")) return Response.json({}, { status: 503 });
    assert.match(path, /\/projects\/p\/sessions\?includeArchived=true&view=navigation/);
    const session = (id: string, phase: string, projectId = "p") => ({
      id, projectId, title: id, executionView: { phase, runId: "run-" + id, canStop: id === "active" },
    });
    return Response.json({ items: [
      session("active", "alive"), session("done", "ended"), session("unrelated", "alive", "other"),
      { ...session("review", "alive"), executionView: {
        phase: "alive", runId: "review", waitingOn: { kind: "human" }, label: "等待你回答",
      } },
    ] });
  });
  client.askingAbout({ project: "another-home" });
  const activity = await readRuntimeActivity(client, "remote:lab", "zh", new AbortController().signal);
  assert.equal(requests.length, 4);
  assert.equal(activity.partial, true);
  assert.equal(activity.hasLostTurn, true);
  assert.deepEqual(activity.active.map(({ project, session }) => [
    project, session.id, session.execution.canStop, session.execution.waitingOn?.kind,
  ]), [
    ["Remote study", "active", true, undefined],
    ["Remote study", "review", false, "human"],
  ]);
});

test("a lost turn is not presented as a running task even with a legacy session list", async () => {
  const client = new ApiClient(async input => {
    const path = String(input);
    if (path.endsWith("/projects/")) return Response.json([{ id: "p", name: "Study" }]);
    if (path.includes("/runs?")) return Response.json({}, { status: 404 });
    return Response.json([{ id: "s", projectId: "p", executionView: { phase: "interrupted", runId: "lost" } }]);
  });
  const activity = await readRuntimeActivity(client, "remote:lab", "zh", new AbortController().signal);
  assert.deepEqual(activity, { active: [], hasLostTurn: true, partial: false });
});
