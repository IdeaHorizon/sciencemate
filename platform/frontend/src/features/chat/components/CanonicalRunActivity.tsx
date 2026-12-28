"use client";

import { memo, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  AlertCircle,
  ArrowUpRight,
  Check,
  ChevronRight,
  FileText,
  Loader2,
  RotateCw,
} from "lucide-react";
import type { RunDetailResponse } from "@/lib/api";
import type { ExecutionEvent } from "@/features/execution/lib/execution-event";
import {
  isOpenableChange,
  useWorkspaceFileOpener,
} from "@/features/file-preview/components/WorkspaceFileOpener";
import { useInterfaceSettings } from "@/features/settings/InterfaceSettingsProvider";
import { useRunEvents } from "@/features/execution/hooks/useRuns";
import { ExecutionReadApiError } from "@/features/execution/lib/execution-read-client";
import { ContractViolation } from "@/shared/contract-violation";
import {
  activityForSnapshot,
  type RunActivityDetail,
  type RunActivityNarration,
  type RunActivityStep,
  type RunActivityTool,
  type RunActivitySaid,
  type RunActivityWorkspaceChange,
} from "@/features/execution/lib/run-activity-detail";
import {
  type RunTimelineItem,
  buildChildTimeline,
  buildRunTimeline,
  collapseFinishedToolRuns,
  isDispatchLine,
  saidsAnchoredTo,
  withoutMessageAnchoredSaids,
  conversationOnly,
} from "@/features/execution/lib/run-activity-timeline";
import { parseRunLineage } from "@/features/execution/lib/research-map";
import { shouldShowFailureDrawer, unrecoveredFailedTools } from "@/features/execution/lib/failure-surface";
import { actionCount, childQuickFiles, summarizeChildStep } from "@/features/execution/lib/child-step-summary";
import { GitDiffViewer, type GitDiffStat } from "@/shared/ui";
import { RichText } from "./RichText";
import { activityWindow, canonicalRunAttention, canonicalRunPause, showRunProgress, timelineDraft } from "../lib/canonical-run-activity";
import { PausedRecord } from "./PausedRecord";
import { nodeDisplayName } from "@/features/execution/lib/display-names";
import { ARTIFACT_KIND_LABEL } from "@/features/catalog/lib/kind-label";
import { useT, useLanguage, type Language, type Phrase } from "@/shared/i18n";

const NODE_STATUS_LABELS: Record<RunActivityStep["status"], Phrase> = {
  running: { zh: "进行中", en: "In progress" },
  completed: { zh: "已完成", en: "Completed" },
  incomplete: { zh: "未完成", en: "Incomplete" },
  failed: { zh: "失败", en: "Failed" },
  interrupted: { zh: "已中断", en: "Interrupted" },
};

// 被框架驳回的调用（参数不对、时机不对……）没有执行，助手下一步会自己改 ——
// 叫它「未执行」，与失败卡标题「{动作}：未执行」同一个说法。
function toolStatusLabel(tool: RunActivityTool): Phrase | undefined {
  if (tool.resultStatus === "pause") return { zh: "已请求确认", en: "Confirmation requested" };
  if (tool.resultStatus === "timeout") return { zh: "已超时", en: "Timed out" };
  if (tool.resultStatus === "unknown") return { zh: "结果未确认", en: "Outcome unconfirmed" };
  if (tool.resultStatus === "cancelled") return { zh: "已取消", en: "Cancelled" };
  if (tool.status === "failed") {
    return tool.declined ? { zh: "未执行", en: "Not run" } : { zh: "失败", en: "Failed" };
  }
  if (tool.status === "completed") return undefined;
  if (tool.status === "interrupted") return { zh: "已中断", en: "Interrupted" };
  if (tool.status === "retrying") return { zh: "正在重试", en: "Retrying" };
  return { zh: "运行中", en: "Running" };
}

/** 步骤卡的标题：子节点那一类记的是节点 id（`literature`），换成节点的显示名；别的标题原样。 */
function stepDisplayTitle(title: string | undefined, lang: Language) {
  return title ? nodeDisplayName(title, lang) : undefined;
}

function ToolRecord({ tool, trace }: { tool: RunActivityTool; trace: boolean }) {
  const t = useT();
  const { settings } = useInterfaceSettings();
  const label = toolStatusLabel(tool);
  const outcome = tool.receipt?.issue?.title ?? (label ? t(label) : tool.receipt?.workspace?.title);
  const shouldOpen = tool.status === "running" || tool.status === "retrying"
    || (tool.status === "completed" && !settings.auto_collapse_completed_tools);
  const [open, setOpen] = useState(shouldOpen);
  useEffect(() => setOpen(shouldOpen), [shouldOpen]);
  return (
    <details
      className={`chat-run-tool state-${tool.declined ? "declined" : tool.status}`}
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>
        <span className="chat-run-tool-heading">
          <strong>{tool.title}</strong>
          {trace && tool.technicalName && <code>{tool.technicalName}</code>}
          {outcome && <em>{outcome}</em>}
        </span>
        <ChevronRight className="chat-run-tool-chevron" size={11} />
      </summary>
      <div className="chat-run-tool-body">
        {tool.input && <p><b>{t({ zh: "输入", en: "Input" })}</b><span>{tool.input}</span></p>}
        {tool.receipt?.boundary && (
          <p><b>{t({ zh: "权限", en: "Access" })}</b><span>{tool.receipt.boundary}</span></p>
        )}
        {tool.code && (
          <div className="chat-run-tool-code">
            <b>{t({ zh: "代码", en: "Code" })}</b>
            <pre><code>{tool.code}</code></pre>
          </div>
        )}
        {tool.output && (
          <div className={`chat-run-tool-output ${tool.outputFormat === "terminal" ? "terminal" : "text"}`}>
            <b>{t({ zh: "输出", en: "Output" })}</b>
            {tool.outputFormat === "terminal"
              ? <pre>{tool.output}</pre>
              : <span>{tool.output}</span>}
          </div>
        )}
        {tool.error && (
          <p className="chat-run-tool-error">
            <b>{tool.error.title}</b>
            <span>{tool.error.message}</span>
            <small>{tool.error.recovery}</small>
          </p>
        )}
        {(tool.retryCount > 0 || tool.notices.length > 0) && (
          <div className="chat-run-tool-notices">
            {tool.retryCount > 0 && <span><RotateCw size={9} /> {t({ zh: "已重试 {count} 次", en: "Retried {count} time{s}" }, { count: tool.retryCount, s: tool.retryCount === 1 ? "" : "s" })}</span>}
            {tool.notices.map((notice) => <span key={notice}>{notice}</span>)}
          </div>
        )}
      </div>
    </details>
  );
}

