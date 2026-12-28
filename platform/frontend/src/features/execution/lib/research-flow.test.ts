import test from "node:test";
import assert from "node:assert/strict";
import type { RecordHead } from "../../../lib/api.ts";
import { nodeDisplayName } from "./display-names.ts";
import type { ExecutionEvent } from "./execution-event.ts";
import { projectResearchFlow } from "./research-flow.ts";

const ROOT = "run_root_001";

let seq = 0;
function reset() {
  seq = 0;
}

function ev(partial: Partial<ExecutionEvent> & { kind: ExecutionEvent["kind"] }): ExecutionEvent {
  seq += 1;
  return {
    schemaVersion: 1,
    id: `ev-${seq}`,
    sequence: seq,
    at: new Date(Date.UTC(2026, 8, 10, 10, seq, 0)).toISOString(),
    workspaceId: "ws",
    projectId: "proj",
    sessionId: "sess",
    origin: "raw_transcript",
    source: { rawEvent: "synthetic", fileRef: "f", byteOffset: seq },
    visibility: "summary",
    payload: {},
    ...partial,
  };
}

function childStart(dispatcher: string, nodeType: string, depth: number): ExecutionEvent {
  return ev({
    kind: "run.started",
    runId: `${ROOT}::${dispatcher}->${nodeType}@d${depth}`,
    parentRunId: ROOT,
    payload: { nodeType, attemptNo: 1, owningRun: false },
  });
}

function childEnd(
  dispatcher: string,
  nodeType: string,
  depth: number,
  kind: ExecutionEvent["kind"] = "run.completed",
  extra: Record<string, unknown> = {},
): ExecutionEvent {
  return ev({
    kind,
    runId: `${ROOT}::${dispatcher}->${nodeType}@d${depth}`,
    parentRunId: ROOT,
    payload: { status: kind === "run.completed" ? "completed" : "incomplete", owningRun: false, ...extra },
  });
}

test("the independent editor stays a writing service in both languages", () => {
  reset();
  const events = [
    ev({ kind: "run.started", runId: ROOT, payload: { nodeType: "project_chat", owningRun: true } }),
    childStart("_orchestrator", "writing", 1),
    childStart("writing", "editor", 2),
  ];
  for (const lang of ["zh", "en"] as const) {
    const flow = projectResearchFlow([events], { records: [], lang });
    assert.equal(nodeDisplayName("editor", lang), lang === "zh" ? "学术编辑" : "Editor");
    assert.equal(flow.calls.find(call => call.nodeType === "editor")?.stage, "writing");
    assert.equal(flow.stages.find(stage => stage.key === "analysis")?.status, "upcoming");
    assert.deepEqual(flow.calls.find(call => call.nodeType === "writing")?.services, [
      { nodeType: "editor", count: 1, running: true },
    ]);
    assert.equal(flow.counts.totalSteps, 1);
  }
});

test("top-level literature kickoff appears as first-class step with intent and clickable artifact", () => {
  reset();
  const events: ExecutionEvent[] = [
    ev({ kind: "run.started", runId: ROOT, payload: { nodeType: "project_chat", owningRun: true } }),
    ev({
      kind: "orchestrator.said",
      runId: ROOT,
      payload: { text: "先派文献调研扫描 NeurIPS / ICLR 近两年 Agentic AI 前沿方向。", aboutNodeType: "literature" },
    }),
    childStart("_orchestrator", "literature", 1),
    ev({
      kind: "artifact.created",
      runId: `${ROOT}::_orchestrator->literature@d1`,
      parentRunId: ROOT,
      payload: { artifactId: "survey_report__frontier", name: "frontier_survey", artifactType: "survey_report" },
    }),
    childEnd("_orchestrator", "literature", 1, "run.completed", {
      taskOutcomeDetail: "梳理了 13 个方向，识别出 3 个高潜空白区。",
    }),
  ];

  const records: RecordHead[] = [
    {
      id: "survey_report__frontier",
      type: "survey_report",
      name: "frontier_survey",
      path: "literature/survey_report__frontier.md",
      version: 2,
      frozen: false,
      frozenVersion: 0,
      frozenAt: "",
      createdAt: "2026-09-10T10:05:00Z",
      producedByNodeType: "literature",
      producedByRunId: `${ROOT}::_orchestrator->literature@d1`,
      metadata: {},
    },
  ];

  const model = projectResearchFlow([events], { records, lang: "zh" });
  assert.equal(model.counts.totalSteps, 1);
  const step = model.items[0];
  assert.equal(step.kind, "step");
  assert.equal(step.nodeType, "literature");
  assert.equal(step.round, 1);
  assert.match(step.intent ?? "", /前沿方向/);
  assert.equal(step.outcome, undefined);
  assert.equal(step.artifacts.length, 1);
  assert.equal(step.artifacts[0].path, "literature/survey_report__frontier.md");
  assert.equal(step.hasIssue, false);
  assert.equal(model.stages[0].status, "done");
});

