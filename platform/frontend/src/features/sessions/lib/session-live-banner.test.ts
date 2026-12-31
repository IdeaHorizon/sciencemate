import test from "node:test";
import assert from "node:assert/strict";
import { projectSessionLiveBanner } from "./session-live-banner.ts";
import { isProgressQuestion, progressAnswer, progressTarget } from "./progress-question.ts";
import type { ExecutionEvent } from "../../execution/lib/execution-event.ts";

function ev(seq: number, kind: string, extra: Partial<ExecutionEvent> = {}): ExecutionEvent {
  return {
    id: `e-${seq}`,
    sequence: seq,
    at: `2026-12-10T01:00:${String(seq).padStart(2, "0")}Z`,
    schemaVersion: 1,
    workspaceId: "w",
    projectId: "p",
    sessionId: "s",
    origin: "raw_transcript",
    source: {},
    visibility: "standard",
    payload: {},
    ...extra,
    kind,
  } as ExecutionEvent;
}

test("returns null when idle and not waiting for input", () => {
  assert.equal(
    projectSessionLiveBanner({ turnRunning: false, waitingPause: null, events: [], lang: "zh" }),
    null,
  );
});

test("the last root event hides stale live status until the run resumes", () => {
  const events = [ev(1, "run.started", { runId: "root" }), ev(2, "run.completed", { runId: "root" })];
  const banner = () => projectSessionLiveBanner({ turnRunning: true, waitingPause: null, events: [...events], lang: "zh" });
  assert.equal(banner(), null);
  events.push(ev(3, "run.resumed", { runId: "root" }));
  assert.equal(banner()?.kind, "running");
});

test("running banner shows the current action and count without a child monologue", () => {
  const childRun = "run_root::_orchestrator->analysis@d1";
  const events: ExecutionEvent[] = [
    ev(1, "run.started", { runId: "run_root", payload: { nodeType: "project_chat", owningRun: true } }),
    ev(2, "run.started", { runId: childRun, parentRunId: "run_root", payload: { nodeType: "analysis" } }),
    ev(3, "step.started", { runId: childRun, parentRunId: "run_root", payload: { stepId: "st-1", title: "analysis" } }),
    ev(4, "agent.message", { runId: childRun, parentRunId: "run_root", payload: { turn: 3, text: "正在独立复算原始实验数据并核对主表差异。" } }),
    ev(5, "tool.started", { runId: childRun, parentRunId: "run_root", payload: { stepId: "st-1", toolCallId: "t1", toolName: "execute_python", arguments: { code: "print(1)" } } }),
  ];
  const banner = projectSessionLiveBanner({ turnRunning: true, waitingPause: null, events, lang: "zh" });
  assert.equal(banner?.kind, "running");
  if (banner?.kind === "running") {
    assert.equal(banner.nodeLabel, "分析");
    assert.equal(banner.headline, "正在计算");
    assert.equal(banner.progressMeta, "1 个操作");
    assert.equal(banner.targetNode?.nodeType, "analysis");
  }
});

test("surfaces waiting decision banner with question and header badge", () => {
  const banner = projectSessionLiveBanner({
    turnRunning: false,
    waitingPause: {
      kind: "human_input",
      question: "你想往哪个方向做？",
      header: "选题方向",
      options: [],
    },
    events: [],
    lang: "zh",
  });
  assert.equal(banner?.kind, "waiting");
  if (banner?.kind === "waiting") {
    assert.equal(banner.badge, "等你回复");
    assert.equal(banner.headline, "你想往哪个方向做？");
    assert.equal(banner.fromNode, "选题方向");
  }
});


test("status questions do not consume a mixed instruction or an explicit queue request", () => {
  for (const text of ["仿真现在执行到哪一步了？最近一次进展是什么？", "进度如何？", "Status?", "/progress"]) {
    assert.equal(isProgressQuestion(text), true, text);
  }
  for (const text of ["", "更新进度表", "进度如何？把文件发给我", "跑完再报告进展", "stop", "Status? Resume now."]) {
    assert.equal(isProgressQuestion(text), false, text);
  }
});