function RetrievalRequest({ text }: { text: string }) {
  const t = useT();
  const [feedback, setFeedback] = useState<"copied" | "manual">();
  return (
    <div className="chat-run-retrieval">
      <button type="button" onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setFeedback("copied");
        } catch {
          setFeedback("manual");
        }
      }}>
        {t({ zh: "复制取回请求", en: "Copy retrieval request" })}
      </button>
      <small role="status">
        {feedback === "copied"
          ? t({ zh: "已复制，发给助手可请求另存。", en: "Copied. Send it to the assistant to request a separate copy." })
          : feedback === "manual"
            ? t({ zh: "请手动复制下方请求。", en: "Copy the request below manually." })
            : t({ zh: "发给助手，请求另存此版本。", en: "Ask the assistant to save this version separately." })}
      </small>
      {feedback === "manual" && <p>{text}</p>}
    </div>
  );
}

/** A later successful command cannot publish a previous candidate. Keep the
 * original receipts available even in summary mode and after the run ends. */
function ExecutionReceipts({ steps }: { steps: RunActivityStep[] }) {
  const t = useT();
  const records = steps.flatMap((step) => step.tools)
    .filter(({ receipt }) => receipt?.issue || (receipt?.workspace && receipt.workspace.status !== "not_requested"))
    .sort((a, b) => a.sequence - b.sequence);
  if (!records.length) return null;
  const unpublished = records.filter((tool) => tool.receipt?.workspace?.unpublished).length;
  const first = records[0].receipt;
  const summary = records.length === 1
    ? first?.issue?.title ?? first?.workspace?.title
    : unpublished
      ? t({ zh: "{count} 次未发布", en: "{count} unpublished batches" }, { count: unpublished })
      : t({ zh: "{count} 条记录", en: "{count} records" }, { count: records.length });
  return (
    <details className="chat-run-failure-history chat-run-receipts">
      <summary>
        <span>{t({ zh: "执行与保存记录", en: "Execution and file history" })}<small>{summary}</small></span>
        <ChevronRight className="chat-run-tool-chevron" size={11} />
      </summary>
      <div>
        {records.map(({ id, receipt }) => {
          const workspace = receipt?.workspace;
          const issue = receipt?.issue;
          return (
            <article key={id}>
              <strong>{issue?.title ?? workspace?.title}</strong>
              {issue && <p>{issue.recovery}</p>}
              {receipt?.boundary && <p>{receipt.boundary}</p>}
              {workspace && issue && !workspace.unpublished && <p>{workspace.title}</p>}
              {workspace?.files.map(({ label, paths }) => (
                <p key={label}>{label} · <code>{paths.join("\n")}</code></p>
              ))}
              {workspace?.revision && (
                <p>{t({ zh: "工作副本版本", en: "Workspace revision" })} · <code>{workspace.revision}</code></p>
              )}
              {workspace?.retrieval && <RetrievalRequest text={workspace.retrieval} />}
            </article>
          );
        })}
      </div>
    </details>
  );
}

/**
 * agent 这一轮写的人话。
 *
 * wangd 试用后的原话：「每一步具体在干啥，我感觉看的一头雾水，它没有告诉这个
 * 用户，我现在干了啥？」—— UI 上原来只有一串工具名（`Search literature —
 * "Christmas pudding"`），而模型第 3 轮就写了"前两轮查得太宽泛，换精准词"。
 * 那句话正好回答"它为什么突然搜圣诞布丁"，只是从来没送到过。
 */
function Narration({ items }: { items: RunActivityNarration[] }) {
  const t = useT();
  if (items.length === 0) return null;
  return (
    <div className="chat-run-narration">
      {items.map((item) => (
        <div key={item.id}>
          {item.turn > 0 && <span className="chat-run-narration-turn">{t({ zh: "第 {turn} 步", en: "Step {turn}" }, { turn: item.turn })}</span>}
          <RichText text={item.text} />
          {item.previewOnly && (
            /* 老 transcript 只存了硬截 500 字的预览且不留截断标记 —— 完不完整
               我们不知道，就如实说"预览"，不加假省略号。 */
            <span className="chat-run-narration-preview" title={t({ zh: "旧版记录只保存了部分内容，可能不完整", en: "Older records kept only part of this text; it may be incomplete" })}>{t({ zh: "预览", en: "Preview" })}</span>
          )}
        </div>
      ))}
    </div>
  );
}

const CHANGE_VERBS: Record<string, Phrase> = {
  added: { zh: "新建", en: "Created" },
  deleted: { zh: "删除", en: "Deleted" },
  renamed: { zh: "重命名", en: "Renamed" },
};
const EDITED: Phrase = { zh: "修改", en: "Edited" };

function OrchestratorSaid({ said, repeats, child, onOpen, narration, workspaceChanges, trace }: {
  said: RunActivitySaid;
  repeats?: number;
  child?: RunActivityStep;
  onOpen?: (target: { nodeType: string; stepId?: string }) => void;
  narration?: RunActivityNarration[];
  workspaceChanges?: RunActivityWorkspaceChange[];
  trace?: boolean;
}) {
  const nodeEntry = isDispatchLine(said, child) && (
    <NodeStatusCard
      step={child}
      nodeType={said.aboutNodeType}
      onOpen={onOpen}
      narration={narration}
      workspaceChanges={workspaceChanges}
      trace={trace}
    />
  );
  if (said.dispatch) return nodeEntry;

  return (
    <>
      <div className={said.repliesToMessageId ? "chat-interject-answer" : "chat-orchestrator-said"}>
        <RichText text={said.text} />
        {repeats && repeats > 1 ? <em>×{repeats}</em> : null}
      </div>
      {nodeEntry}
    </>
  );
}

function InterjectThinking() {
  const t = useT();
  return (
    <p className="chat-interject-receipt" role="status" aria-label={t({ zh: "助手正在处理", en: "The assistant is working on it" })}>
      <span className="chat-thinking-dots" aria-hidden="true">
        <i /><i /><i />
      </span>
    </p>
  );
}

/** deferred 变体：没有活跃待命轮在处理，动态 thinking 会撒谎 —— 安静的事实行。 */
function InterjectDeferred() {
  const t = useT();
  return (
    <p className="chat-interject-receipt" role="status">
      <Check size={12} />{t({ zh: "已发送", en: "Sent" })}</p>
  );
}

