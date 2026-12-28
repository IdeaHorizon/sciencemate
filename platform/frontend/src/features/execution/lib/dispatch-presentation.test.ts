import test from "node:test";
import assert from "node:assert/strict";
import type { ExecutionEvent } from "./execution-event.ts";
import { projectRunActivity } from "./run-activity-detail.ts";
import { buildChildTimeline, buildRunTimeline, conversationOnly, saidsAnchoredTo, withoutMessageAnchoredSaids, withoutReplyEcho } from "./run-activity-timeline.ts";
import { timelineDraft } from "../../chat/lib/canonical-run-activity.ts";
import { canonicalDispatchEvent } from "./dispatch-presentation.ts";
import { summarizeChildStep } from "./child-step-summary.ts";
import { mergeCanonicalRunEvents } from "./run-event-reader.ts";
import { LiveEventReconciler } from "./live-event-reconciler.ts";

function event(sequence: number, overrides: Partial<ExecutionEvent> = {}): ExecutionEvent {
  return {
    schemaVersion: 1, id: `e-${sequence}`, sequence, at: "2026-11-13T06:03:15Z",
    workspaceId: "w", projectId: "p", sessionId: "s", runId: "r",
    origin: "app_command", source: {}, visibility: "summary",
    kind: "node.dispatched",
    payload: { nodeType: "experiment", dispatchId: `dispatch-${sequence}`, background: false },
    ...overrides,
  };
}

function child(sequence: number, kind: ExecutionEvent["kind"], payload: ExecutionEvent["payload"]) {
  return event(sequence, { kind, payload, runId: "child", parentRunId: "r" });
}

const blockedExperiment = [
  event(1, { kind: "run.started", payload: { nodeType: "project_chat" } }),
  child(2, "run.started", { nodeType: "experiment", parentDispatchId: "dispatch-4" }),
  event(3, { kind: "tool.started", payload: { toolName: "run_node", arguments: { task: "PRIVATE" } } }),
  event(4),
  child(5, "step.started", { stepId: "s" }),
  child(6, "tool.started", { stepId: "s", toolName: "describe_acquisition_capabilities", toolCallId: "a" }),
  child(7, "tool.completed", { stepId: "s", toolName: "describe_acquisition_capabilities", toolCallId: "a" }),
  child(8, "workspace.changed", { filesChanged: 53, files: [{ path: "lib/__init__.py" }, { path: "lib/override.py" }] }),
  child(9, "tool.started", { stepId: "s", toolName: "fetch_resource", toolCallId: "f" }),
  child(10, "run.blocked", { category: "missing_input", summary: "https://example.org/api?key=PRIVATE: curl: (28) Resolving timed out after 20005 milliseconds" }),
  child(11, "tool.failed", { stepId: "s", toolName: "fetch_resource", toolCallId: "f", errorMessage: "Generic tool failure" }),
  child(12, "step.failed", { stepId: "s", errorCode: "blocked" }),
  child(13, "run.incomplete", { status: "blocked", missingRequiredOutputs: [] }),
];

test("a silent dispatch shows only its card and recorded blocker, even if the child starts before its announcement", () => {
  const activity = projectRunActivity([
    ...blockedExperiment,
    event(14, { kind: "run.started", runId: "child2", parentRunId: "r", payload: { nodeType: "analysis", parentDispatchId: "d2" } }),
    event(15, { kind: "step.started", payload: { origin: "runtime_phase", workKind: "scientific_read", phaseKey: "assessment/old" } }),
    event(16, { payload: { nodeType: "analysis", dispatchId: "d2" } }),
  ], false, "zh");
  const [first, next] = buildRunTimeline(activity, "r");
  assert.ok(first.kind === "said" && first.child && next.kind === "said" && next.child);
  assert.equal(first.said.text, "");
  assert.match(first.child.issue!, /缺少必要输入.*example.org.*域名解析超时/);
  assert.doesNotMatch(first.child.issue!, /PRIVATE|Generic/);
  const summary = summarizeChildStep(first.child, [], activity.workspaceChanges, "zh");
  assert.equal(summary.changedFileCount, 2);
  assert.equal(summary.headline, undefined, "a blocker cannot be summarized by an earlier success");
  assert.equal(next.child.status, "running");
  assert.equal(next.said.text, "");
});

