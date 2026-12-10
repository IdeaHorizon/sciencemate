import type { CurrentUser, ResearchRun, RunDetailResponse } from "../../../lib/api.ts";
import type { ExecutionEvent } from "../../execution/lib/execution-event.ts";
import { say, type Language, type Phrase } from "../../../shared/i18n/language.ts";
import type { ProjectSessionCapability, ResearchSession, SessionMessage } from "../types.ts";

export const SHOWCASE_LIVE_CHILD_ID = "showcase-live-child";
export const SHOWCASE_HITL_DECISION_ID = "showcase-hitl-decision";
export const SHOWCASE_HITL_PERMISSION_ID = "showcase-hitl-permission";

const SHOWCASE_ROOT_LIVE = "run-showcase-live-root";
const SHOWCASE_CHILD_LIT = "run-showcase-live-lit";
const SHOWCASE_CHILD_ANALYSIS = "run-showcase-live-analysis";

const SHOWCASE_ROOT_DECISION = "run-showcase-decision-root";
const SHOWCASE_CHILD_DECISION_LIT = "run-showcase-decision-lit";
const SHOWCASE_OFFER_DECISION = "showcase:offer:agentic-direction:v1";

const SHOWCASE_ROOT_PERMISSION = "run-showcase-permission-root";
const SHOWCASE_CHILD_PERM_DESIGN = "run-showcase-permission-design";
const SHOWCASE_OFFER_PERMISSION = "showcase:offer:gpu-cluster-submit:v1";

const usage = (tokens: number, cost: number | null) => ({
  promptTokens: Math.round(tokens * 0.7),
  completionTokens: Math.round(tokens * 0.3),
  totalTokens: tokens,
  cost,
  currency: cost === null ? null : "USD",
  coverage: "complete" as const,
});

function evt(
  projectId: string,
  sessionId: string,
  sequence: number,
  at: string,
  kind: ExecutionEvent["kind"],
  payload: Record<string, unknown>,
  options: {
    runId?: string;
    parentRunId?: string;
    rawEvent?: string;
    visibility?: ExecutionEvent["visibility"];
  } = {},
): ExecutionEvent {
  return {
    schemaVersion: 1,
    id: `${sessionId}:evt:${sequence}`,
    sequence,
    at,
    workspaceId: `ws-${projectId}`,
    projectId,
    sessionId,
    runId: options.runId,
    parentRunId: options.parentRunId,
    origin: "adapter_derived",
    source: options.rawEvent ? { rawEvent: options.rawEvent } : {},
    kind,
    visibility: options.visibility ?? "standard",
    payload,
  };
}

function p(lang: Language, phrase: Phrase): string {
  return say(phrase, lang);
}