test("only the active run's confirmed events inform an in-flight progress answer", () => {
  const id = "run_root::_orchestrator->experiment@d1";
  const events = [
    ev(1, "run.started", { visibility: "summary", runId: "run_root", payload: { nodeType: "project_chat", owningRun: true } }),
    ev(2, "run.started", { visibility: "summary", runId: id, parentRunId: "run_root", payload: { nodeType: "experiment" } }),
    ev(3, "step.started", { runId: id, parentRunId: "run_root", payload: { stepId: "one", title: "experiment" } }),
    ev(4, "agent.message", { runId: id, parentRunId: "run_root", payload: { turn: 3, text: "仿真已完成第二批计算，正在核对结果。" } }),
    ev(5, "agent.message", { runId: "other", payload: { text: "其他任务" } }),
    ev(6, "agent.message", { sessionId: "different", runId: id, payload: { text: "其他会话" } }),
    ev(7, "agent.message", { runId: id, parentRunId: "run_root", visibility: "trace", payload: { text: "内部记录" } }),
  ];
  const answer = progressAnswer(events, "s", "run_root", "zh");
  assert.match(answer, /最近记录于/);
  assert.match(answer, /实验.*正在准备下一步/);
  assert.doesNotMatch(answer, /第二批计算|其他|内部记录/);
  assert.match(progressAnswer(events, "s", "next", "zh"), /还没有可确认/);
});

test("progress uses spoken summary updates, including their original timestamp", () => {
  const events = [
    ev(1, "run.started", { visibility: "summary", runId: "run_root" }),
    ev(2, "orchestrator.said", { visibility: "summary", runId: "run_root", payload: { text: "已完成首批仿真，正在检查结果。" } }),
    ev(3, "usage.updated", { visibility: "summary", runId: "run_root" }),
  ];
  assert.match(progressAnswer(events, "s", "run_root", "zh"), /最近记录于.*首批仿真/);
  assert.match(progressAnswer(events.slice(0, 1), "s", "run_root", "zh"), /还没有可确认/);
});

test("progress never quotes a nested or historical dispatch and keeps coordinator updates separate from the active child", () => {
  const child = { runId: "root::_orchestrator->analysis@d1", parentRunId: "root" };
  const events = [
    ev(1, "run.started", { runId: "root", payload: { owningRun: true } }),
    ev(2, "run.started", { ...child, payload: { nodeType: "analysis" } }),
    ev(3, "step.started", { ...child, payload: { stepId: "analysis" } }),
  ];
  const answer = (event: ExecutionEvent) => progressAnswer([...events, event], "s", "root", "zh");
  for (const run of [{ runId: "root" }, child]) {
    const dispatch = ev(4, "orchestrator.said", {
      ...run, source: { rawEvent: "node_dispatch_announced" },
      payload: { aboutNodeType: "literature", text: "INTERNAL" },
    });
    assert.doesNotMatch(answer(dispatch), /INTERNAL/);
  }
  const update = ev(5, "agent.message", {
    runId: "root", source: { rawEvent: "coordinator_update" }, payload: { text: "第二组没有启动。" },
  });
  assert.match(answer(update), /最近记录于.*第二组没有启动/);
  assert.doesNotMatch(answer(update), /分析/);
});

test("progress respects child termination and notes from legacy steps sharing the root run ID", () => {
  const root = { runId: "root" };
  const substep = {
    ...root, source: { rawEvent: "subagent_call_start" },
    payload: { stepId: "shared", title: "analysis" },
  };
  const events = [
    ev(1, "run.started", root),
    ev(2, "step.started", substep),
    ev(3, "agent.message", { ...root, payload: { stepId: "shared", text: "PRIVATE" } }),
  ];
  assert.doesNotMatch(progressAnswer(events, "s", "root", "zh"), /PRIVATE/);
  const child = { runId: "root::_orchestrator->analysis@d1", parentRunId: "root" };
  const current = [
    ev(1, "run.started", root),
    ev(2, "run.started", { ...child, payload: { nodeType: "analysis" } }),
    ev(3, "step.started", { ...child, payload: { stepId: "analysis" } }),
    ev(4, "tool.started", { ...child, payload: { stepId: "analysis", toolName: "execute_python",
      toolCallId: "t1" } }),
  ];
  assert.match(progressAnswer(current, "s", "root", "zh"), /正在计算/);
  assert.doesNotMatch(progressAnswer([...current, ev(5, "run.failed", child)], "s", "root", "zh"), /正在计算/);
});

test("typed progress uses a durable dialogue target without retargeting other submissions", () => {
  const steer = { mode: "steer", run_id: "active" } as const;
  const live = { liveRunId: "active", answering: false, stopping: false, hasFiles: false };
  assert.deepEqual(progressTarget(steer, "进度如何？", live), { mode: "progress", run_id: "active" });
  assert.equal(progressTarget(steer, "进度如何？把文件发给我", live), steer);
  for (const key of ["answering", "stopping", "hasFiles"] as const) {
    assert.equal(progressTarget(steer, "/progress", { ...live, [key]: true }), steer);
  }
  assert.equal(progressTarget(steer, "Status?", { ...live, liveRunId: "new" }), steer);
  for (const mode of ["next", "after_stop", "continue"] as const) {
    const target = { mode, run_id: "active" };
    assert.equal(progressTarget(target, "Status?", live), target);
  }
});