test("review and decision remain distinct from a later unrelated dispatch", () => {
  reset();
  const exp1Run = `${ROOT}::_orchestrator->experiment@d1`;
  const rev1Run = `${ROOT}::experiment->_reviewer@d2`;

  const events: ExecutionEvent[] = [
    ev({ kind: "run.started", runId: ROOT, payload: { nodeType: "project_chat", owningRun: true } }),
    ev({ kind: "orchestrator.said", runId: ROOT, payload: { text: "先跑第一轮基线实验验证主假说。", aboutNodeType: "experiment" } }),
    childStart("_orchestrator", "experiment", 1),
    // 嵌套服务节点：应折叠成附属服务芯片，不单独占行
    childStart("experiment", "data", 2),
    childEnd("experiment", "data", 2),
    // 普通自愈工具报错：不应污染主问题列表
    ev({ kind: "tool.started", runId: exp1Run, parentRunId: ROOT, payload: { callId: "t1", toolName: "bash" } }),
    ev({ kind: "tool.failed", runId: exp1Run, parentRunId: ROOT, payload: { callId: "t1", toolName: "bash", message: "minor typo" } }),
    ev({ kind: "tool.started", runId: exp1Run, parentRunId: ROOT, payload: { callId: "t2", toolName: "bash" } }),
    ev({ kind: "tool.completed", runId: exp1Run, parentRunId: ROOT, payload: { callId: "t2", toolName: "bash" } }),
    childEnd("_orchestrator", "experiment", 1, "run.completed", { taskOutcomeDetail: "单种子基线跑通，准确率 78.4%。" }),
    childStart("experiment", "_reviewer", 2),
    childEnd("experiment", "_reviewer", 2),
    ev({
      kind: "decision.required",
      runId: ROOT,
      payload: {
        decisionId: "dec-1",
        prompt: "审稿指出缺少 5 种子置信区间，如何处理？",
        reviewFailed: true,
        recommendedChoiceId: "rework",
        choices: [
          { id: "rework", label: "补跑 5 种子实验并算置信区间" },
          { id: "accept", label: "保留单种子结果继续" },
        ],
      },
    }),
    ev({
      kind: "decision.resolved",
      runId: ROOT,
      payload: {
        decisionId: "dec-1",
        selectedChoiceId: "rework",
        note: "顶会必须补齐统计显著性检验",
      },
    }),
    ev({ kind: "orchestrator.said", runId: ROOT, payload: { text: "按决定补跑 5 种子分层实验并计算 95% 置信区间。", aboutNodeType: "experiment" } }),
    childStart("_orchestrator", "experiment", 3),
    childEnd("_orchestrator", "experiment", 3, "run.completed", { taskOutcomeDetail: "5 种子均完成，95% CI 稳定在 79.1±0.6%。" }),
  ];

  const records: RecordHead[] = [
    {
      id: "review_critique__exp1",
      type: "review_critique",
      name: "exp1",
      path: "reviews/exp1.json",
      version: 1,
      frozen: false,
      frozenVersion: 0,
      frozenAt: "",
      createdAt: "2026-09-10T10:12:00Z",
      producedByNodeType: "_reviewer",
      producedByRunId: rev1Run,
      metadata: { verdict: "revise", n_concerns: 1, n_critical_concerns: 1 },
      reviewDetail: {
        verdict: "revise",
        summary: "缺少 5 种子方差评估，单种子结果不足以支撑主结论。",
        recommendedAction: "rework",
        recommendedTargetNode: "experiment",
        nConcerns: 1,
        nCriticalConcerns: 1,
        reviewIncomplete: false,
        topConcerns: [
          { severity: "critical", title: "仅跑了单个随机种子", description: "需补齐 5 种子与置信区间" },
        ],
      },
    },
  ];

  const model = projectResearchFlow([events], { records, lang: "zh" });
  assert.equal(model.counts.totalSteps, 3);
  assert.equal(model.counts.decisions, 1);

  const [step1, review, decision, step2] = model.items;
  assert.equal(step1.kind, "step");
  assert.equal(step1.round, 1);
  assert.equal(step1.review, undefined);
  assert.equal(step1.adjustmentTargetId, undefined);
  assert.equal(review.kind, "step");
  assert.equal(review.review?.tone, "revise");
  assert.match(review.issueSummary ?? "", /5 种子/);

  assert.equal(decision.kind, "decision");
  assert.equal(decision.status, "resolved");
  assert.equal(decision.chosenLabel, "补跑 5 种子实验并算置信区间");
  assert.equal(decision.followedRecommendation, true);
  assert.equal(decision.isAdjustment, true);

  assert.equal(step2.kind, "step");
  assert.equal(step2.round, 2);
  assert.equal(step2.reworkOfStepId, undefined);
  assert.equal(step2.hasIssue, false);
});

