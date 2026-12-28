import test from "node:test";
import assert from "node:assert/strict";
import type { ExecutionEvent } from "./execution-event";
import { matchesMapTarget, parseRunLineage } from "./research-map.ts";
import { projectResearchFlow } from "./research-flow.ts";

function mapOf(events: ExecutionEvent[]) {
  return projectResearchFlow([events], { lang: "zh" }).map;
}

/**
 * 事件形状照抄真实会话 2276bce7 的库内数据：子 run 的 runId 末段是
 * `派发者->节点@d深度`，nodeType 在 run.started 的 payload 里。
 */
const ROOT = "run_f2cb43980cdf40ec893ae7aa75997f0a";

let seq = 0;
function reset() { seq = 0; }

function event(partial: Partial<ExecutionEvent> & { kind: ExecutionEvent["kind"] }): ExecutionEvent {
  seq += 1;
  return {
    schemaVersion: 1,
    id: `ev-${seq}`,
    sequence: seq,
    at: "2026-08-17T10:00:00Z",
    workspaceId: "ws",
    projectId: "proj",
    sessionId: "sess",
    origin: "raw_transcript",
    source: { rawEvent: "run_start", fileRef: "f", byteOffset: 0 },
    visibility: "summary",
    payload: {},
    ...partial,
  };
}

function childStart(dispatcher: string, nodeType: string, depth: number): ExecutionEvent {
  return event({
    kind: "run.started",
    runId: `${ROOT}::${dispatcher}->${nodeType}@d${depth}`,
    parentRunId: ROOT,
    payload: { nodeType, attemptNo: 1, owningRun: false },
  });
}

function childEnd(dispatcher: string, nodeType: string, depth: number, kind: ExecutionEvent["kind"] = "run.completed"): ExecutionEvent {
  return event({
    kind,
    runId: `${ROOT}::${dispatcher}->${nodeType}@d${depth}`,
    parentRunId: ROOT,
    payload: { status: "completed", owningRun: false },
  });
}

test("old and new Analysis visits share one station and keep their run identities", () => {
  reset();
  const old = childStart("_orchestrator", "hypothesis", 1);
  const model = mapOf([
    old,
    childEnd("_orchestrator", "hypothesis", 1),
    childStart("_orchestrator", "analysis", 1),
    childStart("hypothesis", "literature", 2),
  ]);
  assert.deepEqual(model.stations, [{ nodeType: "analysis", visits: 2, running: true }]);
  assert.equal(model.rows[1].callerType, "analysis");
  assert.ok(old.runId?.includes("hypothesis"));
});

test("runId 末段解析出真实血缘（平台 parentRunId 被拍平，回答不了谁派的）", () => {
  assert.deepEqual(
    parseRunLineage(`${ROOT}::analysis->literature@d2`),
    { dispatcher: "analysis", nodeType: "literature" },
  );
  assert.deepEqual(
    parseRunLineage(`${ROOT}::_orchestrator->analysis@d1`),
    { dispatcher: "_orchestrator", nodeType: "analysis" },
  );
  assert.equal(parseRunLineage(ROOT), null);
});

test("真实会话形状：analysis 在跑，literature 是它的卫星 —— 没有幽灵车站", () => {
  reset();
  const model = mapOf([
    event({ kind: "run.started", runId: ROOT, payload: { nodeType: "project_chat", owningRun: true } }),
    childStart("_orchestrator", "analysis", 1),
    childStart("analysis", "literature", 2),
  ]);
  assert.deepEqual(model.stations, [{
    nodeType: "analysis", visits: 1, running: true,
  }]);
  assert.deepEqual(model.edges, []);
  assert.deepEqual(model.rows.at(-1), {
    callerType: "analysis",
    children: [{ nodeType: "literature", count: 1, running: true, hasIssue: false }],
  });
});

test("迭代回路：去程回程分开计数，正在跑的那条转移是 active", () => {
  reset();
  const model = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childEnd("_orchestrator", "analysis", 1),
    childStart("analysis", "experiment", 2),
    childEnd("analysis", "experiment", 2),
    childStart("_orchestrator", "analysis", 3),
    childEnd("_orchestrator", "analysis", 3),
    childStart("analysis", "experiment", 4),
  ]);
  assert.deepEqual(model.stations.map((s) => [s.nodeType, s.visits, s.running]), [
    ["analysis", 2, false],
    ["experiment", 2, true],
  ]);
  assert.deepEqual(model.edges, [
    { from: "analysis", to: "experiment", count: 2, active: true },
    { from: "experiment", to: "analysis", count: 1, active: false },
  ]);
});