const PREP_TOOLS = new Set([
  "read_file",
  "list_files",
  "list_directory",
  "list_workspace_files",
  "write_scratchpad",
  "read_scratchpad",
  "search_files",
  "glob",
  "grep",
  "extract_material",
  "read_tool_result",
  "read_artifact",
]);

/**
 * 「Ran N commands」—— 跑完的连续内部操作收束成极轻的一行，不打断研究结论阅读。
 * 若整批都是读文件/查阅材料类准备操作，直接说「查阅了 N 项研究材料」；否则说
 * 「已完成 N 项内部操作」。
 */
function RanCommands({ tools, trace }: { tools: RunActivityTool[]; trace: boolean }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const allPrep = tools.length > 0 && tools.every((tool) => tool.technicalName && PREP_TOOLS.has(tool.technicalName));
  return (
    <details
      className="chat-run-commands"
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>
        <span>
          {tools.some((tool) => tool.status !== "completed" || (tool.resultStatus && tool.resultStatus !== "success"))
            ? t({ zh: "{count} 项操作记录", en: "{count} recorded actions" }, { count: tools.length })
            : allPrep
            ? t({ zh: "查阅了 {count} 项工作区材料", en: "Reviewed {count} workspace items" }, { count: tools.length })
            : t({ zh: "已完成 {count} 项内部操作", en: "Completed {count} internal actions" }, { count: tools.length })}
        </span>
        <ChevronRight className="chat-run-tool-chevron" size={11} />
      </summary>
      <div className="chat-run-commands-body">
        {tools.map((tool) => <ToolRecord key={tool.id} tool={tool} trace={trace} />)}
      </div>
    </details>
  );
}

/**
 * "Edited research_state.py +19 -4" —— 一次工具调用对 Project 文件的改动，
 * 内联在它发生的位置（2026-08-17 用户以 Claude Code 的内联卡为范本点名要的
 * 形态），点开是这一次改动的 diff 正文。
 *
 * 卡片只说"这一次"。它此前报的是整个节点目录对 HEAD 的累计改动 —— 写了 6 个
 * 文件的那一步会显示 "Edited 14 files +1869"，因为上一步的 8 个文件仍然是脏
 * 的、被整个又数了一遍。行数与正文现在同一个口径（采集端 tree↔tree），不会
 * 出现"数字说 14 个文件、正文只有 6 个"这种两份真相。
 */
function WorkspaceChangeRecord({ change }: { change: RunActivityWorkspaceChange }) {
  const t = useT();
  const openFile = useWorkspaceFileOpener();
  const counts = (additions?: number, deletions?: number) => (
    <>
      {typeof additions === "number" && <em className="add">+{additions}</em>}
      {typeof deletions === "number" && <em className="del">-{deletions}</em>}
    </>
  );
  /**
   * 文件名从死文本变成可点 —— 这是"节点产出的图/论文在对话里打得开"的那一步。
   *
   * 产出发生在**它发生的位置**已经有一行记录（"Created fig1.png"），此前那行
   * 只是文本：一张刚画出来的图，界面上唯一的痕迹就是这个名字。现在点它就在
   * 右栏画出来。
   */
  const fileName = (path: string, status?: string, display: "basename" | "full" = "basename") => {
    // 单文件那行显示文件名（路径在 title 里），多文件清单显示完整路径 ——
    // 清单里一堆同名的 `main.tex` 分不出是哪个节点的。
    const label = <code title={path}>{display === "full" ? path : path.split("/").at(-1)}</code>;
    if (!openFile || !isOpenableChange(status)) return label;
    return (
      <button
        type="button"
        className="chat-run-file-open"
        onClick={(event) => {
          // details/summary 里：不拦的话点文件名会顺带把折叠块开合一次。
          event.preventDefault();
          event.stopPropagation();
          openFile(path);
        }}
        title={t({ zh: `在右栏打开 ${path}`, en: `Open ${path} in the side panel` })}
      >
        {label}
      </button>
    );
  };
  const single = change.files.length === 1 ? change.files[0] : undefined;
  const headline = single ? (
    <span>
      {t(CHANGE_VERBS[single.status ?? ""] ?? EDITED)}{" "}
      {fileName(single.path, single.status)}
      {counts(single.additions ?? change.additions, single.deletions ?? change.deletions)}
    </span>
  ) : (
    <span>
      {t({ zh: "修改了 {count} 个文件", en: "Edited {count} file{s}" }, { count: change.filesChanged, s: change.filesChanged === 1 ? "" : "s" })}
      {counts(change.additions, change.deletions)}
    </span>
  );

  if (!change.patch) {
    // 这条事件是修复前落的库，没有正文。多文件仍可展开看文件清单（它有的
    // 全部），单文件就是一行 —— 绝不画一个点开是空的箭头。
    if (!single) {
      return (
        <details className="chat-run-workspace-change">
          <summary>{headline}<ChevronRight className="chat-run-tool-chevron" size={11} /></summary>
          <ul>
            {change.files.map((file) => (
              <li key={file.path}>
                {fileName(file.path, file.status, "full")}
                {counts(file.additions, file.deletions)}
              </li>
            ))}
          </ul>
        </details>
      );
    }
    return <div className="chat-run-workspace-change">{headline}</div>;
  }

  const stats: Record<string, GitDiffStat> = Object.fromEntries(
    change.files.map((file) => [
      file.path,
      { additions: file.additions, deletions: file.deletions, status: file.status },
    ]),
  );
  return (
    <details className="chat-run-workspace-change has-diff">
      <summary>{headline}<ChevronRight className="chat-run-tool-chevron" size={11} /></summary>
      <GitDiffViewer patch={change.patch} truncated={change.patchTruncated} stats={stats} compact />
    </details>
  );
}

