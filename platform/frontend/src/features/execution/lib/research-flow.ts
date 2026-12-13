import type {
  RecordHead,
  RecordHistoryEntry,
  RecordReviewDetail,
} from "../../../lib/api.ts";
import { say, type Language } from "../../../shared/i18n/language.ts";
import { canonicalNodeType } from "../../../shared/node-type.ts";
import {
  hypothesisStatusLabel,
  parseResearchState,
  researchStateHead,
  verdictLabel,
  verdictTone,
  type BadgeTone,
} from "../../research-state/lib/research-state.ts";
import { nodeDisplayName } from "./display-names.ts";
import type { ExecutionEvent } from "./execution-event.ts";
import { parseRunLineage } from "./research-map.ts";
import { belongsToRun, sameRun } from "./run-scope.ts";
import {
  projectRunActivity,
  type RunActivityDetail,
  type RunActivityStep,
} from "./run-activity-detail.ts";

/**
 * 因果研究流程图投影（Research Flow & Decision Graph）。
 *
 * 与旧的横向圆环统计图（research-map.ts）不同，这里不把多次访问压扁成 `×3`，
 * 而是把「完整研究流程、现状、目前在做什么、做了什么决策、遇到什么问题及如何调整」
 * 按真实因果时间线投影成竖向结构化脉络，直接服务于右栏「研究进程」。
 *
 * 单一真相源：
 * - 执行事件流（perRunEvents，与对话流和检查器共用同一批 React Query 缓存）
 * - 账本记录与版本历史（/repository/records?includeHistory=true）
 */

export type FlowStageKey = "scoping" | "analysis" | "verification" | "writing";
export type FlowStageStatus = "done" | "active" | "blocked" | "upcoming";

export interface FlowStageSummary {
  key: FlowStageKey;
  label: string;
  status: FlowStageStatus;
  visitCount: number;
}

export interface FlowLiveFocus {
  status: "running" | "waiting" | "blocked" | "parked" | "completed" | "interrupted" | "idle";
  headline: string;
  detail: string;
  activeNodeType?: string;
  activeStepId?: string;
  decisionId?: string;
}

export interface FlowHypothesisSummary {
  version: number;
  parentVersion: number | null;
  verdict: string;
  verdictLabel: string;
  verdictTone: BadgeTone;
  changeReason: string;
  planVersion: string;
  total: number;
  resolved: number;
  supported: number;
  refuted: number;
  inconclusive: number;
  active: number;
  hypotheses: readonly {
    id: string;
    status: string;
    statusLabel: string;
    evidenceCount: number;
    note?: string;
  }[];
  gaps: readonly string[];
  nextSteps: readonly string[];
}

export interface FlowArtifactChip {
  id: string;
  name: string;
  type: string;
  path?: string;
  version?: number;
  frozen?: boolean;
}

export interface FlowServiceUsage {
  nodeType: string;
  count: number;
  running: boolean;
}

export interface FlowReviewOutcome {
  incomplete: boolean;
  verdict: string;
  verdictLabel: string;
  tone: "pass" | "revise" | "block" | "neutral";
  summary: string;
  recommendedAction?: string;
  recommendedTargetNode?: string;
  nConcerns: number;
  nCriticalConcerns: number;
  topConcerns: readonly {
    severity: string;
    title: string;
    description?: string;
  }[];
  artifactPath?: string;
}

export interface FlowBlockerInfo {
  category: string;
  summary: string;
  requestedAction?: string;
  evidencePaths: readonly string[];
}

export type FlowStepStatus =
  | "running"
  | "completed"
  | "failed"
  | "blocked"
  | "incomplete"
  | "cancelled"
  | "interrupted";

export interface FlowStepItem {
  kind: "step";
  id: string;
  sequence: number;
  at?: string;
  runId?: string;
  stepId: string;
  nodeType: string;
  round: number;
  stage: FlowStageKey;
  status: FlowStepStatus;
  reviewingNow?: boolean;
  intent?: string;
  outcome?: string;
  provisional?: boolean;
  reviewStatus?: string;
  evidencePaths?: string[];
  changedFigureFiles?: string[];
  issueSummary?: string;
  adjustmentSummary?: string;
  adjustmentTargetId?: string;
  reworkOfStepId?: string;
  reworkLabel?: string;
  actionCount: number;
  services: FlowServiceUsage[];
  artifacts: FlowArtifactChip[];
  blocker?: FlowBlockerInfo;
  review?: FlowReviewOutcome;
  hasIssue: boolean;
  /** 供点击按需展开底层工具轨迹，不污染主卡片。 */
  step: RunActivityStep;
  activity: RunActivityDetail;
}

export interface FlowDecisionItem {
  kind: "decision";
  id: string;
  sequence: number;
  at?: string;
  source: "human_decision" | "user_interject" | "research_state_verdict";
  status: "pending" | "resolved" | "received";
  title: string;
  question: string;
  chosenLabel?: string;
  recommendedLabel?: string;
  followedRecommendation?: boolean;
  rationale?: string;
  verdict?: string;
  verdictTone?: BadgeTone;
  hypothesisChanges?: readonly { id: string; from?: string; to: string; toLabel: string }[];
  isAdjustment: boolean;
}

export type FlowTimelineItem = FlowStepItem | FlowDecisionItem;

export interface ResearchFlowModel {
  stages: FlowStageSummary[];
  liveFocus: FlowLiveFocus;
  hypothesisSummary: FlowHypothesisSummary | null;
  items: FlowTimelineItem[];
  counts: {
    totalSteps: number;
    decisions: number;
    issuesAndAdjustments: number;
    activeSteps: number;
  };
}

const PRODUCING_STATIONS = new Set([
  "analysis",
  "observation",
  "experiment",
  "derivation",
  "writing",
]);

const INTERNAL_ARTIFACT_TYPES = new Set([
  "latex_build_receipt",
  "writing_asset_receipt",
  "writing_validation_report",
  "project_material_scope",
  "review_critique",
  "research_state",
]);

function stageForNode(nodeType: string): FlowStageKey {
  const canonical = canonicalNodeType(nodeType);
  if (canonical === "literature" || canonical === "data") return "scoping";
  if (canonical === "analysis") return "analysis";
  if (canonical === "_reviewer" || canonical === "experiment" || canonical === "observation" || canonical === "derivation" || canonical === "postprocess") {
    return "verification";
  }
  if (canonical === "writing") return "writing";
  return "analysis";
}

