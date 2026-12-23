import test from "node:test";
import assert from "node:assert/strict";
import { projectSessionLiveBanner } from "./session-live-banner.ts";
import { isProgressQuestion, progressAnswer } from "./progress-question.ts";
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

test("surfaces active child node goal, live tool, and progress count while running", () => {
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
    assert.equal(banner.headline, "正在独立复算原始实验数据并核对主表差异。");
    assert.match(banner.progressMeta ?? "", /上次说明在第 3 步 · 1 个操作/);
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
  assert.match(answer, /第二批计算/);
  assert.doesNotMatch(answer, /其他|内部记录/);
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