export function ToolGroup({
  step,
  trace,
  narration = [],
  workspaceChanges = [],
  defaultOpen,
}: {
  step: RunActivityStep;
  trace: boolean;
  narration?: RunActivityNarration[];
  workspaceChanges?: RunActivityWorkspaceChange[];
  defaultOpen?: boolean;
}) {
  const t = useT();
  const lang = useLanguage();
  const { settings } = useInterfaceSettings();
  // 主对话流中在跑的子节点默认收起，避免把调度器正文淹没；右栏「当前」页签可传
  // defaultOpen={true}，让用户切去检查正在运行的节点时一眼看到实时轨迹。
  const shouldOpen = defaultOpen
    ?? (step.status === "completed" && !settings.auto_collapse_completed_steps);
  const [open, setOpen] = useState(shouldOpen);
  useEffect(() => setOpen(shouldOpen), [shouldOpen]);
  const recordedTitle = step.title && !step.title.toLowerCase().endsWith(" activity")
    ? stepDisplayTitle(step.title, lang)
    : undefined;
  const title = recordedTitle
    ?? (step.kind === "child"
      ? t({ zh: "研究步骤", en: "Research step" })
      : t({ zh: "研究活动", en: "Research activity" }));
  // 组内也按发生顺序交错：这句话解释的就是紧随其后的那次调用，隔开就白说了。
  const timeline = buildChildTimeline(step, narration, workspaceChanges);
  return (
    <details
      className={`chat-run-tool-group state-${step.status}`}
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>
        <span className="chat-run-tool-group-heading">
          {step.status === "running" && <Loader2 className="spin" size={11} />}
          <strong>{title}</strong>
          <small>
            {/* 「完成 · Interrupted」自相矛盾 —— 被打断就是被打断，用同一张
                状态词表说话（2026-08-18 实测右栏显示成「完成 · Interrupted」）。*/}
            {t(NODE_STATUS_LABELS[step.status])}
            {step.deliveryOutcomeLabel ? ` · ${step.deliveryOutcomeLabel}` : ""}
            {` · ${actionCount(step.tools.length, lang)}`}
          </small>
        </span>
        <ChevronRight className="chat-run-tool-chevron" size={11} />
      </summary>
      <div className="chat-run-tool-group-body">
        {step.summary && <p>{step.summary}</p>}
        {timeline.map((item) => {
          if (item.kind === "narration") return <Narration key={item.narration.id} items={[item.narration]} />;
          if (item.kind === "workspace") return <WorkspaceChangeRecord key={item.change.id} change={item.change} />;
          return <ToolRecord key={item.tool.id} tool={item.tool} trace={trace} />;
        })}
      </div>
    </details>
  );
}

function StepSummaryRecord({ step }: { step: RunActivityStep }) {
  const t = useT();
  const lang = useLanguage();
  const recordedTitle = step.title && !step.title.toLowerCase().endsWith(" activity")
    ? stepDisplayTitle(step.title, lang)
    : undefined;
  return (
    <div className={`chat-run-step-summary state-${step.status}`}>
      {step.status === "running" && <Loader2 className="spin" size={10} />}
      {step.status === "failed" && <AlertCircle size={10} />}
      <span>
        <strong>{recordedTitle ?? (step.kind === "child" ? t({ zh: "研究步骤", en: "Research step" }) : t({ zh: "研究活动", en: "Research activity" }))}</strong>
        <small>{step.summary ?? (step.status === "completed"
          ? t({ zh: "{count} 个操作，已完成", en: "{count} action{s}, completed" }, { count: step.tools.length, s: step.tools.length === 1 ? "" : "s" })
          : actionCount(step.tools.length, lang))}</small>
      </span>
    </div>
  );
}

/**
 * 「技术细节」只能有一个。
 *
 * 2026-08-12 实测：run 级失败的原文单独开了一个 `<details>`，紧挨着这个本来就
 * 叫「技术细节」的折叠区 —— 页面上**连着两个同名的抽屉**，用户得两个
 * 都点开才知道哪个装着自己要的东西。
 *
 * 出错时"细节在哪"必须只有一个答案：run 级的原因排最前（它是这次失败的**根**），
 * 失败的动作跟在后面（那是过程）。
 */
function FailedToolHistory({
  tools,
  steps,
  failure,
}: {
  tools: RunActivityTool[];
  steps: RunActivityStep[];
  failure?: { detail?: string; reference?: string };
}) {
  const t = useT();
  const lang = useLanguage();
  const count = tools.length + steps.length;
  if (count === 0 && !failure?.detail) return null;
  const label = count > 0
    ? t({ zh: "{count} 个操作失败", en: "{count} failed action{s}" }, { count, s: count === 1 ? "" : "s" })
    : t({ zh: "执行失败", en: "Run failed" });
  return (
    <details className="chat-run-failure-history">
      <summary>
        <span>{t({ zh: "技术细节", en: "Technical details" })}<small>{label}</small></span>
        <ChevronRight className="chat-run-tool-chevron" size={11} />
      </summary>
      <div>
        {failure?.detail && (
          <article className="chat-run-failure-raw">
            <strong>{t({ zh: "失败原因", en: "Failure reason" })}</strong>
            <pre>{failure.detail}</pre>
            {failure.reference && <small>{t({ zh: "参考编号：", en: "Reference: " })}<code>{failure.reference}</code></small>}
          </article>
        )}
        {tools.map((tool) => (
          <article key={tool.id}>
            <strong>{tool.title}</strong>
            {tool.error && <><p>{tool.error.message}</p><small>{tool.error.recovery}</small></>}
          </article>
        ))}
        {steps.map((step) => (
          <article key={step.id}>
            <strong>{stepDisplayTitle(step.title, lang) ?? t({ zh: "研究步骤", en: "Research step" })}</strong>
            <p>{t({ zh: "这一步在产生可用结果前就结束了。", en: "This research step ended before producing a usable result." })}</p>
          </article>
        ))}
        <a href="?view=execution">{t({ zh: "在执行历史中查看原始记录", en: "View the raw record in Execution history" })}</a>
      </div>
    </details>
  );
}