test("only the coordinator’s own words introduce the experiment and explain the next decision", () => {
  const plan = "我先验证原始数据能否复现论文里的关键对照。";
  const handoff = "实验节点没能下载原始数据，域名解析超时。我会让分析节点检查本地记录，确认哪些对照仍能复核。";
  const final = "现有记录缺少对照组，不能验证比较结论。";
  const update = (sequence: number, text: string) => event(sequence, {
    kind: "agent.message", source: { rawEvent: "coordinator_update" },
    payload: { text, nodeType: "_orchestrator", previewOnly: false },
  });
  const events = [
    blockedExperiment[0],
    update(2, plan),
    ...blockedExperiment.slice(1).map(record => ({ ...record, id: `exp-${record.id}`, sequence: record.sequence + 1 })),
    update(15, handoff),
    event(16, { kind: "step.started", payload: { origin: "runtime_phase", workKind: "scientific_read",
      assessmentReason: "blocked_prerequisite", title: "PRIVATE" } }),
    event(17, { payload: { nodeType: "analysis", dispatchId: "d2", text: "PRIVATE" } }),
    event(18, { kind: "run.started", runId: "analysis", parentRunId: "r",
      payload: { nodeType: "analysis", parentDispatchId: "d2" } }),
    event(19, { kind: "agent.message", runId: "analysis", parentRunId: "r",
      payload: { text: "Internal analysis note" } }),
    event(20, { kind: "agent.message", payload: { text: final } }),
  ];
  const live = projectRunActivity(events.slice(0, -1), false, "zh");
  assert.equal(timelineDraft("r", [], plan, ""), plan);
  assert.equal(timelineDraft("r", live.narration, plan + handoff, ""), "");
  assert.equal(timelineDraft("r", live.narration, plan + handoff + "现有", "现有"), "现有");
  assert.equal(timelineDraft("r", live.narration, undefined, "现有"), "现有");
  for (const lang of ["zh", "en"] as const) {
    const activity = projectRunActivity(events, false, lang);
    const timeline = withoutReplyEcho(withoutMessageAnchoredSaids(conversationOnly(
      buildRunTimeline(activity, "r"),
    )), final);
    assert.deepEqual(timeline.map(item => {
      if (item.kind === "narration") return item.narration.text;
      assert.ok(item.kind === "said" && item.child);
      assert.equal(item.said.text, "");
      return [item.child.title, item.child.status];
    }), [plan, ["experiment", "incomplete"], handoff, ["analysis", "running"]]);
  }
});

test("a runtime phase or parallel dispatch is not a message from the coordinator", () => {
  for (const assessmentReason of ["blocked_prerequisite", "study_results", "review_feedback"]) {
    const activity = projectRunActivity([
      event(1, { kind: "step.started", payload: { origin: "runtime_phase", workKind: "scientific_read", assessmentReason, title: "PRIVATE" } }),
      event(2, { payload: { nodeType: "analysis" } }),
      event(3, { payload: { nodeType: "writing", background: true } }),
    ], false, "zh");
    assert.deepEqual(activity.narration, []);
    assert.deepEqual(activity.said.map(item => [item.dispatch?.nodeType, item.text]), [["analysis", ""], ["writing", ""]]);
    assert.doesNotMatch(JSON.stringify(activity.said), /PRIVATE/);
  }
});

test("between nodes only the reported tool status is shown", () => {
  const activity = projectRunActivity([
    ...blockedExperiment,
    event(14, { kind: "tool.completed", payload: { toolName: "run_node", resultStatus: "blocked", resultSummary: "PRIVATE" } }),
  ], false, "zh");
  assert.equal(activity.currentStatus, "节点报告受阻");
  const batch = projectRunActivity([
    event(1, { kind: "tool.started", payload: { toolName: "run_nodes_parallel", arguments: { jobs: ["PRIVATE"] } } }),
    event(2, { kind: "tool.completed", payload: { toolName: "run_nodes_parallel", resultStatus: "success", resultSummary: "PRIVATE" } }),
  ], false, "en");
  assert.equal(batch.currentStatus, "Node report received");
  assert.equal(batch.toolCount, 0);
  assert.doesNotMatch(JSON.stringify(batch), /PRIVATE/);
});