test("writing 到访后才出现；postprocess 挂在 writing 旁", () => {
  reset();
  const model = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childEnd("_orchestrator", "analysis", 1),
    childStart("_orchestrator", "writing", 2),
    childStart("writing", "postprocess", 3),
    childEnd("writing", "postprocess", 3),
    childEnd("_orchestrator", "writing", 2),
  ]);
  assert.deepEqual(model.stations.map((s) => s.nodeType), ["analysis", "writing"]);
  assert.deepEqual(model.rows.at(-1), {
    callerType: "writing",
    children: [{ nodeType: "postprocess", count: 1, running: false, hasIssue: false }],
  });
});

test("调度器直接派的服务不因时间相邻错挂到分析节点", () => {
  reset();
  const floating = mapOf([
    childStart("_orchestrator", "literature", 1),
  ]);
  assert.deepEqual(floating.rows.at(-1), {
    callerType: "_orchestrator",
    children: [{ nodeType: "literature", count: 1, running: true, hasIssue: false }],
  });

  reset();
  const attached = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childStart("_orchestrator", "literature", 2),
  ]);
  assert.equal(attached.rows.length, 1);
  assert.equal(attached.rows[0].callerType, "_orchestrator");
  assert.deepEqual(attached.rows[0].children.map(c => c.nodeType), ["analysis", "literature"]);
});

test("同型接续（重试）计入 visits 不算转移；同型多次服务聚合计数", () => {
  reset();
  const model = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childEnd("_orchestrator", "analysis", 1, "run.failed"),
    childStart("_orchestrator", "analysis", 2),
    childStart("analysis", "literature", 3),
    childEnd("analysis", "literature", 3),
    childStart("analysis", "literature", 4),
  ]);
  assert.deepEqual(model.stations, [{
    nodeType: "analysis", visits: 2, running: true,
  }]);
  assert.deepEqual(model.edges, []);
  assert.deepEqual(model.rows.at(-1), {
    callerType: "analysis",
    children: [{ nodeType: "literature", count: 2, running: true, hasIssue: false }],
  });
});

test("未知 node_type 不消失 —— 按卫星渲染（护栏要扫盘，不要写名单）", () => {
  reset();
  const model = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childStart("analysis", "figure_service", 2),
  ]);
  assert.deepEqual(model.rows.at(-1), {
    callerType: "analysis",
    children: [{ nodeType: "figure_service", count: 1, running: true, hasIssue: false }],
  });
});

test("身份解析不出来时退回 payload 的 nodeType，事件乱序也不影响", () => {
  reset();
  const start = event({
    kind: "run.started",
    runId: `${ROOT}::legacy-child`,
    parentRunId: ROOT,
    payload: { nodeType: "experiment", owningRun: false },
  });
  const end = event({
    kind: "run.completed",
    runId: `${ROOT}::legacy-child`,
    parentRunId: ROOT,
    payload: { owningRun: false },
  });
  const model = mapOf([end, start]);
  assert.deepEqual(model.stations.map((s) => [s.nodeType, s.running]), [["experiment", false]]);
});

test("流程图的车站 = 治理型产出节点，observation 不再是小卫星", () => {
  // wangd 2026-08-21：「observation 这种节点也算是生产节点了，为啥在流程图里
  // 是小的呢？」判据在节点自己的 harness.yaml（post_run_flow != none），
  // 这里只钉住前端这份抄件的内容 —— 分叉由
  // tests/test_research_map_stations_match_node_roles.py 扫盘拦住。
  const model = mapOf([
    event({ kind: "run.started", runId: "run_a::_orchestrator->observation@d1",
            parentRunId: "run_a", payload: { nodeType: "observation" } }),
    event({ kind: "run.completed", runId: "run_a::_orchestrator->observation@d1",
            parentRunId: "run_a", payload: { nodeType: "observation" } }),
    event({ kind: "run.started", runId: "run_a::_orchestrator->literature@d1",
            parentRunId: "run_a", payload: { nodeType: "literature" } }),
  ]);
  assert.deepEqual(model.stations.map((s) => s.nodeType), ["observation"]);
  assert.deepEqual(model.rows[0].children.map((s) => s.nodeType), ["observation", "literature"],
    "服务型节点（post_run_flow: none）仍然是卫星");
});