export function showcaseSessionFixtures(
  projectId: string,
  lang: Language,
  user?: CurrentUser | null,
): ResearchSession[] {
  const driverId = user?.id ?? "demo-researcher";
  const driverLabel = user?.display_name ?? p(lang, { zh: "林研究员", en: "Dr. Lin" });
  const base = {
    baseCommitSha: "2".repeat(40),
    headCommitSha: "2".repeat(40),
    aheadBy: 0,
    behindBy: 0,
    projectId,
    createdByUserId: driverId,
    primaryDriverUserId: driverId,
    lifecycleStatus: "active" as const,
    modelBackendId: "deepseek-v4-local",
    archivedAt: null,
    driverLabel,
    creatorLabel: driverLabel,
    source: "fixture" as const,
    gitBranch: "session/showcase",
    gitBaseCommitSha: "719ef5c7c8b10f4f7c3abc029bc97f5af40f5544",
    gitHeadCommitSha: "9a4f482816a0ad32b11b1c19c69cc3a2e95014ae",
    modelBackendName: "deepseek-v4-pro",
    capabilities: ["view", "drive", "publish", "resolve", "manage_members"] as ProjectSessionCapability[],
    contextWindow: null,
  };

  const decisionOptions = [
    {
      id: "memory_defense",
      label: p(lang, { zh: "记忆评测与投毒防御", en: "Memory evaluation & poisoning defense" }),
      description: p(lang, {
        zh: "围绕跨会话长期记忆污染（MINJA / MemoryGraft），构建轻量可复现的攻防基准，单机可跑、审稿人痛点明确。",
        en: "Build a lightweight, reproducible attack/defense benchmark around cross-session memory poisoning (MINJA / MemoryGraft) with clear reviewer resonance.",
      }),
      recommended: true,
    },
    {
      id: "reliability_stats",
      label: p(lang, { zh: "Agent 可靠性统计与方差审计", en: "Agent reliability statistics & variance audit" }),
      description: p(lang, {
        zh: "用 pass^k 与一致性分布重构现有主流榜单，揭露单次评测掩盖的脆弱性；适合评测与方法论赛道。",
        en: "Re-evaluate leading benchmarks with pass^k and consistency bounds to expose fragility hidden by single-shot scores.",
      }),
      recommended: false,
    },
    {
      id: "rl_env_quality",
      label: p(lang, { zh: "Agentic RL 环境质量度量", en: "Agentic RL environment quality metrics" }),
      description: p(lang, {
        zh: "量化奖励可作弊性与任务验证覆盖率，解决强化学习后训练中的虚假高分问题；但需要较大算力支撑训练对比。",
        en: "Quantify reward hacking and verifier coverage in agentic RL post-training; higher compute requirement for full ablations.",
      }),
      recommended: false,
    },
    {
      id: "multi_agent_bounds",
      label: p(lang, { zh: "多智能体何时有效与何时失效", en: "When multi-agent helps vs. hurts" }),
      description: p(lang, {
        zh: "在固定 token 预算下做严格消融，给出任务可分解度与协作增益的边界条件；写作清晰但需防结论流于直觉。",
        en: "Strict token-budgeted ablations establishing when task decomposition yields real collaboration gains versus overhead.",
      }),
      recommended: false,
    },
    {
      id: "backfill_iclr_2026",
      label: p(lang, { zh: "先补齐 ICLR 2026 检索再定方向", en: "Complete ICLR 2026 scan first" }),
      description: p(lang, {
        zh: "先补查 ICLR 2026 录用与 OpenReview 高分投稿，再敲定最终主线，降低撞题风险。",
        en: "Backfill ICLR 2026 acceptances and top OpenReview submissions before locking in the main thread.",
      }),
      recommended: false,
    },
  ];

  const permissionOptions = [
    {
      id: "approve_full_16gpu",
      label: p(lang, { zh: "批准并提交 16 卡全量评测", en: "Approve and submit 16-GPU full run" }),
      description: p(lang, {
        zh: "按冻结协议运行 5 组基线 × 3 随机种子，预计消耗 48 A100 GPU-hours（约 $112），完成后自动汇总置信区间。",
        en: "Run 5 baselines x 3 seeds under the frozen protocol (~48 A100 GPU-hours, ~$112) and aggregate confidence intervals automatically.",
      }),
      recommended: true,
    },
    {
      id: "run_smoke_2gpu",
      label: p(lang, { zh: "先跑 2 卡冒烟验证", en: "Run 2-GPU smoke check first" }),
      description: p(lang, {
        zh: "仅执行 10% 样本验证日志落盘、指标脚本与显存峰值，耗时约 12 分钟（约 $3）。",
        en: "Run a 10% sample to verify logging, metric scripts, and peak VRAM (~12 min, ~$3).",
      }),
      recommended: false,
    },
    {
      id: "decline_revise",
      label: p(lang, { zh: "暂不提交，先修改评估协议", en: "Hold submission and revise protocol" }),
      description: p(lang, {
        zh: "取消本次集群作业提交，退回实验设计节点调整超参数或对照基线。",
        en: "Decline the cluster submission and return to experiment design to adjust hyperparameters or baselines.",
      }),
      recommended: false,
    },
  ];

  return [
    {
      ...base,
      id: SHOWCASE_LIVE_CHILD_ID,
      title: p(lang, { zh: "实时推进演示 · 多节点研究与活跃子节点", en: "Live Research Demo · Active Child Progress" }),
      summary: p(lang, {
        zh: "展示顶部状态带、低噪过程胶囊、已完成节点结论卡与正在运行的子节点实时进展。",
        en: "Showcases top live mission strip, quiet housekeeping pills, completed stage card, and active child progress.",
      }),
      createdAt: "2026-12-10T09:10:00Z",
      updatedAt: "2026-12-10T09:42:00Z",
      runCount: 1,
      unpublishedChangeCount: 2,
      conflictCount: 0,
      execution: {
        phase: "alive",
        waitingOn: null,
        outcome: null,
        error: null,
        canStop: true,
        answer: { via: "composer" },
        label: p(lang, { zh: "运行中", en: "Running" }),
        runId: SHOWCASE_ROOT_LIVE,
        since: "2026-12-10T09:10:00Z",
      },
      usage: usage(61400, 1.48),
      retryCount: 0,
    },
    {
      ...base,
      id: SHOWCASE_HITL_DECISION_ID,
      title: p(lang, { zh: "研究决策演示 · 5 选项顶会选题拍板", en: "Research Decision Demo · 5-Option Direction Choice" }),
      summary: p(lang, {
        zh: "展示四段式 HITL 决策卡：当前情况简报、带权衡说明的 5 选项卡片与顶部待答提示带。",
        en: "Showcases the 4-part HITL decision card: situation brief, 5 stacked options with trade-offs, and waiting banner.",
      }),
      createdAt: "2026-12-10T08:40:00Z",
      updatedAt: "2026-12-10T09:15:00Z",
      runCount: 1,
      unpublishedChangeCount: 1,
      conflictCount: 0,
      execution: {
        phase: "alive",
        waitingOn: { kind: "human" },
        outcome: null,
        error: null,
        canStop: true,
        answer: {
          via: "pause",
          pause: {
            kind: "human_input",
            runId: SHOWCASE_ROOT_DECISION,
            reason: "waiting_human",
            prompt: p(lang, {
              zh: "结合近两年 NeurIPS / ICLR / ICML 文献扫描，你最希望优先深挖哪一条 Agentic AI 顶会主线？",
              en: "Based on the NeurIPS / ICLR / ICML frontier scan, which Agentic AI research thread should we pursue first?",
            }),
            context: p(lang, {
              zh: "文献调研已完成 47 篇近两年 NeurIPS/ICLR/ICML 核心论文横向对比，筛出 4 条避开大模型算力军备竞赛的高潜缺口与 1 个先补检索的保守选项。\n结合当前算力与复现成本，默认推荐第 1 项「记忆评测与投毒防御」，确认主线后立即启动基准设计与实验计划。",
              en: "The literature scan compared 47 recent NeurIPS/ICLR/ICML papers and surfaced 4 high-leverage gaps outside brute-force pretraining plus 1 conservative scan option.\nGiven local compute and reproducibility constraints, option 1 (Memory evaluation & poisoning defense) is recommended before launching benchmark design.",
            }),
            options: decisionOptions.map((o) => o.label),
            optionDetails: decisionOptions,
            recommendedOptionIndex: 0,
            offer: { offer_id: SHOWCASE_OFFER_DECISION, version: 1, kind: "human_input" },
            askingNodeType: "orchestrator",
            pauseKind: "structured_question",
            askedAt: "2026-12-10T09:14:20Z",
          },
        },
        label: p(lang, { zh: "等待你的回复", en: "Needs your answer" }),
        runId: SHOWCASE_ROOT_DECISION,
        since: "2026-12-10T09:14:20Z",
      },
      usage: usage(48200, 1.12),
      retryCount: 0,
    },
    {
      ...base,
      id: SHOWCASE_HITL_PERMISSION_ID,
      title: p(lang, { zh: "高危授权演示 · GPU 集群全量任务审批", en: "Permission Approval Demo · Cluster Batch Job" }),
      summary: p(lang, {
        zh: "展示高危授权卡：默认展开精确执行命令、算力预算影响与一键批准/降级选项。",
        en: "Showcases high-risk permission approval: open-by-default command payload, budget impact, and approve/downgrade options.",
      }),
      createdAt: "2026-12-10T08:00:00Z",
      updatedAt: "2026-12-10T08:36:00Z",
      runCount: 1,
      unpublishedChangeCount: 1,
      conflictCount: 0,
      execution: {
        phase: "alive",
        waitingOn: { kind: "permission" },
        outcome: null,
        error: null,
        canStop: true,
        answer: {
          via: "pause",
          pause: {
            kind: "permission",
            runId: SHOWCASE_ROOT_PERMISSION,
            reason: "waiting_permission",
            prompt: p(lang, {
              zh: "实验设计已通过协议核验，是否授权向 A100 集群提交 16 卡全量攻防基准任务？",
              en: "The evaluation protocol passed verification. Authorize submitting the 16-GPU full benchmark job to the A100 cluster?",
            }),
            context: p(lang, {
              zh: "预计占用 2 个 8×A100 节点约 3 小时（48 GPU-hours，约 $112），只写入会话目录 runs/mem_poison_v2/，不改动主分支基线。\n\nsbatch --partition=a100-80g --nodes=2 --gpus-per-node=8 --time=03:00:00 scripts/run_memory_defense_suite.sh --protocol configs/eval_protocol.yaml --seeds 42,107,2026 --output runs/mem_poison_v2/",
              en: "Uses two 8xA100 nodes for ~3 hours (48 GPU-hours, est. $112), writing only to runs/mem_poison_v2/ without altering main baselines.\n\nsbatch --partition=a100-80g --nodes=2 --gpus-per-node=8 --time=03:00:00 scripts/run_memory_defense_suite.sh --protocol configs/eval_protocol.yaml --seeds 42,107,2026 --output runs/mem_poison_v2/",
            }),
            options: permissionOptions.map((o) => o.label),
            optionDetails: permissionOptions,
            recommendedOptionIndex: 0,
            offer: { offer_id: SHOWCASE_OFFER_PERMISSION, version: 1, kind: "permission" },
            askingNodeType: "experiment",
            pauseKind: "permission",
            askedAt: "2026-12-10T08:35:12Z",
          },
        },
        label: p(lang, { zh: "等待授权", en: "Needs approval" }),
        runId: SHOWCASE_ROOT_PERMISSION,
        since: "2026-12-10T08:35:12Z",
      },
      usage: usage(29600, 0.68),
      retryCount: 0,
    },
  ];
}