// Keep child prose attached to its dispatch, inside the activity drawer.
function NodeStatusCard({
  step,
  nodeType,
  onOpen,
  narration = [],
  workspaceChanges = [],
  trace = false,
}: {
  step?: RunActivityStep;
  nodeType?: string;
  onOpen?: (target: { nodeType: string; stepId?: string }) => void;
  narration?: RunActivityNarration[];
  workspaceChanges?: RunActivityWorkspaceChange[];
  trace?: boolean;
}) {
  const t = useT();
  const lang = useLanguage();
  const openFile = useWorkspaceFileOpener();
  const [expanded, setExpanded] = useState(false);

  const type = (step?.runId && parseRunLineage(step.runId)?.nodeType) || nodeType || step?.title || "research";
  const name = nodeDisplayName(type, lang);
  const status = step?.status;
  const summary = useMemo(
    () => summarizeChildStep(step, narration, workspaceChanges, lang),
    [step, narration, workspaceChanges, lang],
  );
  const childTimeline = useMemo(
    () => (step && expanded ? collapseFinishedToolRuns(buildChildTimeline(step, narration, workspaceChanges)) : []),
    [step, expanded, narration, workspaceChanges],
  );

  const canExpand = summary.hasDetails;
  const openThisRun = step && onOpen ? () => onOpen({ nodeType: type, stepId: step.id }) : undefined;

  const metaParts: string[] = [
    status ? t(NODE_STATUS_LABELS[status]) : t({ zh: "已派发", en: "Dispatched" }),
  ];
  if (step?.deliveryOutcomeLabel) metaParts.push(step.deliveryOutcomeLabel);
  if (step?.resumed) metaParts.push(t({ zh: "续跑", en: "Resumed" }));
  if (summary.actionCount) metaParts.push(actionCount(summary.actionCount, lang));
  if (summary.changedFileCount > 0 && (status === "completed" || expanded)) {
    metaParts.push(
      t(
        { zh: "{count} 个文件", en: "{count} file{s}" },
        { count: summary.changedFileCount, s: summary.changedFileCount === 1 ? "" : "s" },
      ),
    );
  }

  const className = `chat-run-node-card state-${status ?? "dispatched"}${expanded ? " is-expanded" : ""}`;
  const hasUnmetDelivery = Boolean(step?.deliveryOutcomeLabel);
  const statusGlyph = status === "completed" && !hasUnmetDelivery
    ? <Check size={14} className="chat-run-node-glyph" aria-hidden />
    : status === "failed" || status === "incomplete" || hasUnmetDelivery
      ? <AlertCircle size={14} className="chat-run-node-glyph" aria-hidden />
      : <span className="chat-said-node-dot" aria-hidden />;

  // Truly pending dispatch with no child execution yet: quiet compact line.
  if (!step) {
    return (
      <div className={className}>
        <div className="chat-run-node-bar">
          {statusGlyph}
          <span className="chat-run-node-content">
            <span className="chat-run-node-heading">
              <strong>{name}</strong>
              <small>{metaParts.join(" · ")}</small>
            </span>
          </span>
        </div>
      </div>
    );
  }

  const headerContent = (
    <>
      {statusGlyph}
      <span className="chat-run-node-content">
        <span className="chat-run-node-heading">
          <strong>{name}</strong>
          <small>{metaParts.join(" · ")}</small>
        </span>
        {summary.headline && (
          <span
            className="chat-run-node-description"
            aria-live={status === "running" ? "polite" : undefined}
          >
            {summary.headline}
          </span>
        )}
        {step.issue && <span className="chat-run-node-issue">{step.issue}</span>}
      </span>
    </>
  );

  const quickFiles = !expanded && status === "completed" && !hasUnmetDelivery
    ? childQuickFiles(summary.meaningfulFiles, isOpenableChange)
    : [];

  return (
    <div className={className}>
      <div className="chat-run-node-bar">
        {canExpand ? (
          <button
            type="button"
            className="chat-run-node-toggle"
            aria-expanded={expanded}
            onClick={() => setExpanded((current) => !current)}
            title={expanded
              ? t({ zh: "收起节点过程", en: "Collapse node activity" })
              : t({ zh: "展开查看子节点过程与结论", en: "Expand to inspect child node progress and details" })}
          >
            {headerContent}
            <ChevronRight className="chat-run-node-chevron" size={14} aria-hidden />
          </button>
        ) : openThisRun ? (
          <button
            type="button"
            className="chat-run-node-toggle"
            onClick={openThisRun}
            title={t({ zh: "查看本次节点执行详情", en: "View details for this node run" })}
          >
            {headerContent}
            <ChevronRight className="chat-run-node-arrow" size={14} aria-hidden />
          </button>
        ) : (
          <div className="chat-run-node-toggle">{headerContent}</div>
        )}
        {canExpand && openThisRun && (
          <button
            type="button"
            className="chat-run-node-inspect"
            onClick={openThisRun}
            aria-label={t({ zh: "查看这一步的执行过程", en: "Inspect in Run details panel" })}
            title={t({ zh: "查看这一步的执行过程", en: "Inspect in Run details panel" })}
          >
            <ArrowUpRight size={13} aria-hidden />
          </button>
        )}
      </div>

      {quickFiles.length > 0 && (
        <div className="chat-run-node-files">
          {quickFiles.map((file) => (
            openFile ? (
              <button
                key={file.path}
                type="button"
                className="chat-run-node-file-chip"
                onClick={() => openFile(file.path)}
                title={t({ zh: `在右栏打开 ${file.path}`, en: `Open ${file.path} in the side panel` })}
              >
                <FileText size={11} aria-hidden />
                <span>{file.basename}</span>
              </button>
            ) : (
              <span key={file.path} className="chat-run-node-file-chip is-static" title={file.path}>
                <FileText size={11} aria-hidden />
                <span>{file.basename}</span>
              </span>
            )
          ))}
        </div>
      )}

      {expanded && (
        <div className="chat-run-node-drawer">
          {step.summary && <p className="chat-run-node-drawer-summary">{step.summary}</p>}
          {childTimeline.map((item) => {
            if (item.kind === "narration") {
              return <Narration key={item.narration.id} items={[item.narration]} />;
            }
            if (item.kind === "workspace") {
              return <WorkspaceChangeRecord key={item.change.id} change={item.change} />;
            }
            if (item.kind === "tools") {
              return <RanCommands key={`child-cmds-${item.tools[0].id}`} tools={item.tools} trace={trace} />;
            }
            if (item.kind === "tool") {
              return <ToolRecord key={item.tool.id} tool={item.tool} trace={trace} />;
            }
            return null;
          })}
          {openThisRun && (
            <button type="button" className="chat-run-node-drawer-link" onClick={openThisRun}>
              {t({ zh: "查看完整执行过程", en: "Open full trace in Run details" })}
              <ArrowUpRight size={12} aria-hidden />
            </button>
          )}
        </div>
      )}
    </div>
  );
}

// The same run can span many interjections. Sort and pair dispatches once
// per immutable projection, then let each message read its own interval.
function buildConversation(activity: RunActivityDetail, runId?: string) {
  const timeline = withoutMessageAnchoredSaids(conversationOnly(buildRunTimeline(activity, runId)));
  const hasRunningChild = timeline.some(item =>
    (item.kind === "said" && item.child?.status === "running")
    || (item.kind === "child" && item.step.status === "running"));
  return { runId, timeline, hasRunningChild };
}

const conversations = new WeakMap<RunActivityDetail, ReturnType<typeof buildConversation>>();

function conversationForRun(activity: RunActivityDetail, runId?: string) {
  const cached = conversations.get(activity);
  if (cached && cached.runId === runId) return cached;
  const result = buildConversation(activity, runId);
  conversations.set(activity, result);
  return result;
}