function stageLabel(key: FlowStageKey, lang: Language): string {
  switch (key) {
    case "scoping":
      return say({ zh: "调研准备", en: "Scoping" }, lang);
    case "analysis":
      return say({ zh: "分析规划", en: "Analysis" }, lang);
    case "verification":
      return say({ zh: "实验验证", en: "Verification" }, lang);
    case "writing":
      return say({ zh: "论文写作", en: "Writing" }, lang);
  }
}

const SYNTHETIC_DISPATCH_PATTERNS = [
  /^已交给.+?(?:节点)?处理[。.]?$/,
  /^已派发.+?节点[。.]?$/,
  /^Dispatched to .+?\.?$/i,
  /^Handed off to .+?\.?$/i,
];

function isSyntheticDispatchEcho(text: string): boolean {
  const trimmed = text.trim();
  return SYNTHETIC_DISPATCH_PATTERNS.some((re) => re.test(trimmed));
}

function compactText(raw: string | undefined | null, maxLen = 170): string | undefined {
  if (!raw) return undefined;
  // 逐行清理：去掉代码块、分隔线、Markdown 表格行与标题井号，保留自然语言摘要。
  const withoutFences = raw.replace(/```[\s\S]*?```/g, " ");
  const lines = withoutFences
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => {
      if (!line) return false;
      if (/^[-*_]{3,}$/.test(line)) return false;
      if (/^\|?\s*:?-{2,}:?\s*\|/.test(line)) return false;
      // 跳过纯 Markdown 表格行（至少包含两个竖线）
      if (line.startsWith("|") && line.split("|").length >= 3) return false;
      return true;
    })
    .map((line) =>
      line
        .replace(/^#{1,6}\s+/, "")
        .replace(/^[-*+]\s+/, "")
        .replace(/\*\*(.+?)\*\*/g, "$1")
        .replace(/__([^_]+)__/g, "$1")
        .replace(/`+/g, ""),
    );

  const cleaned = lines
    .join(" ")
    .replace(/\s+[-—]{3,}\s+/g, " · ")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) return undefined;
  if (cleaned.length <= maxLen) return cleaned;
  // 尽量在句号或分号处截断，避免半句话。
  const slice = cleaned.slice(0, maxLen);
  const stop = Math.max(slice.lastIndexOf("。"), slice.lastIndexOf(". "), slice.lastIndexOf("；"), slice.lastIndexOf("; "));
  if (stop > maxLen * 0.45) return slice.slice(0, stop + 1).trim();
  return `${slice.trim()}…`;
}

function artifactFileName(path: string): string {
  const clean = path.replace(/\/+$/, "");
  const idx = clean.lastIndexOf("/");
  return idx >= 0 ? clean.slice(idx + 1) : clean;
}

function isDeliverableWorkspacePath(path: string): boolean {
  if (!path || path.startsWith(".research/") || path.includes("/.research/")) return false;
  return /\.(md|pdf|tex|png|svg|jpg|jpeg|csv|tsv|json|html|ipynb)$/i.test(path);
}

function reviewToneFromVerdict(verdict: string): FlowReviewOutcome["tone"] {
  const v = verdict.toLowerCase();
  if (v.includes("block") || v.includes("reject") || v === "abort") return "block";
  if (
    v === "major_concerns"
    || v.includes("concern")
    || v.includes("revise")
    || v.includes("rework")
    || v.includes("revision")
    || v === "iterate"
    || v === "pivot"
  ) {
    return "revise";
  }
  return ["pass", "approve", "ready_to_write"].includes(v) ? "pass" : "neutral";
}

function reviewVerdictLabel(verdict: string, lang: Language): string {
  const v = verdict.toLowerCase();
  if (v === "approve" || v === "pass" || v === "ready_to_write") return say({ zh: "审稿通过", en: "Approved" }, lang);
  if (v === "approve_with_revisions") return say({ zh: "小修后通过", en: "Approve w/ revisions" }, lang);
  if (v === "major_concerns") return say({ zh: "审稿重大意见", en: "Major concerns" }, lang);
  if (v === "iterate") return say({ zh: "建议迭代", en: "Iterate" }, lang);
  if (v === "pivot") return say({ zh: "建议转向", en: "Pivot" }, lang);
  if (v.includes("revise") || v.includes("rework")) return say({ zh: "需修订返工", en: "Revisions needed" }, lang);
  if (v.includes("block") || v.includes("reject") || v === "abort") return say({ zh: "审稿拦截", en: "Blocked by review" }, lang);
  return verdict || say({ zh: "审稿完成", en: "Reviewed" }, lang);
}

function blockerCategoryLabel(category: string, lang: Language): string {
  const map: Record<string, { zh: string; en: string }> = {
    environment: { zh: "环境受限", en: "Environment" },
    permission: { zh: "权限受限", en: "Permission" },
    data: { zh: "数据缺失", en: "Data issue" },
    compute: { zh: "算力受限", en: "Compute limit" },
    network: { zh: "网络受限", en: "Network limit" },
    upstream: { zh: "上游缺口", en: "Upstream gap" },
    external_wait: { zh: "等待外部作业", en: "External wait" },
  };
  const hit = map[category.toLowerCase()];
  return hit ? say(hit, lang) : category;
}

function toReviewOutcome(detail: RecordReviewDetail, artifactPath: string | undefined, lang: Language): FlowReviewOutcome {
  return {
    verdict: detail.verdict,
    incomplete: detail.reviewIncomplete,
    verdictLabel: detail.reviewIncomplete ? say({ zh: "部分审读", en: "Partial review" }, lang) : reviewVerdictLabel(detail.verdict, lang),
    tone: detail.reviewIncomplete ? "neutral" : reviewToneFromVerdict(detail.verdict),
    summary: compactText(detail.summary, 240) ?? "",
    recommendedAction: detail.recommendedAction || undefined,
    recommendedTargetNode: detail.recommendedTargetNode || undefined,
    nConcerns: detail.nConcerns,
    nCriticalConcerns: detail.nCriticalConcerns,
    topConcerns: detail.topConcerns.map((c) => ({
      severity: c.severity,
      title: compactText(c.title, 120) ?? c.title,
      description: compactText(c.description, 180),
    })),
    artifactPath,
  };
}

function mapStepStatus(
  step: RunActivityStep,
  hasBlocker: boolean,
  isFailed: boolean,
  isIncomplete: boolean,
  isCancelled: boolean,
): FlowStepStatus {
  if (step.status === "running") return "running";
  if (hasBlocker) return "blocked";
  if (step.status === "interrupted") return "interrupted";
  if (isCancelled) return "cancelled";
  if (step.status === "failed" || isFailed) return "failed";
  if (step.status === "incomplete" || isIncomplete) return "incomplete";
  return "completed";
}

function choiceLabelById(choices: unknown, choiceId: string | undefined): string | undefined {
  if (!choiceId) return undefined;
  if (Array.isArray(choices)) {
    for (const item of choices) {
      if (!item || typeof item !== "object") continue;
      const obj = item as Record<string, unknown>;
      const id = typeof obj.id === "string" ? obj.id : typeof obj.action === "string" ? obj.action : "";
      if (id === choiceId) {
        const label = typeof obj.label === "string" ? obj.label : typeof obj.title === "string" ? obj.title : "";
        if (label) return label;
      }
    }
  }
  return choiceId;
}

function isAdjustmentChoice(choiceId: string | undefined, label: string | undefined, followedRec: boolean | undefined): boolean {
  const text = [choiceId, label].filter(Boolean).join(" ").toLowerCase();
  if (/rework|revise|pivot|retry|redo|reject|abort|stop|override|edit|manual|返工|修订|调整|重写|补|换|放弃/.test(text)) {
    return true;
  }
  if (followedRec === false) return true;
  return false;
}

function buildHypothesisSummary(records: readonly RecordHead[], lang: Language): FlowHypothesisSummary | null {
  const head = researchStateHead(records);
  if (!head) return null;
  const parsed = parseResearchState(head.metadata);
  if (!parsed) return null;

  let supported = 0;
  let refuted = 0;
  let inconclusive = 0;
  let active = 0;
  for (const h of parsed.hypotheses) {
    if (h.status === "supported") supported += 1;
    else if (h.status === "refuted") refuted += 1;
    else if (h.status === "inconclusive") inconclusive += 1;
    else if (h.status === "active") active += 1;
  }
  const total = parsed.hypotheses.length;
  const resolved = total - active;

  return {
    version: parsed.version,
    parentVersion: parsed.parentVersion,
    verdict: parsed.verdict,
    verdictLabel: parsed.verdict ? verdictLabel(parsed.verdict, lang) : "—",
    verdictTone: verdictTone(parsed.verdict),
    changeReason: parsed.changeReason,
    planVersion: parsed.planVersion,
    total,
    resolved,
    supported,
    refuted,
    inconclusive,
    active,
    hypotheses: parsed.hypotheses.map((h) => ({
      id: h.id,
      status: h.status,
      statusLabel: hypothesisStatusLabel(h.status, lang),
      evidenceCount: h.evidence.length,
      note: h.note,
    })),
    gaps: parsed.gaps,
    nextSteps: parsed.nextSteps,
  };
}

function buildStateHistoryDecisions(
  records: readonly RecordHead[],
  allEvents: readonly ExecutionEvent[],
  lang: Language,
): FlowDecisionItem[] {
  const head = researchStateHead(records);
  if (!head?.history || head.history.length === 0) return [];

  const result: FlowDecisionItem[] = [];
  let prevMap = new Map<string, string>();
  const maxSeq = allEvents.length > 0 ? allEvents[allEvents.length - 1].sequence : 0;

  for (let i = 0; i < head.history.length; i += 1) {
    const entry: RecordHistoryEntry = head.history[i];
    const parsed = parseResearchState(entry.metadata);
    if (!parsed) continue;

    const changes: { id: string; from?: string; to: string; toLabel: string }[] = [];
    for (const h of parsed.hypotheses) {
      const prev = prevMap.get(h.id);
      if (prev && prev !== h.status) {
        changes.push({
          id: h.id,
          from: prev,
          to: h.status,
          toLabel: hypothesisStatusLabel(h.status, lang),
        });
      } else if (!prev && i > 0) {
        changes.push({
          id: h.id,
          to: h.status,
          toLabel: hypothesisStatusLabel(h.status, lang),
        });
      }
    }
    prevMap = new Map(parsed.hypotheses.map((h) => [h.id, h.status]));

    const isFirst = i === 0;
    const isPivotOrTerminal = parsed.verdict === "pivot" || parsed.verdict === "abort" || parsed.verdict === "ready_candidate";
    if (isFirst && !parsed.changeReason && !isPivotOrTerminal) {
      // 首版空白初始化不单独占一个决策节点，避免噪音。
      continue;
    }

    // 定位到产生该版本的 run 的时间序，使它插在真实因果位置上。
    let seq = maxSeq + i + 1;
    if (entry.producedByRunId) {
      const matchingEnd = [...allEvents]
        .reverse()
        .find((ev) => belongsToRun(ev, entry.producedByRunId) && ev.kind.startsWith("run."));
      if (matchingEnd) {
        seq = matchingEnd.sequence + 0.4;
      }
    } else if (entry.createdAt) {
      const targetTime = Date.parse(entry.createdAt);
      if (!Number.isNaN(targetTime)) {
        const before = allEvents.filter((ev) => Date.parse(ev.at) <= targetTime).at(-1);
        if (before) seq = before.sequence + 0.4;
      }
    }

    const vLabel = verdictLabel(parsed.verdict, lang);
    const hasRefuted = changes.some((c) => c.to === "refuted" || c.to === "inconclusive");
    const isAdjustment = parsed.verdict === "pivot" || parsed.verdict === "abort" || hasRefuted;

    result.push({
      kind: "decision",
      id: `rs-verdict-v${parsed.version}`,
      sequence: seq,
      at: entry.createdAt || undefined,
      source: "research_state_verdict",
      status: "resolved",
      title: say(
        { zh: "研究裁决 v{v}", en: "Research verdict v{v}" },
        lang,
        { v: parsed.version },
      ),
      question: parsed.planVersion
        ? say({ zh: "阶段评估（计划 {plan}）", en: "Stage assessment (plan {plan})" }, lang, { plan: parsed.planVersion })
        : say({ zh: "阶段研究状态评估", en: "Stage research assessment" }, lang),
      chosenLabel: vLabel,
      verdict: parsed.verdict,
      verdictTone: verdictTone(parsed.verdict),
      rationale: compactText(parsed.changeReason, 220),
      hypothesisChanges: changes.length > 0 ? changes : undefined,
      isAdjustment,
    });
  }

  return result;
}

export function projectResearchFlow(
  perRunEvents: readonly (readonly ExecutionEvent[])[],
  options: {
    records?: readonly RecordHead[];
    interruptedRunIds?: ReadonlySet<string>;
    asOf?: string;
    lang: Language;
  },
): ResearchFlowModel {
  const { interruptedRunIds, lang } = options;
  const cutoff = options.asOf ? Date.parse(options.asOf) : Infinity;
  const visible = (at: string) => cutoff === Infinity || Date.parse(at) <= cutoff;
  perRunEvents = perRunEvents.map(events => events.filter(event => visible(event.at)));
  const allEvents = [...new Map(perRunEvents.flat().map(event => [event.id, event])).values()]
    .sort((a, b) => a.sequence - b.sequence);
  const records = options.records ?? [];
  const stateRecords = records.flatMap(record => {
    if (!options.asOf || record.type !== "research_state") return [record];
    const history = record.history?.filter(save => visible(save.createdAt));
    const last = history?.at(-1);
    return last ? [{...record, ...last, history}] : visible(record.createdAt) ? [record] : [];
  });
  const runStarts = allEvents.filter(event => event.kind === "run.started" && event.runId);
  // Public child IDs are namespaced by the App run. Deposits use the native run ID.
  const publications = new Map<number, {record: RecordHead; save: RecordHistoryEntry}[]>();
  for (const record of records) {
    for (const save of record.history?.length ? record.history : [record]) {
      if (!save.producedByRunId || !visible(save.createdAt)) continue;
      const owner = runStarts.findLast(event => (
        sameRun(event.runId, save.producedByRunId) || event.payload.runtimeRunId === save.producedByRunId
        || sameRun(event.runId, event.parentRunId + "::" + save.producedByRunId)
      ) && Date.parse(event.at) <= Date.parse(save.createdAt)
        && (!save.metadata.parent_dispatch_id || !event.payload.parentDispatchId
          || save.metadata.parent_dispatch_id === event.payload.parentDispatchId));
      if (!owner) continue;
      const rows = publications.get(owner.sequence) ?? [];
      rows.push({record, save});
      publications.set(owner.sequence, rows);
    }
  }

  // 1. 建立每条子 run 的附加元数据索引（blocker、终态详情、artifact、审稿结果、派发意图）
  const blockers = new Map<number, FlowBlockerInfo>();
  const terminals = new Map<
    number,
    {
      kind: string;
      failureCategory?: string;
      taskOutcome?: string;
      taskOutcomeDetail?: string;
      deliveryKind?: string;
      satisfiesFormalSpec?: boolean;
      missingRequiredOutputs?: string[];
      at: string;
      sequence: number;
    }
  >();
  const artifacts = new Map<number, FlowArtifactChip>();
  const runAtBySeq = new Map<number, string>();

  for (const ev of allEvents) {
    runAtBySeq.set(ev.sequence, ev.at);
    const runId = ev.runId;
    if (!runId) continue;
    const p = ev.payload ?? {};

    if (ev.kind === "run.blocked") {
      const summary = typeof p.summary === "string" ? p.summary.trim() : "";
      if (summary) {
        blockers.set(ev.sequence, {
          category: typeof p.category === "string" ? p.category : "other",
          summary: compactText(summary, 240) ?? summary,
          requestedAction: typeof p.requestedAction === "string" ? compactText(p.requestedAction, 200) : undefined,
          evidencePaths: Array.isArray(p.evidencePaths)
            ? p.evidencePaths.filter((x): x is string => typeof x === "string").slice(0, 6)
            : [],
        });
      }
    }

    if (ev.kind === "run.completed" || ev.kind === "run.failed" || ev.kind === "run.incomplete" || ev.kind === "run.cancelled") {
      terminals.set(ev.sequence, {
        kind: ev.kind,
        failureCategory: typeof p.failureCategory === "string" ? p.failureCategory : undefined,
        taskOutcome: typeof p.taskOutcome === "string" ? p.taskOutcome : undefined,
        taskOutcomeDetail: typeof p.taskOutcomeDetail === "string" ? p.taskOutcomeDetail : undefined,
        deliveryKind: typeof p.deliveryKind === "string" ? p.deliveryKind : undefined,
        satisfiesFormalSpec: typeof p.satisfiesFormalSpec === "boolean" ? p.satisfiesFormalSpec : undefined,
        missingRequiredOutputs: Array.isArray(p.missingRequiredOutputs)
          ? p.missingRequiredOutputs.filter((x): x is string => typeof x === "string")
          : undefined,
        at: ev.at,
        sequence: ev.sequence,
      });
    }

    if (ev.kind === "artifact.created") {
      const type = typeof p.artifactType === "string" ? p.artifactType : "artifact";
      if (!INTERNAL_ARTIFACT_TYPES.has(type)) {
        const id = typeof p.artifactId === "string" && p.artifactId ? p.artifactId : ev.id;
        const name = typeof p.name === "string" && p.name ? p.name : type;
        artifacts.set(ev.sequence, {id, name, type});
      }
    }
  }

  // 账本记录：按 runId 关联产物路径，以及按 runId/时间 关联审稿详情
  const analysisForMessage = new Map<string, string>();
  const revisedForMessage = new Map<string, {version: number; located: boolean}>();
  const messageForAssessment = new Map<string, string>();
  for (const rows of publications.values()) {
    for (const {record, save} of rows) {
      const message = save.metadata.responds_to_message_id;
      if (record.type === "analysis_report" && save.producedByNodeType === "analysis"
          && save.metadata.record === "scientific_assessment" && typeof message === "string" && save.contentHash) {
        analysisForMessage.set(message, record.name);
        messageForAssessment.set(JSON.stringify([record.id, save.version, save.contentHash]), message);
      }
    }
  }
  for (const rows of publications.values()) {
    for (const {record, save} of rows) {
      const responses = save.metadata.scientific_assignment_responses;
      if (record.type !== "manuscript" || save.producedByNodeType !== "writing" || !Array.isArray(responses)) continue;
      for (const response of responses) {
        if (response?.reported_action !== "revised" || !["located_author_argument", "unassessed"].includes(response.response_status)) continue;
        const message = messageForAssessment.get(JSON.stringify([response.artifact_id, response.version, response.content_hash]));
        if (!message) continue;
        const previous = revisedForMessage.get(message);
        const located = response.response_status === "located_author_argument";
        if (!previous || save.version > previous.version || (save.version === previous.version && located)) {
          revisedForMessage.set(message, {version: save.version, located});
        }
      }
    }
  }

  // 2. 收集各 rootRun 的 projectRunActivity 子步骤与调度器发言
  const rawSteps: {
    step: RunActivityStep;
    activity: RunActivityDetail;
    nodeType: string;
    dispatcher: string | null;
    isTopLevelStep: boolean;
    isArchitectureNode: boolean;
  }[] = [];

  const allOrchestratorSaid: { sequence: number; text: string; aboutNodeType: string; repliesToMessageId?: string; at?: string }[] = [];

  for (const events of perRunEvents) {
    if (!events.length) continue;
    const owningRunId = events.find((e) => !e.parentRunId)?.runId;
    const activity = projectRunActivity(
      events,
      owningRunId ? interruptedRunIds?.has(owningRunId) : undefined,
      lang,
    );

    for (const said of activity.said) {
      if (said.receipt) continue;
      if (said.text.trim()) {
        allOrchestratorSaid.push({
          sequence: said.sequence,
          text: said.text.trim(),
          aboutNodeType: said.aboutNodeType ? canonicalNodeType(said.aboutNodeType) : "",
          repliesToMessageId: said.repliesToMessageId,
          at: runAtBySeq.get(said.sequence),
        });
      }
    }

    for (const step of activity.steps) {
      if (step.kind !== "child") continue;
      const lineage = step.runId ? parseRunLineage(step.runId) : null;
      const nodeType = canonicalNodeType(lineage?.nodeType || step.title || "research");
      const dispatcher = lineage?.dispatcher ? canonicalNodeType(lineage.dispatcher) : null;
      const isArchitectureNode = nodeType.startsWith("_");
      // 主线治理型节点，或者由 _orchestrator 直接派发的独立调研/数据/可视化步骤，都作为流程图主步骤展示。
      const isTopLevelStep = nodeType === "_reviewer" || (!isArchitectureNode && (
        PRODUCING_STATIONS.has(nodeType)
        || !dispatcher
        || dispatcher === "_orchestrator"
        || !PRODUCING_STATIONS.has(dispatcher)
      ));
      rawSteps.push({
        step,
        activity,
        nodeType,
        dispatcher,
        isTopLevelStep,
        isArchitectureNode,
      });
    }
  }

  rawSteps.sort((a, b) => a.step.sequence - b.step.sequence);
  allOrchestratorSaid.sort((a, b) => a.sequence - b.sequence);

  // 3. 将顶层步骤投影成 FlowStepItem，并将嵌套服务节点和 _reviewer 附着到对应主步骤
  const stepItems: FlowStepItem[] = [];
  const roundCounter = new Map<string, number>();
  const stepForAssessment = new Map<string, FlowStepItem>();
  const eventsByRun = new Map<string, ExecutionEvent[]>();
  for (const ev of allEvents) {
    if (!ev.runId) continue;
    const events = eventsByRun.get(ev.runId) ?? [];
    events.push(ev);
    eventsByRun.set(ev.runId, events);
  }


  for (const raw of rawSteps) {
    if (!raw.isTopLevelStep) {
      const start = allEvents.find(event => event.sequence === raw.step.dispatchStart);
      const nativeParent = start?.payload.parentRuntimeRunId;
      const parent = stepItems.findLast(item => sameRun(item.runId, raw.step.parentRunId)
        || (nativeParent && sameRun(item.runId, raw.step.parentRunId + "::" + nativeParent)));
      if (!parent) continue;

      if (raw.isArchitectureNode) {
        // 其他架构节点（如 _curator）仅在运行时挂成轻徽标，跑完不制造噪音
        if (raw.step.status === "running") {
          const existing = parent.services.find((s) => s.nodeType === raw.nodeType);
          if (existing) {
            existing.count += 1;
            existing.running = true;
          } else {
            parent.services.push({ nodeType: raw.nodeType, count: 1, running: true });
          }
        }
        continue;
      }

      // 普通服务节点（如 analysis 内部调用 literature / data）折叠成主步骤的附属服务胶囊
      const existing = parent.services.find((s) => s.nodeType === raw.nodeType);
      if (existing) {
        existing.count += 1;
        existing.running = existing.running || raw.step.status === "running";
      } else {
        parent.services.push({
          nodeType: raw.nodeType,
          count: 1,
          running: raw.step.status === "running",
        });
      }
      continue;
    }

    // 顶层研究步骤
    const round = (roundCounter.get(raw.nodeType) ?? 0) + 1;
    roundCounter.set(raw.nodeType, round);

    const runId = raw.step.runId;
    const inDispatch = (n: number) => n >= (raw.step.dispatchStart ?? raw.step.sequence)
      && n < (raw.step.nextDispatchStart ?? Infinity);
    const stepEvents = (eventsByRun.get(runId ?? "") ?? []).filter(event => inDispatch(event.sequence));
    const blocker = blockers.get(stepEvents.findLast(event => blockers.has(event.sequence))?.sequence ?? -1);
    const term = terminals.get(stepEvents.findLast(event => terminals.has(event.sequence))?.sequence ?? -1);

    // 派发意图：取该步骤开始前最近的一条实质性 orchestrator.said（跳过机械兜底句）
    const prevStepSeq = stepItems.at(-1)?.sequence ?? -1;
    const intentCandidate = [...allOrchestratorSaid]
      .reverse()
      .find(
        (s) =>
          !s.repliesToMessageId
          && !isSyntheticDispatchEcho(s.text)
          && s.sequence < raw.step.sequence
          && s.sequence > prevStepSeq
          && (!s.aboutNodeType || s.aboutNodeType === raw.nodeType),
      );
    const intent = compactText(intentCandidate?.text, 180);

    // 合并产物：账本记录 > artifact.created > 本步骤 workspaceChanges 中的实质交付文件
    const mergedArtifacts: FlowArtifactChip[] = [];
    const seenArtifactKeys = new Set<string>();
    const pushArtifact = (chip: FlowArtifactChip) => {
      const key = chip.path ? `path:${chip.path}` : `id:${chip.id}`;
      if (seenArtifactKeys.has(key) || seenArtifactKeys.has(`id:${chip.id}`)) return;
      seenArtifactKeys.add(key);
      seenArtifactKeys.add(`id:${chip.id}`);
      mergedArtifacts.push(chip);
    };

    const preview = stepEvents.findLast(e => e.kind === "research.checkpoint"
      && e.payload.kind === "compiled_manuscript" && typeof e.payload.path === "string");
    if (preview && typeof preview.payload.path === "string") {
      pushArtifact({id: preview.id, type: "compiled_preview", path: preview.payload.path,
        name: say({zh: "打开编译预览", en: "Open compiled preview"}, lang)});
    }
    const deposits = stepEvents.flatMap(event => publications.get(event.sequence) ?? [])
      .sort((a, b) => Date.parse(a.save.createdAt) - Date.parse(b.save.createdAt));
    for (const {record, save} of deposits.toReversed()) {
      if (INTERNAL_ARTIFACT_TYPES.has(record.type)) continue;
      pushArtifact({id: record.id, name: record.name, type: record.type, version: save.version,
        path: save.openablePath || (save.version === record.version ? record.path : undefined)});
    }
    for (const ev of stepEvents) {
      const chip = artifacts.get(ev.sequence);
      if (chip) pushArtifact(chip);
    }

    if (runId) {
      const stepChanges = raw.activity.workspaceChanges.filter(
        (c) => !c.internalOnly && sameRun(c.runId, runId) && inDispatch(c.sequence),
      );
      const changedFiles: string[] = [];
      for (const change of stepChanges) {
        for (const f of change.files) {
          if (f.status === "deleted") continue;
          if (!isDeliverableWorkspacePath(f.path)) continue;
          if (!changedFiles.includes(f.path)) changedFiles.push(f.path);
        }
      }
      // 主报告/论文/图表排在 README 前面
      changedFiles.sort((a, b) => {
        const aReadme = /(^|\/)readme\.md$/i.test(a) ? 1 : 0;
        const bReadme = /(^|\/)readme\.md$/i.test(b) ? 1 : 0;
        return aReadme - bReadme;
      });
      for (const path of changedFiles) {
        pushArtifact({
          id: `file:${path}`,
          name: artifactFileName(path),
          type: "file",
          path,
        });
      }
    }

    const assessment = deposits.findLast(({record, save}) => record.type === "analysis_report"
      && save.producedByNodeType === "analysis" && save.metadata.record === "scientific_assessment"
      && typeof save.metadata.finding === "string")?.save;
    const opinion = deposits.findLast(({record, save}) => record.type === "review_critique"
      && save.producedByNodeType === "_reviewer" && save.reviewDetail);
    const reviewPath = opinion?.save.version === opinion?.record.version ? opinion?.record.path : undefined;
    const review = opinion?.save.reviewDetail ? toReviewOutcome(opinion.save.reviewDetail, reviewPath, lang) : undefined;
    const outcome = typeof assessment?.metadata.finding === "string" ? assessment.metadata.finding : review?.summary;
    const paper = deposits.findLast(({record, save}) => record.type === "manuscript" && !save.metadata.snapshot_for_run_id)?.save;
    const reviewStates = new Set(paper?.reviewHistory?.filter(row => visible(row.at)).map(row => row.status));
    if (paper?.reviewAtSave) reviewStates.add(paper.reviewAtSave);
    const reviewStatus = ["submitted", "partial_opinion", "unverified", "observations_only", "no_record"]
      .find(status => reviewStates.has(status));

    const isPartialDelivery =
      term?.deliveryKind === "partial"
      || term?.satisfiesFormalSpec === false
      || (term?.missingRequiredOutputs && term.missingRequiredOutputs.length > 0);
    const isFailed = term?.kind === "run.failed" || raw.step.status === "failed";
    const isIncomplete = term?.kind === "run.incomplete";
    const isCancelled = term?.kind === "run.cancelled";
    const status = mapStepStatus(raw.step, Boolean(blocker), isFailed, isIncomplete, isCancelled);

    let issueSummary: string | undefined;
    if (blocker) {
      const cat = blockerCategoryLabel(blocker.category, lang);
      issueSummary = `${cat}：${blocker.summary}`;
    } else if (isFailed) {
      issueSummary =
        compactText(term?.taskOutcomeDetail, 180)
        ?? (term?.failureCategory
          ? say({ zh: "执行失败（{cat}）", en: "Run failed ({cat})" }, lang, { cat: term.failureCategory })
          : say({ zh: "该步骤执行失败", en: "This step failed" }, lang));
    } else if (isIncomplete) {
      issueSummary = term?.missingRequiredOutputs?.length
        ? say(
            { zh: "未完成全部必需产出：{items}", en: "Missing required outputs: {items}" },
            lang,
            { items: term.missingRequiredOutputs.join("、") },
          )
        : say({ zh: "该步骤未能正常收尾", en: "This step ended incomplete" }, lang);
    } else if (isPartialDelivery) {
      issueSummary =
        raw.step.deliveryOutcomeLabel
        ?? say({ zh: "仅完成部分交付，尚未满足全部规范", en: "Partial delivery; specification not fully met" }, lang);
    }

    const reviewIssue = review?.tone === "block" || review?.tone === "revise";
    if (reviewIssue) issueSummary ??= review.summary;
    const hasIssue = Boolean(blocker || isFailed || isIncomplete || isPartialDelivery || reviewIssue);

    stepItems.push({
      kind: "step",
      id: raw.step.id,
      sequence: raw.step.sequence,
      at: runAtBySeq.get(raw.step.sequence),
      runId,
      stepId: raw.step.id,
      nodeType: raw.nodeType,
      round,
      stage: stageForNode(raw.nodeType),
      status,
      intent,
      outcome, review, reviewStatus, evidencePaths: assessment?.evidencePaths,
      provisional: assessment?.metadata.author_declared_provisional === true,
      changedFigureFiles: Array.isArray(preview?.payload.changedFigureFiles)
        ? preview.payload.changedFigureFiles.filter((p): p is string => typeof p === "string") : undefined,
      issueSummary,
      actionCount: raw.step.tools.length,
      services: [],
      artifacts: mergedArtifacts,
      blocker,
      hasIssue,
      step: raw.step,
      activity: raw.activity,
    });
    const step = stepItems[stepItems.length - 1];
    for (const {record, save} of deposits) {
      if (record.type === "analysis_report" && save.metadata.record === "scientific_assessment" && save.contentHash) {
        stepForAssessment.set(JSON.stringify([record.id, save.version, save.contentHash]), step);
      }
      if (record.type !== "manuscript" || save.producedByNodeType !== "writing") continue;
      const responses = save.metadata.scientific_assignment_responses;
      if (!Array.isArray(responses)) continue;
      for (const response of responses) {
        if (response?.reported_action !== "revised" || !["located_author_argument", "unassessed"].includes(response.response_status)) continue;
        const source = stepForAssessment.get(JSON.stringify([response.artifact_id, response.version, response.content_hash]));
        if (!source) continue;
        source.adjustmentTargetId = step.id;
        source.adjustmentSummary = response.response_status === "located_author_argument"
          ? say({zh: "作者已在稿件 v{n} 回应这项意见", en: "Author addressed this in manuscript v{n}"}, lang, {n: save.version})
          : say({zh: "作者报告在 v{n} 做了修订，正文位置待核", en: "Author reported a revision in v{n}; passage unconfirmed"}, lang, {n: save.version});
        step.reworkOfStepId = source.id;
        step.reworkLabel = say({zh: "查看这次修订所依据的分析意见", en: "Analysis behind this revision"}, lang);
      }
    }
  }

  // 4. 提取决策拐点（人类决策、用户插话纠偏、research_state 版本裁决）
  const decisionItems: FlowDecisionItem[] = [];
  const decisionById = new Map<string, FlowDecisionItem>();
  const choicesByDecisionId = new Map<string, unknown>();
  const recommendedByDecisionId = new Map<string, string>();
  const interjectTextByMsgId = new Map<string, { text: string; sequence: number; at: string }>();

  for (const ev of allEvents) {
    const p = ev.payload ?? {};

    if (ev.kind === "decision.required") {
      const decisionId = typeof p.decisionId === "string" ? p.decisionId : ev.id;
      const prompt = typeof p.prompt === "string" ? p.prompt : say({ zh: "需要确认研究决策", en: "Research decision required" }, lang);
      const recId = typeof p.recommendedChoiceId === "string" ? p.recommendedChoiceId : undefined;
      choicesByDecisionId.set(decisionId, p.choices);
      if (recId) recommendedByDecisionId.set(decisionId, recId);

      const recLabel = choiceLabelById(p.choices, recId);
      const item: FlowDecisionItem = {
        kind: "decision",
        id: `decision:${decisionId}`,
        sequence: ev.sequence,
        at: ev.at,
        source: "human_decision",
        status: "pending",
        title: say({ zh: "方向决策", en: "Decision point" }, lang),
        question: compactText(prompt, 200) ?? prompt,
        recommendedLabel: recLabel,
        isAdjustment: Boolean(p.reviewFailed),
      };
      decisionById.set(decisionId, item);
      decisionItems.push(item);
      continue;
    }

    if (ev.kind === "decision.resolved") {
      const decisionId = typeof p.decisionId === "string" ? p.decisionId : ev.id;
      const selectedId = typeof p.selectedChoiceId === "string"
        ? p.selectedChoiceId
        : typeof p.chosenAction === "string"
          ? p.chosenAction
          : undefined;
      const note = typeof p.note === "string"
        ? p.note
        : typeof p.comment === "string"
          ? p.comment
          : typeof p.rationale === "string"
            ? p.rationale
            : undefined;
      const existing = decisionById.get(decisionId);
      const choices = choicesByDecisionId.get(decisionId);
      const recId = recommendedByDecisionId.get(decisionId);
      const chosenLabel = choiceLabelById(choices, selectedId);
      const followedRec = recId && selectedId ? recId === selectedId : undefined;
      const adj = isAdjustmentChoice(selectedId, chosenLabel, followedRec);

      if (existing) {
        existing.status = "resolved";
        existing.chosenLabel = chosenLabel;
        existing.followedRecommendation = followedRec;
        existing.rationale = compactText(note, 200) ?? existing.rationale;
        existing.isAdjustment = existing.isAdjustment || adj;
      } else {
        const item: FlowDecisionItem = {
          kind: "decision",
          id: `decision:${decisionId}`,
          sequence: ev.sequence,
          at: ev.at,
          source: "human_decision",
          status: "resolved",
          title: say({ zh: "方向决策", en: "Decision point" }, lang),
          question: say({ zh: "已确认下一步处理方式", en: "Confirmed next research action" }, lang),
          chosenLabel,
          followedRecommendation: followedRec,
          rationale: compactText(note, 200),
          isAdjustment: adj,
        };
        decisionById.set(decisionId, item);
        decisionItems.push(item);
      }
      continue;
    }

    // 自由提问型暂停（run.paused 带 prompt 且没有重复的 decision.required / 同题 run.paused）
    if (ev.kind === "run.paused") {
      const prompt = typeof p.prompt === "string" ? p.prompt.trim() : "";
      const pauseKind = typeof p.pauseKind === "string" ? p.pauseKind : "";
      if (!prompt || pauseKind === "permission") continue;
      const normalizedPrompt = compactText(prompt, 200) ?? prompt;
      const duplicate = decisionItems.find(
        (d) =>
          d.source === "human_decision"
          && d.question === normalizedPrompt && sameRun(allEvents.find(e => e.sequence === d.sequence)?.runId, ev.runId),
      );
      if (duplicate) continue;
      const header = typeof p.header === "string" && p.header.trim() ? p.header.trim() : undefined;
      // 看看后面是否已经恢复继续
      const laterResumed = allEvents.some(
        (later) =>
          later.sequence > ev.sequence
          && sameRun(later.runId, ev.runId) && later.kind === "run.resumed",
      );
      decisionItems.push({
        kind: "decision",
        id: `pause:${ev.id}`,
        sequence: ev.sequence,
        at: ev.at,
        source: "human_decision",
        status: laterResumed ? "resolved" : "pending",
        title: header ?? say({ zh: "研究拍板", en: "Research checkpoint" }, lang),
        question: normalizedPrompt,
        isAdjustment: false,
      });
      continue;
    }

    if (ev.kind === "interject.queued") {
      const msgId = typeof p.messageId === "string" ? p.messageId : ev.id;
      const text = typeof p.text === "string" ? p.text.trim() : "";
      if (text) {
        interjectTextByMsgId.set(msgId, { text, sequence: ev.sequence, at: ev.at });
      }
    }
  }

  // 把带回复的用户插话投影为「用户纠偏」决策节点
  for (const [msgId, info] of interjectTextByMsgId.entries()) {
    const reply = allOrchestratorSaid.find((s) => s.repliesToMessageId === msgId);
    const forwarded = allEvents.findLast(e => e.kind === "run.injected" && e.payload.messageId === msgId);
    const revision = revisedForMessage.get(msgId);
    const answered = analysisForMessage.has(msgId);
    const chosenLabel = revision?.located ? say({zh: "作者已修订稿件 v{v}", en: "Author revised manuscript v{v}"}, lang, {v: revision.version})
      : revision ? say({zh: "作者已回应，稿件 v{v} 的位置待核", en: "Author responded; passage unconfirmed in v{v}"}, lang, {v: revision.version})
      : answered ? say({zh: "分析意见已提交", en: "Analysis response recorded"}, lang)
      : forwarded ? say({zh: "已转交子节点", en: "Forwarded to researcher"}, lang)
      : reply ? say({zh: "调度器已回复", en: "Coordinator replied"}, lang)
      : say({zh: "已收到", en: "Received"}, lang);
    decisionItems.push({
      kind: "decision", id: `interject:${msgId}`, sequence: info.sequence, at: info.at,
      source: "user_interject", status: "received", title: say({zh: "用户补充", en: "User message"}, lang),
      question: info.text, chosenLabel, rationale: compactText(reply?.text, 200),
      isAdjustment: answered || Boolean(revision),
    });
  }

  // 把账本 research_state 多版本跃迁投影为「研究裁决」节点
  const stateDecisions = buildStateHistoryDecisions(stateRecords, allEvents, lang);

  // 5. 合并完整因果时间线，并建立「遇到问题 → 如何调整」的配对因果连接
  const items: FlowTimelineItem[] = [...stepItems, ...decisionItems, ...stateDecisions].sort(
    (a, b) => a.sequence - b.sequence,
  );

  // 6. 汇总顶部 4 阶段进度条（调研准备 → 分析规划 → 实验验证 → 论文写作）
  const stageOrder: FlowStageKey[] = ["scoping", "analysis", "verification", "writing"];
  const stages: FlowStageSummary[] = stageOrder.map((key) => {
    const matched = stepItems.filter((s) => s.stage === key);
    let status: FlowStageStatus = "upcoming";
    if (matched.some((s) => s.status === "running" || s.reviewingNow)) {
      status = "active";
    } else if (matched.some((s) => s.status === "blocked" || s.status === "failed") && matched.at(-1)?.hasIssue) {
      status = "blocked";
    } else if (matched.length > 0) {
      status = "done";
    }
    return {
      key,
      label: stageLabel(key, lang),
      status,
      visitCount: matched.length,
    };
  });

  // 7. 汇总「目前在做什么（Live Focus）」
  const latestActivity = perRunEvents.length > 0
    ? projectRunActivity(
        perRunEvents[perRunEvents.length - 1],
        (() => {
          const id = perRunEvents[perRunEvents.length - 1].find((e) => !e.parentRunId)?.runId;
          return id ? interruptedRunIds?.has(id) : undefined;
        })(),
        lang,
      )
    : undefined;

  const activeStep = [...stepItems].reverse().find((s) => s.status === "running" || s.reviewingNow);
  const pendingDecision = [...decisionItems].reverse().find((d) => d.status === "pending");
  const latestEvent = allEvents.at(-1);
  const latestStep = stepItems.at(-1);
  const hypothesisSummary = buildHypothesisSummary(stateRecords, lang);

  let liveFocus: FlowLiveFocus;
  if (pendingDecision) {
    liveFocus = {
      status: "waiting",
      headline: say({ zh: "等待你的拍板", en: "Waiting for your decision" }, lang),
      detail: pendingDecision.question,
      decisionId: pendingDecision.id,
    };
  } else if (activeStep) {
    const label = nodeDisplayName(activeStep.nodeType, lang);
    const headline = activeStep.reviewingNow
      ? say({ zh: "正在审稿 · {node} 第 {n} 轮", en: "Reviewing · {node} round {n}" }, lang, { node: label, n: activeStep.round })
      : say({ zh: "正在执行 · {node} 第 {n} 轮", en: "Running · {node} round {n}" }, lang, { node: label, n: activeStep.round });
    const liveStatus = latestActivity?.currentStatus || activeStep.intent || activeStep.outcome;
    liveFocus = {
      status: "running",
      headline,
      detail: liveStatus ?? say({ zh: "正在推进当前研究步骤…", en: "Advancing the current research step…" }, lang),
      activeNodeType: activeStep.nodeType,
      activeStepId: activeStep.stepId,
    };
  } else if (latestEvent?.kind === "run.parked") {
    liveFocus = {
      status: "parked",
      headline: say({ zh: "等待复查中", en: "Parked, waiting to recheck" }, lang),
      detail: latestActivity?.currentStatus ?? say({ zh: "发送消息可立即唤醒继续。", en: "Send a message to resume immediately." }, lang),
    };
  } else if (latestStep?.status === "blocked") {
    liveFocus = {
      status: "blocked",
      headline: say({ zh: "{node}受阻，等待调整", en: "{node} is blocked" }, lang, { node: nodeDisplayName(latestStep.nodeType, lang) }),
      detail: latestStep.issueSummary ?? say({ zh: "当前步骤上报阻塞，需要调整策略或补充条件。", en: "This step reported a blocker and needs adjustment." }, lang),
      activeNodeType: latestStep.nodeType,
      activeStepId: latestStep.stepId,
    };
  } else if (latestStep?.status === "interrupted") {
    liveFocus = {
      status: "interrupted",
      headline: say({ zh: "上次执行已中断", en: "Previous run was interrupted" }, lang),
      detail: say(
        { zh: "停留在 {node} 第 {n} 轮，可在对话区继续推进。", en: "Stopped at {node} round {n}; continue from chat." },
        lang,
        { node: nodeDisplayName(latestStep.nodeType, lang), n: latestStep.round },
      ),
      activeNodeType: latestStep.nodeType,
      activeStepId: latestStep.stepId,
    };
  } else if (stepItems.length > 0) {
    const nextHint = hypothesisSummary?.nextSteps[0];
    liveFocus = {
      status: "completed",
      headline: hypothesisSummary
        ? say({ zh: "当前阶段告一段落 · {verdict}", en: "Stage complete · {verdict}" }, lang, { verdict: hypothesisSummary.verdictLabel })
        : say({ zh: "最近的研究步骤已结束", en: "Latest research step ended" }, lang),
      detail: compactText(nextHint, 160)
        ?? latestStep?.outcome
        ?? say({ zh: "共推进 {n} 个研究步骤。", en: "Completed {n} research steps." }, lang, { n: stepItems.length }),
      activeNodeType: latestStep?.nodeType,
      activeStepId: latestStep?.stepId,
    };
  } else {
    liveFocus = {
      status: "idle",
      headline: say({ zh: "准备开始研究", en: "Ready to start research" }, lang),
      detail: say({ zh: "在对话区提出你的研究问题后，这里会实时呈现完整研究脉络、决策与调整过程。", en: "Ask a research question in chat to track the full flow, decisions, and adjustments here." }, lang),
    };
  }

  const allDecisionsCount = items.filter((item) => item.kind === "decision").length;
  const issuesAndAdjustmentsCount = items.filter(
    (item) => (item.kind === "step" && item.hasIssue) || (item.kind === "decision" && item.isAdjustment),
  ).length;
  const activeStepsCount = stepItems.filter((s) => s.status === "running" || s.reviewingNow).length;

  return {
    stages,
    liveFocus,
    hypothesisSummary,
    items,
    counts: {
      totalSteps: stepItems.length,
      decisions: allDecisionsCount,
      issuesAndAdjustments: issuesAndAdjustmentsCount,
      activeSteps: activeStepsCount,
    },
  };
}