test("blocker + user interject + research_state pivot v1→v2 are projected cleanly", () => {
  reset();
  const analysis1Run = `${ROOT}::_orchestrator->analysis@d1`;
  const analysis2Run = `${ROOT}::_orchestrator->analysis@d2`;

  const events: ExecutionEvent[] = [
    ev({ kind: "run.started", runId: ROOT, payload: { nodeType: "project_chat", owningRun: true } }),
    childStart("_orchestrator", "analysis", 1),
    ev({
      kind: "run.blocked",
      runId: analysis1Run,
      parentRunId: ROOT,
      payload: {
        category: "environment",
        summary: "离线沙箱无法直接安装 networkx",
        requestedAction: "改用手写轻量图划分实现",
        evidencePaths: ["logs/pip_error.txt"],
      },
    }),
    childEnd("_orchestrator", "analysis", 1, "run.incomplete"),
    ev({
      kind: "interject.queued",
      runId: ROOT,
      payload: { messageId: "m-steer-1", text: "不用装 networkx，手写单遍 Louvain 反而能精确控制迭代预算。" },
    }),
    ev({
      kind: "orchestrator.said",
      runId: ROOT,
      payload: {
        repliesToMessageId: "m-steer-1",
        text: "收到，改为手写实现并先做独立仪器验证。",
        aboutNodeType: "",
      },
    }),
    childStart("_orchestrator", "analysis", 2),
    childEnd("_orchestrator", "analysis", 2, "run.completed"),
  ];

  const records: RecordHead[] = [
    {
      id: "research_state__research_state",
      type: "research_state",
      name: "research_state",
      path: "plan/research_state.md",
      version: 2,
      frozen: false,
      frozenVersion: 0,
      frozenAt: "",
      createdAt: "2026-09-10T10:15:00Z",
      producedByNodeType: "analysis",
      producedByRunId: analysis2Run,
      metadata: {
        version: 2,
        parent_version: 1,
        verdict: "pivot",
        plan_version: "v2",
        change_reason: "基线假设被推翻，改为手写预算切分方案",
        hypotheses: [
          { id: "H1", status: "refuted", evidence: ["exp1"] },
          { id: "H2", status: "active", evidence: [] },
        ],
        next_steps: ["运行仪器验证脚本"],
        gaps: ["尚未验证大图收敛性"],
      },
      history: [
        {
          version: 1,
          createdAt: "2026-09-10T10:02:00Z",
          path: "plan/research_state.md",
          producedByNodeType: "analysis",
          producedByRunId: analysis1Run,
          metadata: {
            version: 1,
            parent_version: null,
            verdict: "continue",
            change_reason: "",
            hypotheses: [{ id: "H1", status: "active", evidence: [] }],
          },
        },
        {
          version: 2,
          createdAt: "2026-09-10T10:15:00Z",
          path: "plan/research_state.md",
          producedByNodeType: "analysis",
          producedByRunId: analysis2Run,
          metadata: {
            version: 2,
            parent_version: 1,
            verdict: "pivot",
            plan_version: "v2",
            change_reason: "基线假设被推翻，改为手写预算切分方案",
            hypotheses: [
              { id: "H1", status: "refuted", evidence: ["exp1"] },
              { id: "H2", status: "active", evidence: [] },
            ],
          },
        },
      ],
    },
  ];

  const model = projectResearchFlow([events], { records, lang: "zh" });
  assert.ok(model.hypothesisSummary);
  assert.equal(model.hypothesisSummary.version, 2);
  assert.equal(model.hypothesisSummary.refuted, 1);
  assert.equal(model.hypothesisSummary.active, 1);
  assert.equal(model.hypothesisSummary.verdict, "pivot");

  const interject = model.items.find((x) => x.kind === "decision" && x.source === "user_interject");
  assert.ok(interject && interject.kind === "decision");
  assert.equal(interject.isAdjustment, false);
  assert.equal(interject.chosenLabel, "调度器已回复");
  assert.match(interject.rationale ?? "", /手写实现/);

  const verdictNode = model.items.find((x) => x.kind === "decision" && x.source === "research_state_verdict");
  assert.ok(verdictNode && verdictNode.kind === "decision");
  assert.equal(verdictNode.verdict, "pivot");
  assert.equal(verdictNode.hypothesisChanges?.[0].id, "H1");
  assert.equal(verdictNode.hypothesisChanges?.[0].to, "refuted");

  const step1 = model.items.find((x) => x.kind === "step" && x.round === 1);
  assert.ok(step1 && step1.kind === "step");
  assert.equal(step1.status, "blocked");
  assert.match(step1.issueSummary ?? "", /networkx/);
  assert.equal(step1.adjustmentSummary, undefined);
});