// A transient assistant token only changes the paragraph below these rows.
const ActivityRecords = memo(function ActivityRecords({
  activity, windowedSteps, windowedTimeline, onOpenNodeDetail,
}: {
  activity?: RunActivityDetail;
  windowedSteps: RunActivityStep[];
  windowedTimeline: RunTimelineItem[];
  onOpenNodeDetail?: (target: { nodeType: string; stepId?: string }) => void;
}) {
  const { settings } = useInterfaceSettings();
  return (
    <>
      {/* 按发生顺序渲染：一段话，紧跟它引出的那次调用/那个子节点。
          之前叙述全部提到顶上、动作全部折进底下的「Research activity」——
          "它说了要干什么"和"它干了什么"隔了一整屏（wangd 2026-08-13）。 */}
      {settings.execution_detail === "summary" && windowedSteps.flatMap((step) => {
        if (step.kind === "child") return [];
        const visibleTools = step.tools.filter((tool) => tool.status !== "failed" || tool.declined);
        const visibleStep = visibleTools.length === step.tools.length ? step : { ...step, tools: visibleTools };
        if (step.tools.length > 0 && visibleTools.length === 0) return [];
        if (step.status === "failed" && step.tools.length === 0) return [];
        return <StepSummaryRecord key={step.id} step={visibleStep} />;
      })}
      {windowedTimeline.flatMap((item) => {
        if (item.kind === "said") {
          return (
            <OrchestratorSaid
              key={item.said.id}
              said={item.said}
              repeats={item.repeats}
              child={item.child}
              onOpen={onOpenNodeDetail}
              narration={activity?.narration}
              workspaceChanges={activity?.workspaceChanges}
              trace={settings.execution_detail === "trace"}
            />
          );
        }
        // 左栏 = 对话。哪些算对话见 conversationOnly；这里只管怎么画。
        if (item.kind === "narration") {
          // 主线上的独白只有**调度器自己的**（子节点的进它自己的组）。
          // 不带「第 N 轮」徽标：那是循环内部的记账，不是说给人听的。
          return (
            <div key={item.narration.id} className="chat-run-prose">
              <RichText text={item.narration.text} />
            </div>
          );
        }
        if (item.kind === "child") {
          return (
            <NodeStatusCard
              key={item.step.id}
              step={item.step}
              onOpen={onOpenNodeDetail}
              narration={activity?.narration}
              workspaceChanges={activity?.workspaceChanges}
              trace={settings.execution_detail === "trace"}
            />
          );
        }
        if (settings.execution_detail === "summary") return [];
        if (item.kind === "workspace") {
          return <WorkspaceChangeRecord key={item.change.id} change={item.change} />;
        }
        if (item.kind === "tools") {
          return (
            <RanCommands
              key={`cmds-${item.tools[0].id}`}
              tools={item.tools}
              trace={settings.execution_detail === "trace"}
            />
          );
        }
        if (item.kind === "tool") {
          // 真失败的细节归失败抽屉，不在主线重复一遍；被框架驳回的留在主线 ——
          // 它就是循环的一步，抽掉之后读者会看到模型莫名其妙换了个做法。
          if (item.tool.status === "failed" && !item.tool.declined) return [];
          return <ToolRecord key={item.tool.id} tool={item.tool} trace={settings.execution_detail === "trace"} />;
        }
        return [];
      })}
    </>
  );
});