test("同一个 run id 被派第二次 = 第二次到访：车站重新亮起来，visits 也跟着涨", () => {
  // 2026-08-22 现场（会话 41ac6a66 真实事件流）：literature 派了 3 次、data 3
  // 次、analysis 2 次，图上一律 ×1，而且一个亮着的车站都没有。
  //
  // 病根是 `collectChildRuns` 里的 `!runs.has(event.runId)` 守卫 —— 复派的
  // `run.started` 被整个丢掉。上面那条「同型接续」测试用的是 `@d1`/`@d2`
  // 两个**不同的 runId**，所以它绿着，而线上复派用的是同一个 id。
  reset();
  const model = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childEnd("_orchestrator", "analysis", 1),
    childStart("_orchestrator", "observation", 1),
    childEnd("_orchestrator", "observation", 1),
    // ← 同一个 runId（同 depth）第二次开跑
    childStart("_orchestrator", "analysis", 1),
  ]);

  assert.deepEqual(model.stations, [
    { nodeType: "analysis", visits: 2, running: true },
    { nodeType: "observation", visits: 1, running: false },
  ]);
  // 回程那一条是"正在跑的这一次"，要画成流动的。
  assert.deepEqual(model.edges, [
    { from: "analysis", to: "observation", count: 1, active: false },
    { from: "observation", to: "analysis", count: 1, active: true },
  ]);
});

test("复派之后真结束了就熄灭 —— 一次到访的终态关不掉更早的那次", () => {
  // 反向变异：光把守卫删掉、让终态回头去关"第一条"，这条会红。
  reset();
  const model = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childEnd("_orchestrator", "analysis", 1),
    childStart("_orchestrator", "analysis", 1),
    childEnd("_orchestrator", "analysis", 1, "run.failed"),
  ]);
  assert.deepEqual(model.stations, [{
    nodeType: "analysis", visits: 2, running: false,
  }]);
});

test("同一次到访连发两个终态（cancelled + incomplete）不算两次结束", () => {
  // 现场就有：data@d1 一次到访依次发 run.cancelled / run.blocked / run.incomplete。
  reset();
  const model = mapOf([
    childStart("_orchestrator", "analysis", 1),
    childStart("_orchestrator", "observation", 1),
    childEnd("_orchestrator", "observation", 1, "run.cancelled"),
    childEnd("_orchestrator", "observation", 1, "run.incomplete"),
  ]);
  // analysis 那次到访还开着 —— 后面那个 incomplete 不该殃及它。
  assert.equal(model.stations.find((s) => s.nodeType === "analysis")?.running, true);
  assert.equal(model.stations.find((s) => s.nodeType === "observation")?.running, false);
  assert.equal(model.stations.find((s) => s.nodeType === "observation")?.visits, 1);
});

test("modern run identities resolve concurrent parents, nested services, reviews and late dispatch events", () => {
  reset();
  const start = (id: string, nodeType: string, parentRuntimeRunId?: string, parentDispatchId?: string) => event({
    kind: "run.started", runId: ROOT + "::" + id, parentRunId: ROOT,
    payload: { nodeType, runtimeRunId: id, parentRuntimeRunId, parentDispatchId },
  });
  const events = [
    event({kind: "run.started", runId: ROOT, payload: { runtimeRunId: "owner" }}),
    start("a1", "analysis", "owner"),
    start("a2", "analysis", "owner"),
    start("e", "experiment", "a2"),
    start("d", "data", "a1"),
    start("r", "_reviewer", "e"),
    start("c", "_curator", "r"),
    event({kind: "run.completed", runId: ROOT + "::c", parentRunId: ROOT}),
    start("l", "literature", undefined, "match"),
    event({kind: "node.dispatched", runId: ROOT + "::d", parentRunId: ROOT,
      payload: {nodeType: "literature", dispatchId: "match"}}),
    start("other", "data", "unavailable"),
  ];
  const {map, calls, items} = projectResearchFlow([events.toReversed()], {lang: "en"});
  assert.deepEqual(map.rows.map(row => [row.callerType, ...row.children.map(c => c.nodeType)]), [
    ["_orchestrator", "analysis"], ["analysis", "experiment", "data"],
    ["experiment", "_reviewer"], ["_reviewer", "_curator"], ["data", "literature"], [null, "data"],
  ]);
  const [a1, a2, experiment, data, review, curator, lit] = calls;
  assert.equal(experiment.callerStepId, a2.stepId);
  assert.equal(data.callerStepId, a1.stepId);
  assert.equal(lit.callerStepId, data.stepId);
  assert.equal(curator.callerStepId, review.stepId);
  assert.equal(curator.status, "completed");
  assert.deepEqual(a1.services, [{nodeType: "data", count: 1, running: true}]);
  assert.deepEqual(a2.services, []);
  assert.ok(!items.includes(data) && !items.includes(curator));
  assert.deepEqual(calls.filter(c => matchesMapTarget(c, {nodeType: "data", callerType: "analysis"})), [data]);
  assert.equal(calls.filter(c => matchesMapTarget(c, {nodeType: "data"})).length, 2);
});

