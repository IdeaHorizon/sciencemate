import test from "node:test";
import assert from "node:assert/strict";
import { childQuickFiles, cleanNarrationSnippet, summarizeChildStep } from "./child-step-summary.ts";
import { buildChildTimeline } from "./run-activity-timeline.ts";
import type {
  RunActivityNarration,
  RunActivityStep,
  RunActivityTool,
  RunActivityWorkspaceChange,
} from "./run-activity-detail.ts";

const CHILD = "run_root::_orchestrator->analysis@d1";

function tool(sequence: number, title: string, status: RunActivityTool["status"] = "completed"): RunActivityTool {
  return { id: `t${sequence}`, sequence, title, status, retryCount: 0, notices: [] };
}

function narration(sequence: number, turn: number, text: string, runId = CHILD): RunActivityNarration {
  return { id: `n${sequence}`, runId, sequence, turn, text, previewOnly: false };
}

function change(sequence: number, paths: string[], runId = CHILD): RunActivityWorkspaceChange {
  return {
    id: `wc${sequence}`,
    runId,
    sequence,
    tool: "write_file",
    filesChanged: paths.length,
    additions: 10,
    deletions: 0,
    files: paths.map((path) => ({ path, status: "added" })),
    patchTruncated: false,
  };
}

test("cleanNarrationSnippet strips markdown headers, bold, code fences, and table separators", () => {
  const raw = [
    "## 裁决：**稿件数字正确**，审稿人的数值主张不成立",
    "",
    "| 列 | 值 |",
    "|---|---|",
    "| x | 1 |",
  ].join("\n");
  assert.equal(cleanNarrationSnippet(raw), "裁决：稿件数字正确，审稿人的数值主张不成立");
});

test("running child keeps its notes in the drawer and shows only the current action in chat", () => {
  const step: RunActivityStep = {
    id: "step-analysis-1",
    kind: "child",
    sequence: 10,
    runId: CHILD,
    dispatchStart: 10,
    status: "running",
    currentStatus: "正在执行 Python 分析",
    tools: [
      tool(12, "读取稿件", "completed"),
      tool(20, "运行 Python 核验脚本", "running"),
    ],
  };
  const notes = [
    narration(11, 1, "先读取审稿意见与稿件原始数据。"),
    narration(19, 4, "已复现头条数字，现在独立核查代理指标的分位点计算。"),
  ];
  const summary = summarizeChildStep(step, notes, [change(18, ["plan/verify/check_quantiles.py"])], "zh");
  assert.equal(summary.headline, "正在执行 Python 分析");
  assert.equal(summary.hasDetails, true);
  assert.equal(summary.actionCount, 2);
  assert.equal(summary.changedFileCount, 1);
  assert.doesNotMatch(JSON.stringify(summary), /复现头条数字|先读取审稿意见/);
  assert.deepEqual(buildChildTimeline(step, notes).flatMap(item =>
    item.kind === "narration" ? [item.narration] : []), notes);
});

test("the card opens for just a conclusion or a note, including a dispatch without any tools", () => {
  const step: RunActivityStep = {
    id: "review", kind: "child", sequence: 10, runId: CHILD, dispatchStart: 10,
    status: "completed", tools: [],
  };
  const note = narration(12, 3, "只有节点记录。");
  const earlier = narration(8, 3, "上次派发。");
  assert.equal(summarizeChildStep(step, [earlier], [], "zh").hasDetails, false);
  assert.equal(summarizeChildStep(step, [note], [], "zh").hasDetails, true);
  const summary = summarizeChildStep({ ...step, summary: "这里有未经确认的结论。" }, [], [], "zh");
  assert.equal(summary.hasDetails, true);
  assert.equal(summary.headline, undefined);
});

test("completed child keeps conclusions and internal review files out of the collapsed card", () => {
  const step: RunActivityStep = {
    id: "step-review-1",
    kind: "child",
    sequence: 10,
    runId: CHILD,
    dispatchStart: 10,
    status: "completed",
    tools: [tool(15, "保存审稿意见", "completed")],
  };
  const summary = summarizeChildStep(
    step,
    [narration(18, 20, "## 裁决：稿件数字正确，唯一缺陷是归档缺键")],
    [
      change(16, ["reviews/review_critique__review_1796748178-9c117d_dd8b39d2.json"]),
    ],
    "zh",
  );
  assert.equal(summary.headline, undefined);
  assert.equal(summary.hasDetails, true);
  assert.equal(summary.changedFileCount, 0, "内部 review_critique JSON 不计入用户可见交付文件数");
});

test("cleanNarrationSnippet strips stray unmatched code fences and byte-count artifact preambles (52faf45d seq=192)", () => {
  const raw = [
    "```",
    "（40,205 bytes，artifact `survey_report__agentic_ai_frontier_venue_landscape_2026` version 2；同目录另有 `README.md` 交接自述）",
    "",
    "---",
    "",
    "## 报告回答的三个问题（摘要）",
    "",
    "**1) 热点方向**：13 个主题，按饱和度分三档。最热的是 **agentic RL**。",
  ].join("\n");
  assert.equal(
    cleanNarrationSnippet(raw),
    "报告回答的三个问题（摘要） — 1) 热点方向：13 个主题，按饱和度分三档。最热的是 agentic RL。",
  );
});

test("completed child without narration falls back to meaningful deliverable file, ignoring bookkeeping JSON", () => {
  const step: RunActivityStep = {
    id: "step-analysis-2",
    kind: "child",
    sequence: 10,
    runId: CHILD,
    dispatchStart: 10,
    status: "completed",
    tools: [tool(15, "保存报告", "completed")],
  };
  const summary = summarizeChildStep(
    step,
    [],
    [
      change(14, [".research/ledger/records.jsonl"]),
      change(16, ["plan/analysis_report__adjudication.pdf"]),
    ],
    "zh",
  );
  assert.equal(summary.headline, "新建 analysis_report__adjudication.pdf");
  assert.equal(summary.changedFileCount, 1);
});

test("collapsed card prefers working exports without losing versioned paths from the file count", () => {
  const step: RunActivityStep = { id: "writing", kind: "child", sequence: 1, runId: CHILD, status: "completed", tools: [] };
  const paths = [
    "paper/notes.md", "paper/deliveries/version/notes.md",
    "paper/deliveries/version/inputs/figures/source-123.pdf",
    "paper/deliveries/version/draft.pdf", "paper/latex_build/project/main.pdf",
    "paper/deliveries/version/draft-source.zip", "paper/draft.pdf", "paper/draft-source.zip",
  ];
  const summary = summarizeChildStep(step, [], [change(2, paths)], "zh");
  const quick = childQuickFiles(summary.meaningfulFiles, () => true);
  assert.deepEqual(quick.map(file => file.path), ["paper/draft.pdf", "paper/draft-source.zip"]);
  assert.equal(summary.changedFileCount, paths.length);
});

test("skip unavailable names before deduplication and never pad quick links with build inputs", () => {
  const files = [
    { path: "removed/report.md", basename: "report.md", status: "deleted" },
    { path: "plan/report.md", basename: "report.md" },
    { path: "archive/report.md", basename: "report.md" },
    { path: "draft/latex_build/project/main.pdf", basename: "main.pdf" },
    { path: "draft/deliveries/version/inputs/figures/plot.pdf", basename: "plot.pdf" },
  ];
  assert.deepEqual(childQuickFiles(files, status => status !== "deleted"), [files[1]]);
});