test("resuming a node clears the old blocker and preserves actual outcomes rather than incidental files", () => {
  const resumed = [...blockedExperiment, child(14, "run.started", { nodeType: "experiment" }), child(15, "run.resumed", {})];
  for (const [kind, payload, expected] of [
    ["run.incomplete", { missingRequiredOutputs: ["results.csv"] }, /results.csv/],
    ["run.failed", { taskOutcomeDetail: "Insufficient samples." }, /Insufficient samples/],
    ["run.failed", { failureCategory: "provider_unavailable" }, /model service/],
    ["run.incomplete", {}, /No reason was recorded/],
    ["run.completed", { taskOutcomeDetail: "Baseline reproduced." }, /Baseline reproduced/],
  ] as const) {
    const [step] = projectRunActivity([...resumed, child(16, kind, payload)], false, "en").steps;
    assert.match(step.issue ?? step.summary ?? "", expected);
    if (kind === "run.completed") assert.equal(step.issue, undefined);
  }
});

for (const node of ["experiment", "_reviewer", "_curator", "literature", "writing", "analysis"]) {
  for (const text of ["PRIVATE_TASK\n".repeat(500), 'experiment: {"experiment_spec":"PRIVATE"}',
    "普通格式的内部指令 PRIVATE，不带任何 JSON 或协议标记"]) {
    test(`${node}: old cached dispatch never renders task text (${text.slice(0, 24)})`, () => {
      const original = event(1, {
        kind: "orchestrator.said",
        source: { rawEvent: "node_dispatch_announced" },
        payload: { aboutNodeType: node, text, submissionId: "old-submission" },
      });
      const before = JSON.stringify(original);
      for (const lang of ["zh", "en"] as const) {
        const activity = projectRunActivity([original], false, lang);
        assert.equal(activity.said.length, 1);
        assert.equal(activity.said[0].dispatch?.nodeType, node);
        assert.equal(JSON.stringify(activity).includes("PRIVATE"), false);
        assert.equal(withoutMessageAnchoredSaids(buildRunTimeline(activity, "r")).length, 1);
      }
      assert.equal(JSON.stringify(original), before, "diagnostic record remains untouched");
    });
  }
}

test("historical dispatches without provenance use their declared relationship", () => {
  const activity = projectRunActivity([event(1, {
    kind: "orchestrator.said", payload: { aboutNodeType: "experiment", text: "PRIVATE" },
  })], false, "zh");
  assert.equal(activity.said[0].dispatch?.nodeType, "experiment");
  assert.equal(JSON.stringify(activity).includes("PRIVATE"), false);
});

test("a typed dispatch cannot generate speech or supply injected text", () => {
  const raw = event(1);
  raw.payload.text = "PRIVATE";
  raw.payload.nodeInputs = { experiment_spec: "PRIVATE" };
  assert.equal(projectRunActivity([raw], false, "zh").said[0].text, "");
  assert.equal(projectRunActivity([raw], false, "en").said[0].text, "");
});

test("identical status labels keep separate dispatch identities", () => {
  const activity = projectRunActivity([event(1), event(2)], false, "zh");
  const timeline = buildRunTimeline(activity, "r");
  assert.equal(timeline.length, 2);
  assert.deepEqual(activity.said.map((s) => s.dispatch?.dispatchId), ["dispatch-1", "dispatch-2"]);
});

test("old cache and corrected server history reconcile as one dispatch without leaking text", () => {
  const old = event(1, {
    kind: "orchestrator.said", source: { rawEvent: "node_dispatch_announced" },
    payload: { aboutNodeType: "experiment", text: "PRIVATE", submissionId: "turn-1" },
  });
  const corrected = canonicalDispatchEvent(old);
  assert.notEqual(corrected, old);
  assert.equal(canonicalDispatchEvent(corrected), corrected, "normalization is idempotent");
  const merged = mergeCanonicalRunEvents([old], [corrected], "s", "r");
  assert.equal(merged.length, 1);
  assert.equal(JSON.stringify(merged).includes("PRIVATE"), false);
  const live = new LiveEventReconciler();
  live.accept([old]);
  live.accept([corrected]);
  assert.equal(live.snapshot().events.length, 1);
  assert.equal(JSON.stringify(live.snapshot()).includes("PRIVATE"), false);
  const conflict = { ...corrected, payload: { ...corrected.payload, nodeType: "writing" } };
  assert.throws(() => mergeCanonicalRunEvents(merged, [conflict], "s", "r"), /conflicting/);
  assert.throws(() => live.accept([conflict]), /different canonical event/);
});