test("self-recovered tool failures inside a normal completed step do not flag hasIssue", () => {
  reset();
  const runId = `${ROOT}::_orchestrator->literature@d1`;
  const events: ExecutionEvent[] = [
    ev({ kind: "run.started", runId: ROOT, payload: { nodeType: "project_chat", owningRun: true } }),
    childStart("_orchestrator", "literature", 1),
    ev({ kind: "tool.started", runId, parentRunId: ROOT, payload: { callId: "c1", toolName: "web_fetch" } }),
    ev({ kind: "tool.failed", runId, parentRunId: ROOT, payload: { callId: "c1", toolName: "web_fetch", message: "timeout" } }),
    ev({ kind: "tool.started", runId, parentRunId: ROOT, payload: { callId: "c2", toolName: "web_fetch" } }),
    ev({ kind: "tool.completed", runId, parentRunId: ROOT, payload: { callId: "c2", toolName: "web_fetch" } }),
    childEnd("_orchestrator", "literature", 1, "run.completed"),
  ];

  const model = projectResearchFlow([events], { lang: "zh" });
  const step = model.items[0];
  assert.equal(step.kind, "step");
  assert.equal(step.hasIssue, false);
  assert.equal(model.counts.issuesAndAdjustments, 0);
});

test("deduplicates repeated run.paused prompts, strips markdown/backticks, and surfaces workspaceChanged deliverable chips", () => {
  reset();
  const litRun = `${ROOT}::_orchestrator->literature@d1`;
  const events: ExecutionEvent[] = [
    ev({ kind: "run.started", runId: ROOT, payload: { nodeType: "project_chat", owningRun: true } }),
    ev({
      kind: "orchestrator.said",
      runId: ROOT,
      payload: { text: "先扫描近两年顶会方向，再一起拍板。", aboutNodeType: "literature" },
    }),
    ev({
      kind: "orchestrator.said",
      runId: ROOT,
      payload: { text: "已交给文献调研节点处理。", aboutNodeType: "literature" },
    }),
    childStart("_orchestrator", "literature", 1),
    ev({
      kind: "workspace.changed",
      runId: litRun,
      parentRunId: ROOT,
      payload: {
        tool: "save_artifact",
        filesChanged: 2,
        additions: 458,
        deletions: 0,
        internalOnly: false,
        files: [
          { path: "literature/README.md", additions: 39, deletions: 0, status: "added" },
          { path: "literature/survey_report__frontier_2026.md", additions: 458, deletions: 0, status: "added" },
        ],
      },
    }),
    childEnd("_orchestrator", "literature", 1, "run.completed", {
      taskOutcomeDetail: "``literature/survey_report__frontier_2026.md``\n| File | Role |\n|---|---|\n| a.md | report |\n---\n扫描完成：覆盖 13 个方向。",
    }),
    ev({
      kind: "run.paused",
      runId: ROOT,
      payload: { prompt: "选哪个方向往下做？", header: "研究拍板" },
    }),
    ev({
      kind: "run.paused",
      runId: ROOT,
      payload: { prompt: "选哪个方向往下做？", header: "研究拍板" },
    }),
  ];

  const model = projectResearchFlow([events], { lang: "zh" });
  const decisions = model.items.filter((x) => x.kind === "decision");
  assert.equal(decisions.length, 1, "identical run.paused prompts must be deduplicated");

  const step = model.items[0];
  assert.equal(step.kind, "step");
  assert.equal(step.intent, "先扫描近两年顶会方向，再一起拍板。");
  assert.equal(step.outcome, undefined);
  assert.equal(step.artifacts.length, 2);
  assert.equal(step.artifacts[0].name, "survey_report__frontier_2026.md", "primary report ranks ahead of README.md");
  assert.equal(step.artifacts[0].path, "literature/survey_report__frontier_2026.md");
});