export function showcaseMessageFixtures(sessionId: string, lang: Language): SessionMessage[] | null {
  if (sessionId === SHOWCASE_LIVE_CHILD_ID) {
    return [
      {
        id: `${sessionId}:1`,
        sessionId,
        sequence: 1,
        actorUserId: "demo-researcher",
        role: "user",
        content: p(lang, {
          zh: "帮我系统梳理近两年 NeurIPS / ICLR / ICML 上 Agentic AI 的前沿热点，并独立复算主流 Agent 榜单的多次评测方差，看看哪里还有发顶会的真实缺口。",
          en: "Map the recent NeurIPS / ICLR / ICML frontier in Agentic AI and independently recompute multi-run variance across major agent benchmarks to locate publishable gaps.",
        }),
        commandId: "cmd-showcase-live-1",
        runId: SHOWCASE_ROOT_LIVE,
        offerId: null,
        createdAt: "2026-12-10T09:10:00Z",
      },
    ];
  }

  if (sessionId === SHOWCASE_HITL_DECISION_ID) {
    return [
      {
        id: `${sessionId}:1`,
        sessionId,
        sequence: 1,
        actorUserId: "demo-researcher",
        role: "user",
        content: p(lang, {
          zh: "我想在 Agentic AI 方向冲一篇 NeurIPS / ICLR 顶会文章。请先帮我判断目前最前沿的热点都在做什么，哪些方向还留得住一篇扎实论文？",
          en: "I want to target a NeurIPS / ICLR paper in Agentic AI. First assess what top venues are publishing right now and where credible gaps remain.",
        }),
        commandId: "cmd-showcase-decision-1",
        runId: SHOWCASE_ROOT_DECISION,
        offerId: null,
        createdAt: "2026-12-10T08:40:00Z",
      },
      {
        id: `${sessionId}:2`,
        sessionId,
        sequence: 90,
        actorUserId: null,
        role: "assistant",
        content: p(lang, {
          zh: "结合刚刚完成的 47 篇近两年顶会论文扫描，当前 Agentic AI 的核心产出集中在五条主线：\n\n1. **记忆与跨会话持久化**：长程记忆写入容易被恶意样本污染（MINJA / MemoryGraft），但尚缺统一的轻量化防御基准。\n2. **可靠性与评测统计**：主流 OSWorld / SWE-bench 仍偏重单次 pass@1，多次运行的方差与退化规律（pass^k）被严重低估。\n3. **Agentic RL 与环境验证**：后训练增益高度依赖可校验环境，奖励作弊的定量诊断方法仍不成熟。\n4. **多智能体协作边界**：越来越多消融指出，在同等 token 预算下简单单 Agent 经常反超复杂编排。\n\n我已经整理出 5 个可执行决策方案并附上利弊权衡，请直接在下方选择下一步深挖的主线。",
          en: "From our scan of 47 recent NeurIPS/ICLR/ICML papers, active Agentic AI work clusters around four fronts:\n\n1. **Persistent memory & poisoning defense**: Long-horizon memory stores are highly vulnerable to indirect injection (MINJA / MemoryGraft), yet lack a unified lightweight defense benchmark.\n2. **Reliability statistics**: OSWorld and SWE-bench reporting still centers on single-shot pass@1, masking multi-run variance (`pass^k`).\n3. **Agentic RL verifier quality**: Post-training gains hinge on environment fidelity and reward-hacking resistance.\n4. **Multi-agent boundaries**: Token-budgeted ablations increasingly show simple single-agent loops rivaling complex orchestration.\n\nSelect your preferred direction below to kick off benchmark design and scoping.",
        }),
        commandId: null,
        runId: SHOWCASE_ROOT_DECISION,
        offerId: SHOWCASE_OFFER_DECISION,
        createdAt: "2026-12-10T09:14:20Z",
      },
    ];
  }

  if (sessionId === SHOWCASE_HITL_PERMISSION_ID) {
    return [
      {
        id: `${sessionId}:1`,
        sessionId,
        sequence: 1,
        actorUserId: "demo-researcher",
        role: "user",
        content: p(lang, {
          zh: "按照冻结好的记忆投毒攻防协议，准备好 5 组基线的 3 种子全量评测脚本并提交到集群跑完。",
          en: "Prepare the 5-baseline, 3-seed evaluation suite for our frozen memory-poisoning protocol and submit it to the GPU cluster.",
        }),
        commandId: "cmd-showcase-perm-1",
        runId: SHOWCASE_ROOT_PERMISSION,
        offerId: null,
        createdAt: "2026-12-10T08:00:00Z",
      },
      {
        id: `${sessionId}:2`,
        sessionId,
        sequence: 90,
        actorUserId: null,
        role: "assistant",
        content: p(lang, {
          zh: "实验设计节点已完成 `configs/eval_protocol.yaml` 校验与作业脚本生成，所有路径与随机种子均已锁定。因为本次属于高算力外部集群提交，需要你的明确授权才能正式入队。",
          en: "The experiment design node validated `configs/eval_protocol.yaml` and generated the cluster job script with locked seeds. Because this submits a paid cluster job, please authorize below.",
        }),
        commandId: null,
        runId: SHOWCASE_ROOT_PERMISSION,
        offerId: SHOWCASE_OFFER_PERMISSION,
        createdAt: "2026-12-10T08:35:12Z",
      },
    ];
  }

  return null;
}