test("real replies retain code, JSON, links, and message anchors", () => {
  const text = '查看 [交付](experiments/report.md)，字段 `experiment_spec` 是 {"value": 1}。';
  for (const payload of [
    { text, aboutNodeType: "" },
    { text, aboutNodeType: "experiment" },
    { text, aboutNodeType: "experiment", repliesToMessageId: "message-1" },
  ]) {
    const activity = projectRunActivity([event(1, {
      kind: "orchestrator.said", source: { rawEvent: "interrupt_reply" }, payload,
    })], false, "zh");
    assert.equal(activity.said[0].text, text);
    assert.equal(activity.said[0].dispatch, undefined);
  }
});

test("a child record never speaks as coordinator, during streaming or after replay", () => {
  const common = "已停止。";
  const events = [
    event(1, { kind: "run.started", payload: { nodeType: "project_chat" } }),
    child(2, "run.started", { nodeType: "analysis" }),
    child(3, "step.started", { stepId: "step" }),
    child(4, "agent.message", { text: common }),
    child(5, "orchestrator.said", { text: "CHILD NOTE", repliesToMessageId: "m1" }),
    child(6, "tool.started", { stepId: "step", toolCallId: "t1", toolName: "search_papers",
      arguments: { query: "PRIVATE ARGUMENT" } }),
    event(7, { kind: "agent.message", payload: { nodeType: "analysis", text: "OLD NODE" } }),
    event(8, { kind: "agent.message", visibility: "trace", payload: { text: "TRACE" } }),
    event(9, { kind: "agent.message", source: { rawEvent: "llm_response" }, payload: { text: common } }),
    ...["m1", "m2"].map((messageId, index) => event(10 + index, {
      kind: "orchestrator.said", source: { rawEvent: "interrupt_reply" },
      payload: { repliesToMessageId: messageId, text: common },
    })),
  ];
  const live = projectRunActivity(events.slice(0, 8), false, "zh");
  assert.equal(timelineDraft("r", live.narration, "答复草稿", ""), "答复草稿");
  assert.doesNotMatch(live.steps[0].currentStatus ?? "", /PRIVATE ARGUMENT/);
  assert.match(live.steps[0].tools[0].title, /PRIVATE ARGUMENT/);
  const reconciled = new LiveEventReconciler();
  reconciled.accept(events.slice(0, 8));
  reconciled.accept(events.slice(5));
  for (const history of [reconciled.snapshot().events, events]) {
    const activity = projectRunActivity(history, false, "zh");
    const timeline = buildRunTimeline(activity, "r");
    assert.deepEqual(timeline.flatMap(item => item.kind === "narration" ? [item.narration.id] : []), ["e-9"]);
    assert.deepEqual(timeline.flatMap(item => item.kind === "said" ? [item.said.id] : []), ["e-10", "e-11"]);
    assert.deepEqual(saidsAnchoredTo(activity.said, "m1").replies.map(reply => reply.id), ["e-10"]);
    assert.deepEqual(saidsAnchoredTo(activity.said, "m2").replies.map(reply => reply.id), ["e-11"]);
    const drawer = buildChildTimeline(activity.steps[0], activity.narration);
    assert.deepEqual(drawer.flatMap(item => item.kind === "narration" ? [item.narration.text] : []),
      [common, "CHILD NOTE"]);
  }
});

test("a legacy subagent step sharing the root id cannot swallow the coordinator's reply", () => {
  const activity = projectRunActivity([
    event(1, { kind: "run.started", payload: { nodeType: "_orchestrator" } }),
    event(2, { kind: "step.started", source: { rawEvent: "subagent_call_start" },
      payload: { stepId: "child-step", title: "analysis" } }),
    event(3, { kind: "agent.message", payload: { stepId: "child-step", text: "INTERNAL" } }),
    event(4, { kind: "agent.message", payload: { text: "已停。" } }),
  ], false, "zh");
  assert.deepEqual(buildRunTimeline(activity, "r")
    .flatMap(item => item.kind === "narration" ? [item.narration.text] : []), ["已停。"]);
  assert.deepEqual(buildChildTimeline(activity.steps[0], activity.narration)
    .flatMap(item => item.kind === "narration" ? [item.narration.text] : []), ["INTERNAL"]);
});

test("a repeated short answer must not erase the earlier observation and subsequent correction", () => {
  const activity = projectRunActivity(["已停。", "收到新指示，已重启。", "已停。"].map((text, index) =>
    event(index + 1, { kind: "agent.message", payload: { text } })), false, "zh");
  const visible = withoutReplyEcho(buildRunTimeline(activity, "r"), "已停。");
  assert.deepEqual(visible.map(item => item.sequence), [1, 2]);
});