test("a user's correction follows exact deposits through replay, revision and review", () => {
  reset();
  const events = [
    ev({kind: "run.started", runId: ROOT, payload: {nodeType: "project_chat", owningRun: true}}),
    ev({kind: "interject.queued", runId: ROOT, payload: {messageId: "m1", text: "扣掉趋势后呢？"}}),
    ev({kind: "run.started", parentRunId: ROOT, runId: ROOT + "::native-analysis",
        payload: {runtimeRunId: "native-analysis", nodeType: "analysis"}}),
    ev({kind: "run.injected", runId: ROOT, payload: {messageId: "m1", childRunId: "native-analysis"}}),
    ev({kind: "run.completed", parentRunId: ROOT, runId: ROOT + "::native-analysis"}),
    ev({kind: "run.started", parentRunId: ROOT, runId: ROOT + "::native-author",
        payload: {runtimeRunId: "native-author", nodeType: "writing"}}),
    ev({kind: "run.completed", parentRunId: ROOT, runId: ROOT + "::native-author",
        payload: {taskOutcomeDetail: "Now I'll write the complete manuscript body."}}),
    ev({kind: "run.completed", runId: ROOT}),
  ];
  const record = (id: string, type: string, owner: string, run: string, at: string,
                  metadata: Record<string, unknown>): RecordHead => ({
    id, type, name: id, path: id + ".md", version: 1, frozen: false, frozenVersion: 0,
    frozenAt: "", createdAt: at, producedByNodeType: owner, producedByRunId: run, metadata, contentHash: id,
  });
  const experimental = record("answer", "analysis_report", "analysis", "native-analysis", events[4].at, {
    record: "scientific_assessment", finding: "相同基线下，趋势加记忆仅从 0.820 增至 0.824。",
    responds_to_message_id: "m1", author_declared_provisional: true,
  });
  const draft = record("paper", "manuscript", "writing", "native-author", events[6].at, {
    scientific_assignment_responses: [{artifact_id: "answer", version: 1, content_hash: "answer",
      response_status: "located_author_argument", reported_action: "revised"}],
  });
  draft.openablePath = "paper/editions/v1.pdf";
  draft.reviewAtSave = "no_record";
  draft.reviewHistory = [{status: "observations_only", at: events[7].at}];
  const replay = (at: string, paper = draft) => projectResearchFlow([[...events, events[1]]],
    {records: [experimental, paper], asOf: at, lang: "zh"});
  const message = (model: ReturnType<typeof replay>) => model.items.find(item => item.kind === "decision");
  assert.equal(message(replay(events[1].at))?.chosenLabel, "已收到");
  assert.equal(message(replay(events[3].at))?.chosenLabel, "已转交子节点");
  assert.equal(message(replay(events[4].at))?.chosenLabel, "分析意见已提交");
  const working = replay(events[6].at);
  assert.equal(message(working)?.chosenLabel, "作者已修订稿件 v1");
  const analyst = working.items.find(x => x.kind === "step" && x.nodeType === "analysis");
  const writer = working.items.find(x => x.kind === "step" && x.nodeType === "writing");
  assert.ok(analyst?.kind === "step" && writer?.kind === "step");
  assert.equal(analyst.outcome, experimental.metadata.finding);
  assert.equal(analyst.provisional, true);
  assert.equal(writer.reworkOfStepId, analyst.id);
  assert.equal(writer.outcome, undefined);
  assert.equal(writer.reviewStatus, "no_record");
  assert.equal(writer.artifacts[0].path, draft.openablePath);
  const finalWriter = replay(events[7].at).items.find(x => x.kind === "step" && x.nodeType === "writing");
  assert.ok(finalWriter?.kind === "step");
  assert.equal(finalWriter.reviewStatus, "observations_only");
  const pending = {...draft, metadata: {scientific_assignment_responses: [
    {artifact_id: "answer", version: 1, content_hash: "answer", response_status: "unassessed", reported_action: "revised"}]}};
  assert.equal(message(replay(events[7].at, pending))?.chosenLabel, "作者已回应，稿件 v1 的位置待核");
  assert.equal(message(replay(events[7].at, {...draft, metadata: {scientific_assignment_responses:
    [{artifact_id: "answer", version: 1, content_hash: "other", response_status: "located_author_argument",
      reported_action: "revised"}]}}))?.chosenLabel, "分析意见已提交");
});