function makeRootRun(
  projectId: string,
  sessionId: string,
  runId: string,
  view: ResearchRun["view"],
  status: string,
): RunDetailResponse {
  return {
    run: {
      id: runId,
      tenantId: "demo-tenant",
      workspaceId: `ws-${projectId}`,
      projectId,
      sessionId,
      parentRunId: null,
      nodeType: "orchestrator",
      status,
      usage: usage(42000, 1.05),
      retryCount: 0,
      createdAt: "2026-12-10T09:10:00Z",
      updatedAt: "2026-12-10T09:42:00Z",
      startedAt: "2026-12-10T09:10:01Z",
      endedAt: null,
      summary: null,
      view,
    },
    attempts: [],
    eventCount: 40,
  };
}

export function showcaseRunBundle(
  projectId: string,
  sessionId: string,
  runId: string,
  lang: Language,
): { detail: RunDetailResponse; events: ExecutionEvent[] } | undefined {
  if (sessionId === SHOWCASE_LIVE_CHILD_ID && runId === SHOWCASE_ROOT_LIVE) {
    const detail = makeRootRun(
      projectId,
      sessionId,
      SHOWCASE_ROOT_LIVE,
      {
        phase: "alive",
        waitingOn: null,
        outcome: null,
        error: null,
        canStop: true,
        runId: SHOWCASE_ROOT_LIVE,
        label: p(lang, { zh: "运行中", en: "Running" }),
        since: "2026-12-10T09:10:00Z",
      },
      "running",
    );
    const events: ExecutionEvent[] = [
      evt(projectId, sessionId, 2, "2026-12-10T09:10:01Z", "run.started", { nodeType: "orchestrator" }, { runId: SHOWCASE_ROOT_LIVE }),
      // 4 quiet root workspace read/prep calls -> collapsed into a single subtle pill
      evt(projectId, sessionId, 3, "2026-12-10T09:10:02Z", "tool.started", { toolCallId: "root-t1", toolName: "list_files", arguments: { path: "." } }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 4, "2026-12-10T09:10:03Z", "tool.completed", { toolCallId: "root-t1", toolName: "list_files", resultStatus: "success", resultSummary: "reports/, scripts/, data/" }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 5, "2026-12-10T09:10:04Z", "tool.started", { toolCallId: "root-t2", toolName: "read_file", arguments: { path: "README.md" } }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 6, "2026-12-10T09:10:05Z", "tool.completed", { toolCallId: "root-t2", toolName: "read_file", resultStatus: "success", resultSummary: "Project scope and target venues" }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 7, "2026-12-10T09:10:06Z", "tool.started", { toolCallId: "root-t3", toolName: "read_file", arguments: { path: "data/benchmark_sources.json" } }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 8, "2026-12-10T09:10:07Z", "tool.completed", { toolCallId: "root-t3", toolName: "read_file", resultStatus: "success", resultSummary: "16 benchmark URLs loaded" }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 9, "2026-12-10T09:10:07Z", "tool.started", { toolCallId: "root-t4", toolName: "read_file", arguments: { path: "notes/venue_deadlines.md" } }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 10, "2026-12-10T09:10:08Z", "tool.completed", { toolCallId: "root-t4", toolName: "read_file", resultStatus: "success", resultSummary: "NeurIPS / ICLR / ICML schedule" }, { runId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 11, "2026-12-10T09:10:09Z", "orchestrator.said", {
        text: p(lang, {
          zh: "我先核对当前工作区材料，再依次派出「文献调研」做近两年顶会全景扫描，随后由「分析」独立复算主流榜单的多轮置信区间。",
          en: "I will first inspect the workspace materials, dispatch Literature to map recent top-venue work, and then have Analysis independently recompute multi-run benchmark confidence intervals.",
        }),
        aboutNodeType: "literature",
      }, { runId: SHOWCASE_ROOT_LIVE }),

      // Child 1: Completed Literature node (includes 1 self-healed tool.failed that should NOT surface as an ugly error banner!)
      evt(projectId, sessionId, 12, "2026-12-10T09:10:10Z", "run.started", { nodeType: "literature" }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 13, "2026-12-10T09:10:11Z", "step.started", { stepId: "step-lit-1", title: "literature" }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE, rawEvent: "subagent_call_start" }),
      evt(projectId, sessionId, 14, "2026-12-10T09:10:15Z", "agent.message", {
        stepId: "step-lit-1",
        turn: 1,
        text: p(lang, {
          zh: "先按 NeurIPS / ICLR / ICML 三个顶会检索 2024–2026 年 Agentic AI 相关论文，重点筛出记忆安全、多轮可靠性与环境验证三类实证工作。",
          en: "Scanning 2024-2026 NeurIPS, ICLR, and ICML papers on Agentic AI, focusing on memory safety, multi-run reliability, and verifier quality.",
        }),
      }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 15, "2026-12-10T09:10:20Z", "tool.started", { stepId: "step-lit-1", toolCallId: "lit-t1", toolName: "search_papers", arguments: { query: "agentic AI memory poisoning benchmark NeurIPS ICLR" } }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      // Self-healed transient tool failure (next call succeeds -> must NOT produce an alarming failure card!)
      evt(projectId, sessionId, 16, "2026-12-10T09:10:24Z", "tool.failed", { stepId: "step-lit-1", toolCallId: "lit-t1", toolName: "search_papers", errorCode: "rate_limited", errorMessage: "HTTP 429 from semantic scholar mirror; retrying fallback", retryable: true }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 17, "2026-12-10T09:10:28Z", "tool.started", { stepId: "step-lit-1", toolCallId: "lit-t2", toolName: "search_papers", arguments: { query: "LLM agent long-horizon memory attack defense evaluation" } }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 18, "2026-12-10T09:10:36Z", "tool.completed", { stepId: "step-lit-1", toolCallId: "lit-t2", toolName: "search_papers", resultStatus: "success", resultSummary: "Retrieved 47 peer-reviewed papers and benchmarks" }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 19, "2026-12-10T09:10:42Z", "tool.started", { stepId: "step-lit-1", toolCallId: "lit-t3", toolName: "write_file", arguments: { path: "reports/survey_report.md" } }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 20, "2026-12-10T09:10:45Z", "tool.completed", { stepId: "step-lit-1", toolCallId: "lit-t3", toolName: "write_file", resultStatus: "success", resultSummary: "Saved reports/survey_report.md (184 lines)" }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 21, "2026-12-10T09:10:46Z", "workspace.changed", {
        tool: "write_file",
        filesChanged: 2,
        additions: 248,
        deletions: 0,
        files: [
          { path: "reports/survey_report.md", additions: 184, deletions: 0, status: "added" },
          { path: "reports/paper_matrix.csv", additions: 64, deletions: 0, status: "added" },
        ],
        internalOnly: false,
      }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 22, "2026-12-10T09:10:50Z", "agent.message", {
        stepId: "step-lit-1",
        turn: 2,
        text: p(lang, {
          zh: "已完成 47 篇近两年顶会论文横向梳理，锁定「跨会话记忆投毒防御」与「多轮可靠性方差审计」两条高杠杆可复现缺口，完整矩阵已写入 reports/survey_report.md。",
          en: "Completed a 47-paper comparative scan across NeurIPS/ICLR/ICML, isolating two high-leverage reproducible gaps: cross-session memory poisoning defense and multi-run reliability variance audits.",
        }),
      }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 23, "2026-12-10T09:10:52Z", "step.completed", {
        stepId: "step-lit-1",
        summary: p(lang, {
          zh: "已完成 47 篇近两年顶会论文横向梳理，锁定「跨会话记忆投毒防御」与「多轮可靠性方差审计」两条可复现缺口。",
          en: "Scanned 47 recent top-venue papers and isolated two reproducible gaps: memory poisoning defense and multi-run reliability variance.",
        }),
      }, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 24, "2026-12-10T09:10:53Z", "run.completed", {}, { runId: SHOWCASE_CHILD_LIT, parentRunId: SHOWCASE_ROOT_LIVE }),

      // Elevated Deliverable Card
      evt(projectId, sessionId, 25, "2026-12-10T09:10:55Z", "artifact.created", {
        artifactId: "art-showcase-survey-1",
        name: p(lang, { zh: "Agentic AI 顶会前沿扫描报告（47 篇论文矩阵）", en: "Agentic AI Frontier Survey (47-Paper Matrix)" }),
        artifactType: "text/markdown",
        version: 1,
      }, { runId: SHOWCASE_ROOT_LIVE }),

      // Orchestrator bridge narration before dispatching Analysis
      evt(projectId, sessionId, 26, "2026-12-10T09:11:02Z", "orchestrator.said", {
        text: p(lang, {
          zh: "文献扫描已锁定两条最有把握的缺口。接下来派出「分析」节点，独立拉取 13 篇主流基准论文的原始评测日志，复算 5,000 次 bootstrap 置信区间与 pass^k 衰减曲线。",
          en: "Literature scanning narrowed down two high-confidence gaps. Next, Analysis is pulling raw benchmark logs from 13 papers to compute 5,000-sample bootstrap confidence intervals and pass^k decay curves.",
        }),
        aboutNodeType: "analysis",
      }, { runId: SHOWCASE_ROOT_LIVE }),

      // Child 2: Actively Running Analysis node (shows headline, live pulsing tool, progress meta, 2-step milestone trail!)
      evt(projectId, sessionId, 27, "2026-12-10T09:11:05Z", "run.started", { nodeType: "analysis" }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 28, "2026-12-10T09:11:06Z", "step.started", { stepId: "step-analysis-1", title: "analysis" }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE, rawEvent: "subagent_call_start" }),
      evt(projectId, sessionId, 29, "2026-12-10T09:11:12Z", "agent.message", {
        stepId: "step-analysis-1",
        turn: 1,
        text: p(lang, {
          zh: "已拉取 OSWorld、SWE-bench Verified 与 τ-bench 官方评测日志并统一任务口径。",
          en: "Fetched official evaluation logs for OSWorld, SWE-bench Verified, and tau-bench under a unified task schema.",
        }),
      }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 30, "2026-12-10T09:11:20Z", "tool.started", { stepId: "step-analysis-1", toolCallId: "ana-t1", toolName: "execute_python", arguments: { code: "import pandas as pd\n# unify benchmark logs" } }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 31, "2026-12-10T09:11:28Z", "tool.completed", { stepId: "step-analysis-1", toolCallId: "ana-t1", toolName: "execute_python", resultStatus: "success", resultSummary: "Parsed 16 benchmark tables (14,280 trajectories)" }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 32, "2026-12-10T09:11:36Z", "agent.message", {
        stepId: "step-analysis-1",
        turn: 2,
        text: p(lang, {
          zh: "已剔除 3 篇未公开多次随机种子原始数据的论文，保留 13 篇可独立复算样本。",
          en: "Filtered out 3 papers missing per-seed raw outcomes, retaining 13 reproducible multi-run studies.",
        }),
      }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 33, "2026-12-10T09:11:42Z", "workspace.changed", {
        tool: "write_file",
        filesChanged: 2,
        additions: 142,
        deletions: 0,
        files: [
          { path: "scripts/verify_benchmark_ci.py", additions: 96, deletions: 0, status: "added" },
          { path: "data/normalized_trajectories.parquet", additions: 46, deletions: 0, status: "added" },
        ],
        internalOnly: false,
      }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
      evt(projectId, sessionId, 34, "2026-12-10T09:11:50Z", "agent.message", {
        stepId: "step-analysis-1",
        turn: 3,
        text: p(lang, {
          zh: "正在独立复算 13 篇基准论文的 95% Bootstrap 置信区间，交叉核验单次 pass@1 与 pass^5 方差衰减。",
          en: "Recomputing 95% bootstrap confidence intervals across 13 benchmark papers to audit pass@1 vs. pass^5 variance decay.",
        }),
      }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
      // Active in-flight tool!
      evt(projectId, sessionId, 35, "2026-12-10T09:11:54Z", "tool.started", {
        stepId: "step-analysis-1",
        toolCallId: "ana-t2",
        toolName: "run_bash",
        arguments: {
          title: "verify_benchmark_ci.py --n-boot 5000",
          command: "python scripts/verify_benchmark_ci.py --n-boot 5000 --metrics pass_at_1,pass_pow_5",
        },
      }, { runId: SHOWCASE_CHILD_ANALYSIS, parentRunId: SHOWCASE_ROOT_LIVE }),
    ];
    return { detail, events };
  }

  if (sessionId === SHOWCASE_HITL_DECISION_ID && runId === SHOWCASE_ROOT_DECISION) {
    const detail = makeRootRun(
      projectId,
      sessionId,
      SHOWCASE_ROOT_DECISION,
      {
        phase: "alive",
        waitingOn: { kind: "human" },
        outcome: null,
        error: null,
        canStop: true,
        runId: SHOWCASE_ROOT_DECISION,
        label: p(lang, { zh: "等待你的回复", en: "Needs your answer" }),
        since: "2026-12-10T09:14:20Z",
      },
      "waiting_human",
    );
    const events: ExecutionEvent[] = [
      evt(projectId, sessionId, 2, "2026-12-10T08:40:02Z", "run.started", { nodeType: "orchestrator" }, { runId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 3, "2026-12-10T08:40:05Z", "orchestrator.said", {
        text: p(lang, {
          zh: "我先派出「文献调研」节点，围绕 NeurIPS / ICLR / ICML 近两年录用趋势做一次系统扫描，整理出可落地的选题方向后再交给你拍板。",
          en: "I will dispatch Literature to systematically scan recent NeurIPS / ICLR / ICML trends and return concrete candidate directions for your decision.",
        }),
        aboutNodeType: "literature",
      }, { runId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 4, "2026-12-10T08:40:08Z", "run.started", { nodeType: "literature" }, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 5, "2026-12-10T08:40:09Z", "step.started", { stepId: "step-dec-lit-1", title: "literature" }, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION, rawEvent: "subagent_call_start" }),
      evt(projectId, sessionId, 6, "2026-12-10T08:40:20Z", "tool.started", { stepId: "step-dec-lit-1", toolCallId: "dec-lit-t1", toolName: "search_papers", arguments: { query: "Agentic AI NeurIPS ICLR ICML 2025 2026 benchmark memory reliability" } }, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 7, "2026-12-10T08:40:32Z", "tool.completed", { stepId: "step-dec-lit-1", toolCallId: "dec-lit-t1", toolName: "search_papers", resultStatus: "success", resultSummary: "47 papers indexed across 4 tracks" }, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 8, "2026-12-10T08:40:40Z", "workspace.changed", {
        tool: "write_file",
        filesChanged: 1,
        additions: 215,
        deletions: 0,
        files: [{ path: "reports/agentic_ai_frontier_scan.md", additions: 215, deletions: 0, status: "added" }],
        internalOnly: false,
      }, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 9, "2026-12-10T08:40:48Z", "agent.message", {
        stepId: "step-dec-lit-1",
        turn: 1,
        text: p(lang, {
          zh: "已汇总 47 篇近两年顶会核心论文，对比出 4 条避开大模型算力军备竞赛的切入缺口，并给出复现成本与风险排序。",
          en: "Synthesized 47 top-venue papers into 4 research gaps outside brute-force pretraining, ranked by reproducibility and risk.",
        }),
      }, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 10, "2026-12-10T08:40:50Z", "step.completed", {
        stepId: "step-dec-lit-1",
        summary: p(lang, {
          zh: "完成 47 篇 Agentic AI 顶会论文对比，提炼 4 条可复现切入方向与利弊排序。",
          en: "Compared 47 Agentic AI top-venue papers and extracted 4 reproducible candidate directions with trade-offs.",
        }),
      }, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION }),
      evt(projectId, sessionId, 11, "2026-12-10T08:40:52Z", "run.completed", {}, { runId: SHOWCASE_CHILD_DECISION_LIT, parentRunId: SHOWCASE_ROOT_DECISION }),
    ];
    return { detail, events };
  }

  if (sessionId === SHOWCASE_HITL_PERMISSION_ID && runId === SHOWCASE_ROOT_PERMISSION) {
    const detail = makeRootRun(
      projectId,
      sessionId,
      SHOWCASE_ROOT_PERMISSION,
      {
        phase: "alive",
        waitingOn: { kind: "permission" },
        outcome: null,
        error: null,
        canStop: true,
        runId: SHOWCASE_ROOT_PERMISSION,
        label: p(lang, { zh: "等待授权", en: "Needs approval" }),
        since: "2026-12-10T08:35:12Z",
      },
      "waiting_permission",
    );
    const events: ExecutionEvent[] = [
      evt(projectId, sessionId, 2, "2026-12-10T08:00:02Z", "run.started", { nodeType: "orchestrator" }, { runId: SHOWCASE_ROOT_PERMISSION }),
      evt(projectId, sessionId, 3, "2026-12-10T08:00:05Z", "run.started", { nodeType: "experiment" }, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION }),
      evt(projectId, sessionId, 4, "2026-12-10T08:00:06Z", "step.started", { stepId: "step-perm-exp-1", title: "experiment" }, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION, rawEvent: "subagent_call_start" }),
      evt(projectId, sessionId, 5, "2026-12-10T08:00:18Z", "tool.started", { stepId: "step-perm-exp-1", toolCallId: "perm-t1", toolName: "write_file", arguments: { path: "configs/eval_protocol.yaml" } }, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION }),
      evt(projectId, sessionId, 6, "2026-12-10T08:00:22Z", "tool.completed", { stepId: "step-perm-exp-1", toolCallId: "perm-t1", toolName: "write_file", resultStatus: "success", resultSummary: "Validated 5 baselines x 3 seeds protocol" }, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION }),
      evt(projectId, sessionId, 7, "2026-12-10T08:00:25Z", "workspace.changed", {
        tool: "write_file",
        filesChanged: 2,
        additions: 118,
        deletions: 0,
        files: [
          { path: "configs/eval_protocol.yaml", additions: 74, deletions: 0, status: "added" },
          { path: "scripts/run_memory_defense_suite.sh", additions: 44, deletions: 0, status: "added" },
        ],
        internalOnly: false,
      }, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION }),
      evt(projectId, sessionId, 8, "2026-12-10T08:00:30Z", "agent.message", {
        stepId: "step-perm-exp-1",
        turn: 1,
        text: p(lang, {
          zh: "已完成 5 组攻防基线与 3 随机种子的冻结配置与 sbatch 脚本校验，等待授权提交至 A100 集群。",
          en: "Validated the frozen 5-baseline x 3-seed configuration and sbatch script; awaiting approval to submit to the A100 cluster.",
        }),
      }, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION }),
      evt(projectId, sessionId, 9, "2026-12-10T08:00:32Z", "step.completed", {
        stepId: "step-perm-exp-1",
        summary: p(lang, {
          zh: "已生成并通过校验：configs/eval_protocol.yaml 与 16 卡集群提交脚本，待审批入队。",
          en: "Generated and validated configs/eval_protocol.yaml and the 16-GPU submission script; ready for approval.",
        }),
      }, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION }),
      evt(projectId, sessionId, 10, "2026-12-10T08:00:34Z", "run.completed", {}, { runId: SHOWCASE_CHILD_PERM_DESIGN, parentRunId: SHOWCASE_ROOT_PERMISSION }),
    ];
    return { detail, events };
  }

  return undefined;
}