test("resuming a call keeps its identity, redispatch creates a new visit, interruptions stop live indicators", () => {
  reset();
  const events = [
    event({kind: "run.started", runId: ROOT}),
    childStart("_orchestrator", "analysis", 1),
    childStart("analysis", "literature", 2),
    childEnd("analysis", "literature", 2, "run.incomplete"),
    childStart("analysis", "literature", 2),
    event({kind: "run.resumed", runId: ROOT + "::analysis->literature@d2", parentRunId: ROOT}),
    childEnd("analysis", "literature", 2),
    childStart("analysis", "literature", 2),
  ];
  const model = projectResearchFlow([events], {lang: "zh", interruptedRunIds: new Set([ROOT])});
  assert.deepEqual(model.calls.map(c => c.status), ["interrupted", "completed", "interrupted"]);
  assert.deepEqual(model.map.rows[1].children, [
    {nodeType: "literature", count: 2, running: false, hasIssue: false},
  ]);
  assert.equal(model.map.stations[0].running, false);
  const earlier = projectResearchFlow([events], {lang: "zh", asOf: "2026-08-16T00:00:00Z"});
  assert.equal(earlier.map.rows.length, 0);
});

test("a missing parent in a different turn is never inferred by runtime ID or proximity", () => {
  reset();
  const model = projectResearchFlow([[
    event({kind: "run.started", runId: "a"}),
    event({kind: "run.started", runId: "a::p", parentRunId: "a", payload: {nodeType: "experiment", runtimeRunId: "p"}}),
  ], [
    event({kind: "run.started", runId: "b"}),
    event({kind: "run.started", runId: "b::x", parentRunId: "b", payload: {nodeType: "data", parentRuntimeRunId: "p"}}),
  ]], {lang: "zh"});
  assert.equal(model.calls[1].callerType, null);
  assert.equal(model.calls[1].callerStepId, undefined);
  assert.equal(model.map.rows[0].children[1].nodeType, "data");
});

test("overlapping pages and reused run IDs retain the correct parent round for each service chip", () => {
  reset();
  const first = childStart("_orchestrator", "experiment", 1);
  const data = () => ({
    ...childStart("experiment", "data", 2),
    payload: {nodeType: "data", parentRuntimeRunId: "_orchestrator->experiment@d1"},
  });
  const events = [
    event({kind: "run.started", runId: ROOT}), first, first,
    data(), childEnd("experiment", "data", 2), childEnd("_orchestrator", "experiment", 1),
    childStart("_orchestrator", "experiment", 1), data(),
  ];
  const {calls, map, counts} = projectResearchFlow([events], {lang: "zh"});
  assert.equal(map.stations[0].visits, 2);
  assert.equal(map.rows[1].children[0].count, 2);
  assert.equal(counts.activeSteps, 2);
  const [one, earlier, two, current] = calls;
  assert.equal(earlier.callerStepId, one.stepId);
  assert.equal(current.callerStepId, two.stepId);
  assert.equal(one.services[0].running, false);
  assert.equal(two.services[0].running, true);
  const target = {nodeType: "data", callerType: "experiment", callerStepId: two.stepId};
  assert.deepEqual(calls.filter(c => matchesMapTarget(c, target)), [current]);
});

test("a late parent can be linked, and a failed nested call remains discoverable among issues", () => {
  reset();
  const {calls, map, items} = projectResearchFlow([[
    event({kind: "run.started", runId: ROOT}),
    event({kind: "run.started", runId: ROOT + "::x", parentRunId: ROOT,
      payload: {nodeType: "data", parentRuntimeRunId: "p"}}),
    event({kind: "run.failed", runId: ROOT + "::x", parentRunId: ROOT}),
    event({kind: "run.started", runId: ROOT + "::p", parentRunId: ROOT,
      payload: {nodeType: "analysis", parentRuntimeRunId: "orchestrator__project__session__s"}}),
  ]], {lang: "zh"});
  assert.equal(calls[0].callerStepId, calls[1].stepId);
  assert.equal(map.rows[0].callerType, "analysis");
  assert.equal(map.rows[0].children[0].hasIssue, true);
  assert.equal(map.rows[1].callerType, "_orchestrator");
  assert.ok(items.includes(calls[0]) && calls[0].hasIssue);
});
