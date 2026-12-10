import test from "node:test";
import assert from "node:assert/strict";
import { projectSessionLiveBanner } from "./session-live-banner.ts";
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
    assert.match(banner.progressMeta ?? "", /第 3 步/);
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