export function CanonicalRunActivity({
  detail,
  fixtureEvents,
  loading,
  error,
  submitting = false,
  localDraft,
  sequenceWindow,
  interjectionMessageId,
  turnReplyText,
  onOpenNodeDetail,
}: {
  detail?: RunDetailResponse;
  /** 演示态（?mode=demo）直接注入的事件流；传入后不发起网络拉取。 */
  fixtureEvents?: readonly ExecutionEvent[];
  loading: boolean;
  error?: unknown;
  submitting?: boolean;
  localDraft?: string;
  /**
   * 只渲染 (start, end) sequence 窗口内的活动段。同一个 run 会以多个窗口实例
   * 出现在它经过的每条消息下面（时间穿插），end=null 的尾窗实例负责渲染
   * run 级的"外壳"（pause/产物/失败横幅/状态行）。不传 = 整个 run 一个实例
   * （旧行为，standalone 恢复场景仍用它）。
   */
  sequenceWindow?: { start: number; end: number | null };
  /**
   * 插话锚定模式：只渲染回答这条消息的回执 + 待命轮答复，别的什么都不画
   * （活动照旧锚在开启这一轮的那条消息下面）。没有它，答复挂进 run 的活动
   * 窗口，渲染在提问**上面**（2026-08-18 实测）。
   */
  interjectionMessageId?: string;
  /**
   * 这一轮的回复正文（挂载消息的 text）。调度器收尾那段话走两个通道送达：
   * 回复契约 → 消息正文；transcript 摄取 → agent.message 叙述事件。单轮 turn
   * 的正文相同，正式消息可能另附文件和审读状态（见 withoutReplyEcho）。
   */
  turnReplyText?: string;
  /** 点子节点状态卡时打开右栏检查器并定位到该节点。不传则卡片纯展示。 */
  onOpenNodeDetail?: (target: { nodeType: string; stepId?: string }) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const { settings } = useInterfaceSettings();
  const eventsQuery = useRunEvents(
    detail?.run.sessionId ?? "",
    detail?.run.projectId ?? "",
    detail?.run.id ?? "",
    Boolean(detail && detail.run.view.phase === "alive" && fixtureEvents === undefined),
    Boolean(detail && fixtureEvents === undefined),
  );
  const interrupted = detail
    ? detail.run.view.phase === "interrupted" || detail.run.view.outcome === "failed"
      || detail.run.view.outcome === "cancelled" || detail.run.view.outcome === "incomplete"
    : undefined;
  const events = eventsQuery.data ?? fixtureEvents;
  const activity = events ? activityForSnapshot(events, interrupted, lang) : undefined;
  const runId = detail?.run.id;
  const start = sequenceWindow?.start;
  const end = sequenceWindow?.end;
  const { windowedSteps, windowedTimeline, hasRunningChild } = useMemo(() => {
    const conversation = activity && conversationForRun(activity, runId);
    return {
      ...activityWindow(activity?.steps ?? [], conversation?.timeline ?? [], start, end, turnReplyText),
      hasRunningChild: conversation?.hasRunningChild,
    };
  }, [activity, runId, turnReplyText, start, end]);

  // 锚到这条消息的回执/答复（插话槽位）。判据在 saidsAnchoredTo（纯函数，
  // 拿真实事件页做变异测试）。加载/出错都保持沉默 —— 这个槽位是增强，不该在
  // 每条插话下面各转一个 spinner。
  //
  // #766：插话消息**同时**是 run 的挂载点（它切走自己那段窗口，之后的活动才
  // 渲染在它下面），所以这个块不能再是早返回 —— 它和窗口活动一起画：先答复，
  // 后活动。以前它只在"没有 segment 的用户消息"下面出现，而那种消息不存在。
  const anchored = interjectionMessageId && activity
    ? saidsAnchoredTo(activity.said, interjectionMessageId)
    : undefined;
  const runActive = detail?.run.view.phase === "alive" && !activity?.rootEnded;
  const anchoredBlock = anchored && (anchored.replies.length || anchored.receipt)
    ? (
      <>
        {anchored.replies.map((item) => <OrchestratorSaid key={item.id} said={item} />)}
        {(anchored.receipt?.receipt?.deferred || anchored.receipt?.receipt?.stage === "queued") && <InterjectDeferred />}
        {anchored.receipt && !anchored.receipt.receipt?.deferred && anchored.receipt.receipt?.stage !== "queued" && runActive && <InterjectThinking />}
      </>
    )
    : null;
  if (interjectionMessageId && !sequenceWindow) {
    // 独立槽位（没有窗口实例）：只画锚到这条消息的内容。
    return anchoredBlock ? <div className="chat-transcript-run">{anchoredBlock}</div> : null;
  }

  if (loading && !detail) {
    return (
      <div className="chat-run-canonical-state" aria-live="polite">
        <Loader2 className="spin" size={13} aria-hidden />
        {submitting ? t({ zh: "正在启动这次任务…", en: "Starting your request…" })
          : t({ zh: "正在加载执行记录…", en: "Loading execution record…" })}
      </div>
    );
  }
  if (!detail) {
    return (
      <div className="chat-run-canonical-state failed" role="alert">
        <AlertCircle size={13} />{t({ zh: "无法加载执行记录", en: "Could not load the execution record" })}</div>
    );
  }

  const view = detail.run.view;
  const completed = view.outcome === "ok";
  const hasTools = Boolean(activity?.toolCount);
  const retryCount = Math.max(detail.run.retryCount, activity?.retryCount ?? 0);
  // 只收**真正未恢复的失败**。Agent Loop 在正常执行循环中遇到错误并在下一轮
  // 自行修正的（已完成的节点、或同节点后续已有成功工具调用的），都不属于事故，
  // 不汇总进主对话的「技术细节」抽屉。所有原始记录仍完整保留在 `?view=execution`。
  const failedTools = activity ? unrecoveredFailedTools(activity.steps) : [];
  const failedSteps = activity?.steps.filter((step) => step.status === "failed" && step.tools.length === 0) ?? [];
  const runAttention = canonicalRunAttention(detail, activity?.primaryFailure, lang);
  const showFailureDrawer = shouldShowFailureDrawer({
    view: detail.run.view,
    hasRunFailureDetail: Boolean(runAttention?.detail),
  }) && (Boolean(runAttention?.detail) || failedTools.length > 0 || failedSteps.length > 0);
  const persistedPause = canonicalRunPause(detail);
  const hasResults = Boolean(activity?.artifacts.length);

  // 窗口化：本实例只渲染 (start, end) 内的活动段。run 级"外壳"（pause/产物/
  // 失败横幅/状态行）只由尾窗实例（end=null）渲染 —— 它们说的是 run 的现状，
  // 不属于任何一个历史窗口。
  const isTailWindow = !sequenceWindow || sequenceWindow.end === null;
  const liveProgress = showRunProgress(view, isTailWindow, activity);
  const draft = liveProgress ? timelineDraft(detail.run.id, activity?.narration, localDraft, eventsQuery.assistantDraft) : "";
  if (sequenceWindow && !isTailWindow && windowedTimeline.length === 0 && windowedSteps.length === 0
      && !anchoredBlock) {
    return null;
  }
  // eventMismatch / retryCount 不再有对应的可见内容，就别再靠它们把一个
  // 空壳留在页面上。
  // 无人值守被降级的那句话：降级（不会自动开始下一次）一直挂在这次执行下面 —— 人会
  // 奇怪它为什么停了。联网等环境提示只在运行期间显示。
  const autonomyNotice = activity?.autonomyNotice
    && (activity.autonomyNotice.kind === "downgraded" || runActive) ? activity.autonomyNotice : undefined;
  if (!eventsQuery.isError && completed && activity && !hasTools && !hasResults && !anchoredBlock && !autonomyNotice
      && windowedTimeline.length === 0) return null;

  const readError = eventsQuery.error;
  const refreshing = eventsQuery.autoRetry || eventsQuery.reconnecting;
  const showReadError = isTailWindow && (eventsQuery.isError || eventsQuery.reconnecting);
  return (
    <div className="chat-transcript-run">
      {anchoredBlock}
      {Boolean(error) && <div className="chat-run-detail-state" role="status">
        {t({ zh: "暂时无法刷新，显示最后一次已知进度。", en: "Cannot refresh right now; showing the last known progress." })}
      </div>}
      {isTailWindow && eventsQuery.isLoading && (
        <div className="chat-run-detail-state"><Loader2 className="spin" size={11} /> {t({ zh: "正在加载执行活动…", en: "Loading activity…" })}</div>
      )}
      {showReadError && (
        <div className={refreshing ? "chat-run-detail-state" : "chat-run-detail-state failed"}
          role={refreshing ? "status" : "alert"}>
          <AlertCircle size={11} />
          {refreshing
            ? t({ zh: "暂时读不到执行进度，正在自动重试。", en: "Progress is temporarily unavailable. Retrying automatically." })
            : readError instanceof ContractViolation
              ? t({ zh: "执行记录格式异常，无法显示详情。", en: "The execution record has an unexpected format." })
              : readError instanceof ExecutionReadApiError && [401, 403].includes(readError.status)
                ? t({ zh: "没有权限读取执行详情，请检查登录状态和项目权限。", en: "Check your sign-in and project permissions to view execution details." })
                : t({ zh: "无法加载执行详情。", en: "Could not load execution details." })}
          <button type="button" className="chat-history-action" disabled={eventsQuery.isFetching}
            onClick={eventsQuery.retryRead}>{t({ zh: "重新读取", en: "Retry loading" })}</button>
        </div>
      )}
      {isTailWindow && eventsQuery.polling && !showReadError && (
        <div className="chat-run-detail-state" role="status">
          {t({ zh: "实时连接暂时中断，已改为定时刷新进度。", en: "Live connection interrupted. Checking for progress periodically." })}
          <button type="button" className="chat-history-action" onClick={eventsQuery.retryRead}>
            {t({ zh: "立即重连", en: "Reconnect now" })}
          </button>
        </div>
      )}
      {/* 等人做决定时，被等的那个东西必须排在最前面。
          原来它跟在全部活动记录之后 —— E2E 实测一次 run 有 75~105 条记录，
          决策面板被顶到视野之外好几屏，正常窗口下用户根本看不到还有得选，
          只看到顶部一个 "Needs input" 就没有下文了。
          活动日志是**上下文**，决策是**动作**；按时间顺序排会让阻塞性动作
          永远排在历史后面，正好是反的。 */}
      {/* 只读记录。**能点的**那张卡不在这里 —— 它由会话级 `answer.via==="pause"`
          唯一决定（见 sessions/lib/answer-affordance.ts）。这里曾经也画一张
          可点的，于是"该不该能点"有两个判据，还得靠一个 `hidePausePrompt`
          把其中一个静音；两个判据分叉时全都不报错。 */}
      {isTailWindow && persistedPause && <PausedRecord pause={persistedPause.pause} />}
      <ActivityRecords activity={activity} windowedSteps={windowedSteps} windowedTimeline={windowedTimeline}
        onOpenNodeDetail={onOpenNodeDetail} />
      {/* 流式草稿是**最新**的一段话，按时间它排在已经发生的动作之后 ——
          原来它固定在最顶上，越新的内容离视线越远，顺序正好是反的。 */}
      {draft && (
        <p className="chat-run-streaming-response" aria-live="polite">
          {draft}
        </p>
      )}
      {isTailWindow && activity && <ExecutionReceipts steps={activity.steps} />}
      {isTailWindow && activity?.artifacts.map((artifact) => {
        // 成果类型用同一张中英对照表（catalog/lib/kind-label）；表里没有的照原样显示。
        const kindLabel = artifact.mediaType ? ARTIFACT_KIND_LABEL[artifact.mediaType] : undefined;
        const kind = kindLabel
          ? t(kindLabel)
          : artifact.mediaType ? artifact.mediaType.replaceAll("_", " ") : t({ zh: "研究成果", en: "Research output" });
        const content = <><FileText size={11} /><span><strong>{artifact.name}</strong><small>{kind}{artifact.version !== undefined ? ` · v${artifact.version}` : ""}</small></span></>;
        return artifact.linkable ? (
          <Link
            className="chat-run-result"
            key={artifact.id}
            href={`/projects/${encodeURIComponent(detail.run.projectId)}/artifacts/${encodeURIComponent(artifact.id)}`}
          >
            {content}
          </Link>
        ) : <div className="chat-run-result" key={artifact.id}>{content}</div>;
      })}
      {/* 「接着跑」那一类不是警报：不用 role="alert"、不用红图标、不占三行。
          用户什么都不用做，说一句就够 —— 拿红色报警去说"平台自己抖了一下，
          下一条接着跑"，是在为平台的问题吓用户（wangd 2026-08-18）。 */}
      {isTailWindow && runAttention && !persistedPause && runAttention.tone === "continue" && (
        <p className="chat-run-continue-note" role="status">
          {runAttention.recovery
            ? t({ zh: "{title}。{recovery}", en: "{title}. {recovery}" }, { title: runAttention.title, recovery: runAttention.recovery })
            : runAttention.title}
        </p>
      )}
      {isTailWindow && runAttention && !persistedPause && runAttention.tone !== "continue" && (
        <div className={`chat-run-primary-error state-${runAttention.tone}`} role="alert">
          <AlertCircle size={12} />
          <span>
            <strong>{runAttention.title}</strong>
            <small>{runAttention.message}</small>
            {runAttention.recovery && <em>{runAttention.recovery}</em>}
            {/* 只在**真失败**的横幅里出现，而且说成一句话：一个裸计数
                （「1 recorded retry」）回答不了"它试过没有、还有没有救"。 */}
            {retryCount > 0 && <i>{t({ zh: "已自动重试 {count} 次，仍未成功", en: "Retried automatically {count} times; still failed" }, { count: retryCount })}</i>}
            {/* 技术细节不在这里 —— 它和"失败的动作"一起进下面那个唯一的
                「技术细节」抽屉。正文只回答"出了什么事 / 现在能做
                什么"，用户不该被一条 SQL 转储劈头盖脸砸一脸。 */}
          </span>
        </div>
      )}
      {/* 失败抽屉不再常驻：跑着的时候（循环正在自己重试）和跑成功之后
          （那次失败没妨碍结果）都不摆出来。判据见 failure-surface.ts；
          记录一条没删，都在 `?view=execution` 里。 */}
      {isTailWindow && showFailureDrawer && (
        <FailedToolHistory tools={failedTools} steps={failedSteps} failure={runAttention} />
      )}
      {isTailWindow && detail.run.view.outcome === "cancelled" && (
        <div className="chat-transcript-status state-interrupted" role="status">{t({ zh: "这次执行已取消，未完成的操作已停止。", en: "This run was cancelled. Unfinished work was stopped." })}</div>
      )}
      {isTailWindow && autonomyNotice && (
        <p className="chat-run-continue-note" role="status">{autonomyNotice.reason}</p>
      )}
      {liveProgress && !hasRunningChild && (
        <div className="chat-transcript-status is-live" role="status" aria-live="polite">
          <Loader2 className="spin" size={12} aria-hidden />
          <span>{activity?.currentStatus ?? t({ zh: "正在处理你的请求", en: "Working on your request" })}</span>
        </div>
      )}
      {/* 「1 recorded retry」删掉：一个不带上下文的计数，读者做不了任何事。
          正在重试的时候，上面那条实时状态行会说「retry 2/5」（事件本来就带
          attempt/maxAttempts）；重试成功之后它属于执行历史，不属于对话。 */}
      {/* 「Execution record is still reconciling」删掉：这是我们自己的记账
          状态（事件条数和 run 记的对不上），读者既看不懂也做不了什么。 */}
      {isTailWindow && settings.execution_detail === "trace" && activity && (
        <Link className="chat-run-trace-link" href="?view=execution">{t({ zh: "打开原始执行记录", en: "Open raw execution trace" })}</Link>
      )}
    </div>
  );
}
