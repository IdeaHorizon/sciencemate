"use client";

import { FeedbackButton } from "@/features/feedback/FeedbackButton";
import { messageTarget } from "@/features/feedback/report";

import type { InputTarget } from "@/lib/generated/chat-request";
import { stopConfirmationDelay } from "../lib/stop-confirmation";
import { TurnQueue } from "./TurnQueue";
import { recordQueueReceipt, restoreDraft, splitSessionInputs } from "../lib/turn-queue";
import { InputReceipt } from "./InputReceipt";
import { useCallback, useEffect, useMemo, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { createStore, useStore } from "zustand";
import { addUpload, submissionFiles, uploadGroups, uploadIssue, type DraftUpload, type UploadGroup } from "../lib/draft-uploads";
import { createPortal } from "react-dom";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Archive, Eraser, FileArchive, GitBranch, Info, Square, Check, ChevronLeft, History, MoreHorizontal, Paperclip, Pencil, Route, Undo2, X } from "lucide-react";
import {
  useAuth,
} from "@/features/auth";
import {
  CanonicalRunActivity,
  ChatComposer,
  ChatPage,
  ChatRunActivity,
  HumanInputPrompt,
  messageRunSegments,
  useChat,
  type ChatMessage,
  type MessageRunSegment,
} from "@/features/chat";
import { useRunDetail, useRunEvents, useSessionRuns } from "@/features/execution";
import { useProject } from "@/features/projects";
import { useProjectHeaderSlot } from "@/features/projects/components/ProjectHeaderContext";
import { pushError, pushInfo, pushSuccess } from "@/stores/notification";
import { api, ApiError, type RunDetailResponse } from "@/lib/api";
import type { ExecutionEvent } from "@/features/execution/lib/execution-event";
import { canonicalRunEventRegistry } from "@/features/execution/lib/run-event-registry";
import { invalidateSessionAfterTerminal } from "../lib/session-terminal-invalidation";
import { showcaseRunBundle } from "../fixtures/showcase-runs";
import { isImeHandledKey } from "@/shared/keyboard";
import { qk } from "@/lib/query/keys";
import { useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  modelBackendDisplayName,
  modelBackendModelLabel,
} from "@/features/settings/lib/model-backend-presentation";
import {
  addFileToSession,
  MaterialNameConflict,
  getSessionMaterials,
  interruptRun,
  interjectQueuedInput,
  withdrawQueuedInput,
  resumeSessionCompletion,
  recoverSessionPause,
  resetSessionConversation,
  undoLastSessionWrite,
  setProjectDefaultModel,
} from "../api/session-repository";
import { ResearchWorkspaces } from "./ResearchWorkspaces";
import { useSessionDiagnostics } from "../hooks/useSessionDiagnostics";
import { formatBytes } from "@/shared/format/numbers";
import { ContractViolation } from "@/shared/contract-violation";
import { useScienceGoal } from "../hooks/useScienceGoal";
import { SessionComposerBar } from "./SessionComposerBar";
import { projectApproval, type OperationMode } from "@/lib/operation-mode";
import { modelSwitchNotice } from "../lib/model-switch-notice";
import { SessionAboutDrawer } from "@/features/instructions";
import { Skeleton } from "@/shared/ui";
import {
  useSession,
  useSessionChangeSet,
  useSessionConflicts,
  useSessionMessages,
  useSessionMutations,
  useSessionTerminalRefresh,
} from "../hooks/useSessions";
import { rememberProjectSession, type SessionDataMode } from "../api/session-repository";
import { deferRunHistory, inspectorRunIds } from "../lib/inspector-run-ids";
import { sessionUnpublishedCount } from "../lib/session-change-projection";
import {
  sessionHasActiveDriver,
  sessionIsDrivenBy,
  sessionAboutFacts,
} from "../lib/session-presentation";
import type { ResearchSession, SessionMessage } from "../types";
import { canInterruptRun, canUseComposer, composerTargets, continueTarget, networkReviewTarget, requestsNextTurn, sessionInputPlan, stopRequest, taskMinutes } from "../lib/answer-affordance";
import { projectSessionLiveBanner } from "../lib/session-live-banner";
import { progressAnswer, progressTarget } from "../lib/progress-question";
import { pendingReview, reviewPresentation } from "../lib/pending-review";
import { latestContextWindow } from "../lib/context-window";
import { runFreshSessionPublish } from "../lib/publish-error-policy";
import { canKeepCachedSession } from "@/lib/remote-runtime";
import { WorkspacePanelHost } from "@/features/file-preview/components/WorkspacePanelHost";
import { SessionOutputsPanel } from "@/features/catalog/components/SessionOutputsPanel";
import { WorkspaceFileOpenerProvider } from "@/features/file-preview/components/WorkspaceFileOpener";
import { sessionDraftKey } from "../lib/session-draft";
import { nextMaterialName } from "../lib/material-name";
import { useSeededDraft, useDraftEditor } from "../hooks/useSeededDraft";
import { fileTabId, RESEARCH_TAB_ID, useWorkspacePanel } from "@/stores/workspace-panel";
import { SessionChangesPanel } from "./SessionChangesPanel";
import { SessionFilesPanel } from "./SessionFilesPanel";
import { SessionInspectorPanel } from "./SessionInspectorPanel";
import { SessionMemoryPanel } from "./SessionMemoryPanel";
import { SessionProgressPanel } from "./SessionProgressPanel";
import { composeReply, composeText, type Answer } from "@/features/chat/lib/answer";
import { cleanAssistantDisplayText } from "@/features/chat/lib/chat-message-hygiene";
import type { SendDispatch } from "@/features/chat/hooks/useChat";
import { useT, useLanguage } from "@/shared/i18n";
import { SessionEnvironmentBanner } from "./SessionEnvironmentBanner";

/**
 * 一次提交在这个页面上的结果。`dispatch` 的每条分支都必须交出其中一种 ——
 * 返回类型非 void，"什么都没做就返回"是编译错误；不是 `sent` 的都当场说出来。
 */
type SubmitOutcome =
  | { kind: "sent"; dispatch: SendDispatch }
  /** 后端说这个人此刻不能对会话动手（只读 / 归档 / 非驾驶者）。 */
  | { kind: "locked" }
  /** 拿驾驶权失败（别人正在开车）。`acquireDriver` 自己已弹出原因。 */
  | { kind: "driver_unavailable" };

/**
 * 一条 run 的活动记录。**它不接答复回调** —— 能点的那张卡只有一处渲染，
 * 由 `sessionInputPlan` 决定（见 lib/answer-affordance.ts）。这里曾经也画
 * 一张可点的，于是需要一个 `hidePausePrompt` 把其中一张静音；两个渲染点、
 * 一个静音开关，就是 2026-09-01 那张卡整个消失的土壤。
 */
function SessionCanonicalRunAccessory({
  runId,
  enabled,
  fixtureDetail,
  fixtureEvents,
  submitting,
  localDraft,
  sequenceWindow,
  interjectionMessageId,
  turnReplyText,
  onOpenNodeDetail,
}: {
  runId: string;
  enabled: boolean;
  fixtureDetail?: RunDetailResponse;
  fixtureEvents?: readonly ExecutionEvent[];
  submitting: boolean;
  localDraft?: string;
  sequenceWindow?: { start: number; end: number | null };
  interjectionMessageId?: string;
  turnReplyText?: string;
  onOpenNodeDetail?: (target: { nodeType: string; stepId?: string }) => void;
}) {
  const runQuery = useRunDetail(runId, enabled && !fixtureDetail);
  return (
    <CanonicalRunActivity
      detail={fixtureDetail ?? runQuery.data}
      fixtureEvents={fixtureEvents}
      loading={!fixtureDetail && runQuery.isLoading}
      error={fixtureDetail ? undefined : runQuery.error}
      submitting={submitting}
      localDraft={localDraft}
      sequenceWindow={sequenceWindow}
      interjectionMessageId={interjectionMessageId}
      turnReplyText={turnReplyText}
      onOpenNodeDetail={onOpenNodeDetail}
    />
  );
}

function SessionTitle({
  session,
  editable,
  onRename,
}: {
  session: ResearchSession;
  editable: boolean;
  onRename: (title: string) => Promise<unknown>;
}) {
  const t = useT();
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(session.title);
  useEffect(() => setTitle(session.title), [session.title]);

  const save = async () => {
    const next = title.trim();
    if (!next || next === session.title) {
      setTitle(session.title);
      setEditing(false);
      return;
    }
    try {
      await onRename(next);
      setEditing(false);
    } catch {
      // Mutation feedback is shown by the shared notification layer; keep the draft editable.
    }
  };

  if (editing) {
    return (
      <span className="session-title-edit">
        <input
          value={title}
          autoFocus
          onChange={(event) => setTitle(event.target.value)}
          onKeyDown={(event) => {
            // 中文输入法里的回车是选词、Esc 是撤掉拼音，都还没轮到我们。
            if (isImeHandledKey(event.nativeEvent)) return;
            if (event.key === "Enter") void save();
            if (event.key === "Escape") { setTitle(session.title); setEditing(false); }
          }}
        />
        <button type="button" onClick={() => void save()} aria-label={t({ zh: "保存标题", en: "Save session title" })}><Check size={13} /></button>
      </span>
    );
  }

  return (
    <span className="session-title-display">
      <h1>{session.title}</h1>
      {editable && <button type="button" onClick={() => setEditing(true)} aria-label={t({ zh: "重命名会话", en: "Rename session" })}><Pencil size={11} /></button>}
    </span>
  );
}

/** 从 `?draft=` 预置的初稿最长多少 —— 地址栏塞不下一整篇论文。 */
const MAX_SEEDED_DRAFT = 2000;

function StopConfirmationNotice({ since, refreshing, refresh }: {
  since?: string | null; refreshing: boolean; refresh: () => void;
}) {
  const t = useT();
  const [delayed, setDelayed] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => setDelayed(true), stopConfirmationDelay(since, Date.now()));
    return () => window.clearTimeout(timer);
  }, [since]);
  if (!delayed) return null;
  return (
    <div className="session-live-strip is-waiting" role="status">
      <div className="session-live-strip-inner">
        <span className="session-live-strip-text">{t({
          zh: "等待停止确认已超过 60 秒。任务可能仍在运行，请先核对状态，避免重复提交。",
          en: "No stop confirmation after 60 seconds. The task may still be running. Check its status before resubmitting.",
        })}</span>
        <button type="button" className="session-live-strip-action" disabled={refreshing} onClick={refresh}>
          {t({ zh: "重新检查状态", en: "Recheck status" })}
        </button>
      </div>
    </div>
  );
}

function ObservationDetails({ data }: { data: NonNullable<ResearchSession["execution"]["observation"]> }) {
  const t = useT();
  const lang = useLanguage();
  const stamp = (raw: string | null) => raw ? new Date(raw).toLocaleString(lang) : "—";
  const connection = data.observer === "connected"
    ? t({ zh: "已连接执行进程", en: "Observer connected" })
    : data.observer === "recovering"
      ? t({ zh: "正在恢复执行记录，请勿重复提交", en: "Restoring progress. Do not resubmit." })
      : t({ zh: "连接状态未知", en: "Connection unknown" });
  const worker: Record<string, string> = {
    working: t({ zh: "执行中", en: "Working" }),
    waiting_human: t({ zh: "等待人工答复", en: "Awaiting input" }),
    parked: t({ zh: "等待唤醒", en: "Parked" }),
    idle: t({ zh: "空闲", en: "Idle" }),
  };
  const state = Object.hasOwn(worker, data.workerState)
    ? worker[data.workerState] : t({ zh: "状态未知", en: "Unknown" });
  const pending = data.pendingStudy;
  if (!data.recordingDelayed && data.observer === "unknown" && !data.heartbeatAt && !pending && !data.disconnectCount) return null;
  return (
    <details className="session-observation">
      <summary>
        {data.recordingDelayed ? (
          <span role="status">
            {t({ zh: "执行记录同步延迟", en: "Execution updates delayed" })} · {state}
            {data.heartbeatAt && <> · {t({ zh: "最近心跳", en: "Last heartbeat" })} {stamp(data.heartbeatAt)}</>}
          </span>
        ) : connection}
        {pending && <> · {t({ zh: `待分析节点复核 ${pending.count} 项`, en: `${pending.count} awaiting analysis` })}</>}
      </summary>
      <div>{t({ zh: "工作进程", en: "Worker" })} · {state}</div>
      <div>{t({ zh: "最近心跳", en: "Last heartbeat" })} {stamp(data.heartbeatAt)}</div>
      <div>{t({ zh: "最近研究进展", en: "Last research update" })} {stamp(data.lastProgressAt)}</div>
      {data.disconnectCount > 0 && (
        <div>{t({ zh: `连接异常 ${data.disconnectCount} 次`, en: `Connection issues × ${data.disconnectCount}` })} · {stamp(data.firstDisconnectAt)} – {stamp(data.lastDisconnectAt)}</div>
      )}
      {pending && <div>{[pending.taskKey, pending.testId, pending.evidenceUse, pending.conformance, pending.reason].filter(Boolean).join(" · ")}</div>}
    </details>
  );
}

function ResourceHint({ sessionId, runId, notice, onStop }: {
  sessionId: string;
  runId: string;
  notice: NonNullable<ResearchSession["execution"]["resourceNotice"]>;
  onStop?: () => void;
}) {
  const t = useT();
  // Dismissing the heads-up must never suppress a later actual usage warning.
  const storageKey = `session-resource-dismissed:${sessionId}:${notice.kind}`;
  const [hidden, setHidden] = useState(() => {
    try { return window.sessionStorage.getItem(storageKey) === runId; }
    catch { return false; }
  });
  if (hidden) return null;
  const dismiss = () => {
    setHidden(true);
    try { window.sessionStorage.setItem(storageKey, runId); }
    catch { /* The hint still closes when storage is unavailable. */ }
  };
  const closeLabel = t({ zh: "本轮不再显示这条提醒", en: "Dismiss this reminder for this run" });
  return (
    <div className="session-live-strip-inner session-resource-notice">
      <Info size={14} aria-hidden="true" />
      <span role="status">{notice.message}</span>
      {notice.kind === "pressure" && onStop && (
        <button type="button" onClick={onStop}>{t({ zh: "停止本轮", en: "Stop run" })}</button>
      )}
      <button type="button" onClick={dismiss} title={closeLabel} aria-label={closeLabel}>
        <X size={14} aria-hidden="true" />
      </button>
    </div>
  );
}

type DraftEditor = ReturnType<typeof useDraftEditor>;

function DraftComposer({ source, children }: {
  source: ReturnType<typeof useSeededDraft>;
  children: (editor: DraftEditor) => ReactNode;
}) {
  return children(useDraftEditor(source));
}

// A pending decision only needs to know whether a draft blocks its choices.
function DraftAwarePrompt({ source, ...props }: {
  source: ReturnType<typeof useSeededDraft>;
} & Omit<ComponentProps<typeof HumanInputPrompt>, "hasDraft">) {
  const hasDraft = useStore(source.editor, current =>
    current.scope === source.scope && composeText(current.text) !== null);
  return <HumanInputPrompt {...props} hasDraft={hasDraft} />;
}

export function SessionWorkspace({
  projectId,
  sessionId,
  mode = "api",
}: {
  projectId: string;
  sessionId: string;
  mode?: SessionDataMode;
}) {
  const t = useT();
  const router = useRouter();
  const lang = useLanguage();
  const { user } = useAuth();
  const sessionQuery = useSession(projectId, sessionId, mode);
  const messageQuery = useSessionMessages(projectId, sessionId, mode);
  const { transcript, queue } = useMemo(() => splitSessionInputs(messageQuery.data ?? []), [messageQuery.data]);
  // A historical stuck Run can predate several newer terminal Runs. Read the
  // bounded server maximum so re-entry never mistakes "latest completed" for
  // "nothing is still active".
  const sessionRunsQuery = useSessionRuns(sessionId, mode === "api", 200);
  // 输入框上方那个"当前上下文 xx%"chip：会话读模型带着已知最新的一条；在飞
  // 的那一轮里 harness 每次响应都会再报，从这一轮的事件流里补更新的。事件流
  // 与 CanonicalRunActivity 共用同一个 query 缓存（同一个 key），这里不另起
  // 一条连接（follow=false）—— 它跟着那边的流一起更新。
  const liveView = sessionQuery.data?.execution;
  const liveRunId = liveView?.phase === "alive" ? (liveView.runId ?? "") : "";
  const [progressReply, setProgressReply] = useState<{
    runId: string; question: string; reading: boolean; failed?: boolean;
  } | null>(null);
  const liveEventsQuery = useRunEvents(sessionId, projectId, liveRunId, false, mode === "api" && !!liveRunId);
  const contextWindow = useMemo(
    () => latestContextWindow(sessionQuery.data?.contextWindow ?? null, liveEventsQuery.data),
    [sessionQuery.data?.contextWindow, liveEventsQuery.data],
  );
  const [changesOpen, setChangesOpen] = useState(false);
  // The detail response already includes live Git counts. Load the patch and
  // conflict records only for a requested panel or an outstanding conflict.
  const loadChanges = mode === "api" && (changesOpen || (sessionQuery.data?.conflictCount ?? 0) > 0);
  const changeSetQuery = useSessionChangeSet(projectId, sessionId, loadChanges);
  const changeSet = loadChanges ? changeSetQuery.data : undefined;
  // Current servers include conflicts in the patch. Only older servers need a second read.
  const fetchConflicts = !!changeSet && !changeSet.conflicts;
  const conflictsQuery = useSessionConflicts(projectId, sessionId, fetchConflicts);
  const sessionConflicts = fetchConflicts ? conflictsQuery.data : changeSet?.conflicts;
  const projectQuery = useProject(mode === "api" ? projectId : undefined);
  const headerSlot = useProjectHeaderSlot();
  const queryClient = useQueryClient();
  // The session poll can see completion while the event stream is down (or
  // before it ever connected). Catch up once without inferring a terminal
  // status from a child's events or submitting another chat command.
  const previousLiveRun = useRef(liveRunId);
  useEffect(() => {
    const previous = previousLiveRun.current;
    previousLiveRun.current = liveRunId;
    if (mode !== "api" || !previous || liveRunId || liveView?.runId !== previous) return;
    if (canonicalRunEventRegistry.snapshot(`${sessionId}:${previous}`)?.phase === "terminal") return;
    void invalidateSessionAfterTerminal(queryClient, projectId, sessionId, previous);
    void queryClient.invalidateQueries({ queryKey: qk.runEvents(sessionId, previous), exact: true }, { cancelRefetch: false });
    void queryClient.invalidateQueries({ queryKey: qk.sessionRunsPrefix(sessionId) });
  }, [liveRunId, liveView?.runId, mode, projectId, queryClient, sessionId]);
  const projectConfig = projectQuery.data?.config;
  const approval = projectApproval(projectConfig);
  // The project may live on a different machine than the foreground page.
  const canSetTarget = mode === "api" && !!sessionQuery.data?.capabilities?.includes("manage_settings");
  const executionTargets = useQuery({
    queryKey: qk.executionTargets(projectId),
    queryFn: () => api.listExecutionTargets(projectId),
    enabled: canSetTarget && !!projectConfig,
    retry: false,
    staleTime: 60_000,
  });
  const storedTarget = typeof projectConfig?.execution_target === "string"
    ? projectConfig.execution_target : "local";
  const targetMutation = useMutation({
    mutationFn: (value: string) => api.updateProjectConfig(projectId, { execution_target: value }),
    onError: (error) => {
      pushError(error instanceof Error ? error.message : t({ zh: "切换执行位置失败", en: "Could not switch execution target" }));
      void executionTargets.refetch();
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: qk.project(projectId) }),
  });
  const modeMutation = useMutation({
    // A mode-only PATCH revokes any wildcard server-side. Replaying cached grants
    // here could restore a specific permission another session has revoked.
    mutationFn: (next: OperationMode) => api.updateProjectConfig(projectId, { operation_mode: next }),
    onError: (error) =>
      pushError(error instanceof Error ? error.message : t({ zh: "切换模式失败", en: "Could not switch the mode" })),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: qk.project(projectId) }),
  });
  // 模型可换（PATCH …/sessions/{id}）。锁死会话挡不住配错的后端，只挡住修正：
  // 下一次模型请求读取当前选择；每次请求的实际绑定单独记入执行记录。
  const modelBackendsQuery = useQuery({
    // 按项目分键（落在 qk.modelBackends() 前缀下）并显式点名 X-Project：
    // 1) 与本机设置页和其他项目隔离缓存，绝不把本机 UUID 错发给远程/组织服务器；
    // 2) 不依赖父组件 ProjectShellRoute 的 useEffect 时序（子 effect 先于父 effect）；
    // 3) 设置页改模型失效 qk.modelBackends() 时仍能通过前缀匹配同步失效这里的列表。
    queryKey: qk.projectModelBackends(projectId),
    queryFn: () => api.listModelBackends(projectId),
    enabled: mode === "api" && Boolean(projectId),
    staleTime: 60_000,
  });
  /**
   * 「这一轮在不在飞」—— 换模型那句话要按它分档。
   *
   * 用 ref 而不是直接读变量：运行状态的派生（waitingForInput /
   * backgroundRunActive）在下面几百行处，而且在**提前 return 之后**，那里加
   * 不了 hook；这个 mutation 又必须待在提前 return 之前（hooks 顺序）。ref
   * 在每次 render 时被赋成当下的值，点下去那一刻读到的就是当下。
   */
  const turnInFlightRef = useRef(false);
  const modelMutation = useMutation({
    mutationFn: (backendId: string) =>
      api.updateSession(projectId, sessionId, { model_backend_id: backendId }),
    onSuccess: (_result, backendId) => {
      const chosen = (modelBackendsQuery.data ?? []).find((backend) => backend.id === backendId);
      /**
       * 立刻把 chip 改过来。
       *
       * 原来这里只发一个 invalidate，而且 key 写错了：手写的
       * `["session", …]`（单数）跟真正的查询键 `qk.session(…)` =
       * `["sessions", projectId, sessionId, mode]`（复数）对不上 —— 什么都
       * 没失效。于是换完模型 chip 纹丝不动，直到别的东西（发一条消息）顺手
       * 把 sessions 前缀刷了才跟上。wangd：「为啥点了还保持原来的，非得输入
       * 才换啊？」
       *
       * 两步都要：先按服务端刚接受的那个后端就地改（PATCH 已经 200 了，这
       * 不是猜），再 invalidate 让服务端那份权威值盖回来。
       */
      if (chosen) {
        queryClient.setQueryData<ResearchSession>(
          qk.session(projectId, sessionId, mode),
          (current) => current
            ? { ...current, modelBackendId: chosen.id, modelBackendName: modelBackendDisplayName(chosen, lang) }
            : current,
        );
      }
      /**
       * 只有"这一轮仍用旧模型"这件事屏幕上看不出来，才值得弹一句。
       *
       * 空闲时 chip 已经**当场**变成新模型了（上面那次 setQueryData），再弹
       * 一条「已换成 X」就是拿 toast 复述屏幕。wangd 2026-08-20：「这种弹窗
       * 一点点用都没有。」
       */
      if (turnInFlightRef.current) {
        pushInfo(modelSwitchNotice({
          modelLabel: chosen ? modelBackendDisplayName(chosen, lang) : null,
        }, lang));
      }
      void queryClient.invalidateQueries({ queryKey: qk.sessionsPrefix(projectId) });
    },
    onError: (error) => {
      pushError(error instanceof Error ? error.message : t({ zh: "切换模型失败", en: "Could not switch the model" }));
      void queryClient.invalidateQueries({ queryKey: qk.projectModelBackends(projectId) });
    },
  });
  const modelDefaultMutation = useMutation({
    mutationFn: (backendId: string) => setProjectDefaultModel(projectId, backendId),
    onSuccess: () => pushSuccess(t({ zh: "项目的新会话将使用当前模型", en: "New sessions will use this model" })),
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "无法更新项目模型", en: "Could not update project model" })),
  });
  // 会话附件（不是资料库上传）：文件进本会话工作区，附件行写进草稿 ——
  // 你看到什么，模型就看到什么，不走隐藏注入通道。
  /**
   * 运行中把话投给正在干活的 agent（不新起一轮）。
   *
   * 改造前这里是禁用输入框：agent 一开始跑，人就只剩"干等"或"Stop 掉重来"
   * 两个选择。CLI 一直可以随时插话（orchestrator 决定注入给子节点还是取消
   * 它），平台没有这条路 —— 这是两套会话驱动层里最影响使用方式的一条缺口。
   *
   * ⚠️ 这些 useMutation 必须待在**所有提前 return 之前**。第一版写在下面
   * （紧挨 send 的定义处），组件在 loading/error 分支提前返回时这个 hook 就
   * 不会被调用 —— React 立刻报 "change in the order of Hooks"。tsc 抓不到，
   * 浏览器一跑就现形。
   */
  const completionMutation = useMutation({
    mutationFn: (runId: string) => resumeSessionCompletion(projectId, sessionId, runId),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: qk.sessionsPrefix(projectId) }); },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "继续处理失败", en: "Could not continue" })),
  });
  const pauseRecoveryMutation = useMutation({
    mutationFn: (recoveryId: string) => recoverSessionPause(projectId, sessionId, recoveryId),
    onSettled: () => queryClient.invalidateQueries({ queryKey: qk.sessionsPrefix(projectId) }),
    onError: (error) => pushError(error instanceof Error ? error.message
      : t({ zh: "暂时无法恢复会话", en: "Could not recover the session" })),
  });
  const messageKey = qk.sessionMessages(projectId, sessionId, mode);
  const refreshTurn = () => Promise.all([
    queryClient.invalidateQueries({ queryKey: qk.session(projectId, sessionId, mode) }),
    queryClient.invalidateQueries({ queryKey: messageKey }),
  ]);
  const stopMutation = useMutation({
    mutationFn: async (runId: string) => {
      if (!canInterruptRun(runId, liveView)) {
        const checked = await sessionQuery.refetch({ cancelRefetch: false });
        if (checked.isError || !canInterruptRun(runId, checked.data?.execution)) {
          throw new Error(t({
            zh: "本轮已变化或暂时无法停止。消息未排队，请核对运行状态。",
            en: "This turn changed or cannot be stopped yet. Nothing was queued. Check the run status.",
          }));
        }
      }
      return interruptRun(runId);
    },
    onSettled: refreshTurn,
    onError: (error) => {
      pushError(error instanceof Error ? error.message : t({ zh: "停止失败", en: "Could not stop the run" }));
    },
  });
  const withdrawMutation = useMutation({
    mutationFn: (item: SessionMessage) => withdrawQueuedInput(projectId, sessionId, item.commandId!),
    onSuccess: (_, item) => {
      messageQuery.updateMessages(rows => rows?.map(row =>
        row.id === item.id ? { ...row, inputStatus: "withdrawn" } : row));
      restoreInput(item.content);
    },
    onSettled: refreshTurn,
    onError: error => pushError(error instanceof ApiError && error.status === 409
      ? t({ zh: "这条消息已开始处理，无法撤回。", en: "This message has already started and can no longer be withdrawn." })
      : error.message),
  });
  // CLI 里一直有、UI 上一直没有的三件：撤销上一次写 / 清对话 / 跳过 dreaming。
  // 三个都做成"要么真能操作，要么别放这个按钮"——`stoppableRunId` 那个注释里
  // 记着的教训：端点在、前端从没调过，等于没有。
  const undoMutation = useMutation({
    mutationFn: () => undoLastSessionWrite(projectId, sessionId),
    onSuccess: (result) => {
      pushSuccess(t({ zh: `已撤销「${result.revertedSubject}」（${result.changedPaths.length} 个文件）`, en: `Reverted "${result.revertedSubject}" (${result.changedPaths.length} files)` }));
      void queryClient.invalidateQueries({ queryKey: qk.sessionsPrefix(projectId) });
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "撤销失败", en: "The undo failed" })),
  });
  const diagnostics = useSessionDiagnostics(projectId, sessionId);
  // 清的是助手的上下文（执行进程里的对话记忆），界面上的消息不动。
  // 执行进程不在时后端什么都没清（`no_live_runtime`）：进程下次起来会从磁盘
  // 把原来的对话读回来 —— 所以那一支如实说「没有清空」，不报成功。
  const resetMutation = useMutation({
    mutationFn: () => resetSessionConversation(projectId, sessionId),
    onSuccess: (result) => {
      if (result.status === "no_live_runtime") {
        pushInfo(t({
          zh: "上下文未清空：助手当前没有在运行。下次执行结束后可以再试。",
          en: "Context not cleared: the assistant isn't running right now. Try again after the next run finishes.",
        }));
        return;
      }
      pushSuccess(t({
        zh: "上下文已清空，记忆、知识库和成果都已保留",
        en: "Context cleared. Memory, knowledge base and outputs are kept.",
      }));
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "清空上下文失败", en: "Could not clear the context" })),
  });
  // 「跳过本次 KB 整理」不在这里了 —— 它调的是 `skipProjectDreaming(projectId)`，
  // 是**项目级**动作，挂在会话菜单里意味着从任何一个会话点它都会影响别的会话。
  // 现在在项目设置的「知识库整理」里（ProjectDreamingPanel）。
  const session = sessionQuery.data;
  const science = useScienceGoal(projectId, sessionId, session);
  const researchId = session?.researchWorkspace?.id;
  const previousWorkspace = useRef<{ sessionId: string; id?: string } | null>(null);
  useEffect(() => {
    if (!session) return;
    const previous = previousWorkspace.current;
    previousWorkspace.current = { sessionId, id: researchId };
    if (previous?.sessionId !== sessionId || previous.id === researchId) return;
    // Run links stay pinned. Unpinned tabs and listings refer to the old research.
    const panel = useWorkspacePanel.getState();
    for (const tab of panel.files) {
      if (tab.projectId === projectId && tab.sessionId === sessionId && !tab.runId) {
        panel.closeTab(fileTabId(tab));
      }
    }
    for (const queryKey of [qk.sessionProjectTreeRoot(projectId, sessionId),
      qk.sessionMaterials(projectId, sessionId), ["research-workspaces", projectId],
      ["projects", projectId, "file-preview", sessionId]]) {
      void queryClient.resetQueries({ queryKey });
    }
  }, [session, projectId, sessionId, researchId, queryClient]);
  const materialsQuery = useQuery({
    queryKey: qk.actorMaterials(projectId, sessionId, user?.id),
    queryFn: ({ signal }) => getSessionMaterials(projectId, sessionId, signal),
    enabled: mode === "api" && session?.source === "canonical",
    refetchOnWindowFocus: "always",
  });
  const entries = materialsQuery.data?.entries ?? [];
  const materials = entries.filter(entry => !entry.staged && entry.sha256 && !entry.missing);
  // Tab-local selection only. A fresh or reloaded tab can explicitly pick a
  // staged receipt, never silently send another tab's pending uploads.
  const scope = sessionDraftKey(user?.id, projectId, sessionId);
  const uploadDraft = useMemo(() => createStore(() => ({ scope, picked: [] as UploadGroup[] })), [scope]);
  const picked = useStore(uploadDraft, state => state.picked);
  const parked = uploadGroups(entries).filter(row => !picked.some(group => group.key === row.key));
  const selectUpload = (item: UploadGroup) => uploadDraft.setState(state => ({
    picked: addUpload(state.picked, item),
  }));
  const includeNewFile = (file: DraftUpload) => {
    const [group] = uploadGroups([file]);
    if (group) selectUpload(group);
  };
  const refreshSessionFiles = async () => {
    const queryKey = qk.sessionProjectTreeRoot(projectId, sessionId);
    // An in-flight listing may have read the tree before the upload committed.
    await queryClient.cancelQueries({ queryKey });
    void queryClient.invalidateQueries({ queryKey });
  };
  const uploadKey = ["session-file-upload", projectId, sessionId];
  const [conflicts, setConflicts] = useState<File[]>([]);
  const pendingFile = conflicts[0];
  const suggestedName = pendingFile && nextMaterialName(pendingFile.name,
    (materialsQuery.data?.entries ?? []).map(entry => entry.name));
  const dismissConflict = () => setConflicts(list => list.filter(f => f !== pendingFile));
  const addFileMutation = useMutation({
    mutationKey: uploadKey,
    scope: { id: `session-file-upload:${projectId}:${sessionId}` },
    mutationFn: (file: File) => addFileToSession(projectId, sessionId, file, "", lang),
    onSuccess: (result) => {
      includeNewFile(result);
      void refreshSessionFiles();
      pushSuccess(
        result.staged
          ? t({ zh: "「{name}」已暂存。你可以只预览，或在消息中说明用于哪项研究。", en: "“{name}” is staged. You can preview it or say which study should use it." }, { name: result.name })
          : result.committed
          ? t({ zh: "「{name}」已上传到 {path}，助手可以直接读取", en: "\"{name}\" was uploaded to {path}. The assistant can read it." }, { name: result.name, path: result.path })
          : t({ zh: "「{name}」已在工作区中，内容相同，未重复上传", en: "\"{name}\" is already in the workspace (same content, not uploaded twice)" }, { name: result.name }),
      );
    },
    // 失败必须吵。这里原先只有 onSuccess —— 2026-09-04 同事传一个 800MB 的包，
    // 后端 413 拒了，界面一声不响，于是他以为传上去了，agent 找了半天。
    onError: (error, file) => {
      if (error instanceof MaterialNameConflict) {
        setConflicts(list => list.includes(file) ? list : [...list, file]);
        void refreshSessionFiles();
        return;
      }
      pushError(
        error instanceof Error ? error.message : t({ zh: "上传失败", en: "Upload failed" }),
        t({ zh: "无法上传「{name}」", en: "Could not upload {name}" }, { name: file.name }),
      );
    },
  });
  const maxFileBytes = session?.materialMaxBytes;
  const addFiles = (files: File[]) => {
    for (const file of files) {
      if (maxFileBytes && file.size > maxFileBytes) {
        pushError(t({
          zh: "「{name}」大小为 {size}，超过单个文件的上限 {limit}。更大的数据请放在算力端，由助手直接读取。",
          en: '"{name}" is {size}, over the {limit} per-file limit. Keep larger data on the compute side for the assistant to read in place.',
        }, { name: file.name, size: formatBytes(file.size), limit: formatBytes(maxFileBytes) }));
        continue;
      }
      addFileMutation.mutate(file);
    }
  };
  const mutations = useSessionMutations(projectId);
  const refreshAfterTerminal = useSessionTerminalRefresh(projectId, sessionId);
  const currentReview = session && pendingReview(session);
  const reviewId = currentReview && reviewPresentation(currentReview);
  const draftSeed = useSearchParams().get("draft");
  const draftSource = useSeededDraft({
    reviewId,
    scope: mode === "api" ? sessionDraftKey(user?.id, projectId, sessionId) : null,
    seed: draftSeed?.slice(0, MAX_SEEDED_DRAFT) ?? null,
    maxBytes: maxFileBytes,
    upload: async file => {
      const result = await addFileToSession(projectId, sessionId, file,
        t({ zh: "从输入框发送的长文本", en: "Long text sent from the message box" }), lang);
      includeNewFile(result);
      void refreshSessionFiles();
      return result;
    },
  });
  const restoreInput = (text: string) => draftSource.setDraft(current => restoreDraft(current, text));
  const pendingUploads = useMutationState({
    filters: { mutationKey: uploadKey, status: "pending" },
    select: ({ mutationId, state }) => ({ mutationId, file: state.variables as File, queued: state.isPaused }),
  });
  const addingFiles = pendingUploads.length > 0;
  // 右栏的开合与「显示哪个 Tab」归 store —— 打开一个文件这件事发起自另一条
  // 路由（Project files），会话页的 useState 那边够不着。见 stores/workspace-panel。
  // 宽度/拖拽/持久化随之搬进 WorkspacePanelHost。
  const inspectorOpen = useWorkspacePanel((state) => state.open && state.activeTabId === RESEARCH_TAB_ID);
  const closePanel = useWorkspacePanel((state) => state.close);
  const openResearchTab = useWorkspacePanel((state) => state.openResearch);
  const openPanelFile = useWorkspacePanel((state) => state.openFile);
  const [aboutOpen, setAboutOpen] = useState(false);
  const [inspectorFocus, setInspectorFocus] = useState<{ nodeType: string; stepId?: string; nonce: number } | null>(null);
  // 打开右栏并定位 —— 每一处渲染节点卡的地方都用这一个，别各写一遍
  // （漏传的那一处就是死卡片）。
  // 定位到**这一次**派发，不是最后一张同类卡（见 SessionInspectorPanel
  // 的 `scrollToRun`）。stepId 缺席时退回按节点类型 —— 地图上点车站就是这种。
  const openNodeDetail = useCallback((target: { nodeType: string; stepId?: string }) => {
    openResearchTab();
    setInspectorFocus({ ...target, nonce: Date.now() });
  }, [openResearchTab]);
  // 会话里点一个产出文件（"Edited fig1.png"）→ 右栏打开它。会话自己的
  // worktree 就是这些路径的来源，所以 sessionId 直接给当前这个。
  const openWorkspaceFile = useCallback((path: string, runId?: string) =>
    openPanelFile({ projectId, sessionId, path, runId }), [openPanelFile, projectId, sessionId]);
  const loadedRef = useRef(false);
  const hydratedMessagesRef = useRef(messageQuery.data);
  // 这里曾有第二个手工维护的"在飞"标志 `answeringRef`：只在 sendText 返回 false
  // 或 chat.sending 翻面时复位。hook 静默吞掉一次提交时两件事都不发生，闩就
  // 永远关着 —— 之后补写附言再点也被吞，刷新页面才解（2026-09-03，cuib）。
  // 它和 8-18 那个 `busy` 布尔同形（靠"每条路都记得清"活着）。删。`chat.sending`
  // 是唯一的在飞判据，卡片在 sending 时本来就不渲染（sessionInputPlan）。

  useEffect(() => {
    rememberProjectSession(projectId, sessionId);
  }, [projectId, sessionId]);

  const initialMessages = useMemo<ChatMessage[]>(() => {
    return transcript.map((message) => ({
      id: message.id,
      role: message.role,
      text: message.role === "assistant"
        ? cleanAssistantDisplayText(message.content)
        : message.content,
      runId: message.runId,
      inputStatus: message.inputStatus,
      commandId: message.commandId,
      // 这条消息是不是某一次呈递的持久形态。是的话，能点的那张卡片就画在它
      // 的位置上（见 pauseAnchorMessageId）。
      offerId: message.offerId,
      // 会话级 sequence —— 与执行事件**同一个发生器**（后端
      // `sessions.next_sequence`），所以时间穿插是库里的事实，不靠猜。
      sequence: message.sequence,
    }));
  }, [transcript]);

  const savedMessages = useMemo(() => new Map(messageQuery.data?.map(message => [message.id, message])), [messageQuery.data]);
  const latestStarted = initialMessages.findLast(message => message.inputStatus === "started")?.runId;
  const previousStart = useRef(latestStarted);
  useEffect(() => {
    if (latestStarted && latestStarted !== previousStart.current) {
      void queryClient.invalidateQueries({ queryKey: qk.session(projectId, sessionId, mode) });
    }
    previousStart.current = latestStarted;
  }, [latestStarted, mode, projectId, queryClient, sessionId]);

  const chat = useChat({
    scope: { kind: "project", projectId },
    conversationId: sessionId,
    initialMessages,
    onStreamDone: mode === "api" ? refreshAfterTerminal : undefined,
    onQueued: (receipt, text) => {
      messageQuery.updateMessages(rows =>
        recordQueueReceipt(rows, receipt, text, sessionId, user?.id ?? null));
    },
    onSendError: text => {
      restoreInput(text);
      void materialsQuery.refetch();
    },
  });
  // A run-start event can reach the browser before the session projection
  // commits. Keep looking for its owner until normal live polling takes over.
  useEffect(() => {
    if (mode !== "api" || liveRunId || (!chat.sending && !queue.length)) return;
    const timer = setInterval(() => {
      void queryClient.refetchQueries(
        { queryKey: qk.session(projectId, sessionId, mode), exact: true },
        { cancelRefetch: false },
      );
    }, 2_000);
    return () => clearInterval(timer);
  }, [mode, liveRunId, chat.sending, queue.length, projectId, sessionId, queryClient]);

  const insertMutation = useMutation({
    mutationFn: ({ item, runId }: { item: SessionMessage; runId: string }) =>
      interjectQueuedInput(projectId, sessionId, item.commandId!, runId),
    onSuccess: (receipt, { item }) => {
      const update = { runId: receipt.runId, sequence: receipt.messageSequence, inputStatus: receipt.status };
      messageQuery.updateMessages(rows => rows?.map(row =>
        row.id === item.id && row.inputStatus === "queued" ? { ...row, ...update } : row));
      // Hydration is suspended during this tab's stream. Keep its observer alive.
      chat.setMessages(rows => rows.some(row => row.id === item.id) ? rows : [...rows, {
        id: item.id, role: "user", text: item.content, commandId: item.commandId, interjection: true, ...update,
      }]);
    },
    onSettled: refreshTurn,
    onError: error => pushError(error instanceof ApiError && error.status === 409
      ? t({ zh: "消息或本轮状态已变化，未插入。请查看最新队列。", en: "The message or turn changed. Check the updated queue." })
      : error.message),
  });
  // 「别处发起、这个标签页没在流式跟的那一轮」—— 由后端的 view 指名，不再
  // 从 /runs 快照里自己挑。那份快照是进页面时拍的，新会话第一轮跑着的时候
  // 没人刷新它，只靠它 header 会误报「Ready」（见 inspector-run-ids 的注释）。
  const recoveredLiveRunId = !chat.sending && session?.execution.phase === "alive"
    ? session.execution.runId
    : null;
  // 检查器读 owning run —— 来源以消息流为权威（runs 列表是进页面时的快照，
  // 新会话第一轮跑着的时候没人刷新它，只靠它右栏就是空的）。见 inspectorRunIds。
  const inspectorRootRunIds = useMemo(
    () => inspectorRunIds(chat.messages, chat.terminal.runId, sessionRunsQuery.data?.items),
    [chat.messages, chat.terminal.runId, sessionRunsQuery.data],
  );
  // owning run 的状态表 —— 右栏用它判"被打断"还是"真在跑"（进程被杀的 run
  // 没有任何终态事件，只看事件流会永远转圈）。
  // 「哪些 owning run 没走到终点就断了」—— 一个集合，由后端的 view 回答。
  // 以前这里传的是一整张状态表，消费方还得自己知道哪些状态算"被打断"。
  const interruptedRunIds = useMemo(() => new Set(
    (sessionRunsQuery.data?.items ?? [])
      .filter((run) => run.view.phase === "interrupted"
        || run.view.outcome === "failed" || run.view.outcome === "cancelled" || run.view.outcome === "incomplete")
      .map((run) => run.id),
  ), [sessionRunsQuery.data]);
  // /chat 的草稿会拼接整轮文字。获得 runId 后交给时间线展示，不能作为最终答复去重。
  const localDraft = chat.sendingAssistantId
    ? chat.messages.findLast(message => message.id === chat.sendingAssistantId && message.runId)
    : undefined;
  // 回复回声去重：每条 assistant 消息的正文，供它窗口下的时间线滤掉同文叙述。
  const replyTextByRun = useMemo(() => {
    const map = new Map<string, string>();
    for (const message of chat.messages) {
      if (message !== localDraft && message.role === "assistant" && message.runId?.trim() && message.text.trim()) {
        map.set(message.runId, message.text);
      }
    }
    return map;
  }, [chat.messages, localDraft]);
  const resetChat = chat.reset;
  const runSegmentsByMessage = useMemo(() => {
    // 时间穿插归属：一条消息名下渲染它的 sequence 窗口内发生的活动段，
    // 不再把整个 run 压到最后一条消息下面（见 messageRunSegments 的说明）。
    const segments = messageRunSegments(chat.messages);
    const terminalRunId = chat.terminal.runId;
    if (
      terminalRunId
      && !chat.sending
      && !segments.some((segment) => segment.runId === terminalRunId)
    ) {
      // 这一轮的 run 还没被任何持久消息认领（消息刷新与 runId 回写有竞态）：
      // 兜底挂在最后一条消息的开放尾窗上。
      const lastMessage = chat.messages.at(-1);
      if (lastMessage) {
        const maxSequence = chat.messages.reduce(
          (max, m) => (typeof m.sequence === "number" && m.sequence > max ? m.sequence : max),
          Number.NEGATIVE_INFINITY,
        );
        segments.push({
          messageId: lastMessage.id,
          runId: terminalRunId,
          window: { start: maxSequence, end: null },
          interjection: false,
        });
      }
    }
    const byMessage = new Map<string, MessageRunSegment[]>();
    for (const segment of segments) {
      byMessage.set(segment.messageId, [...(byMessage.get(segment.messageId) ?? []), segment]);
    }
    return byMessage;
  }, [chat.messages, chat.sending, chat.terminal.runId]);
  const runViews = useMemo(() => new Map(
    sessionRunsQuery.data?.items.map(run => [run.id, run.view]),
  ), [sessionRunsQuery.data]);
  const [expandedRuns, setExpandedRuns] = useState<ReadonlySet<string>>(() => new Set());
  const historyControls = useMemo(() => {
    const first = new Map<string, string>();
    for (const [messageId, segments] of runSegmentsByMessage) {
      if (savedMessages.get(messageId)?.inputStatus === "unused") continue;
      for (const { runId } of segments) if (!first.has(runId)) first.set(runId, messageId);
    }
    return first;
  }, [runSegmentsByMessage, savedMessages]);
  const recoveredRunNeedsStandalone = Boolean(
    recoveredLiveRunId && !chat.messages.some((message) => message.runId === recoveredLiveRunId),
  );
  // 判据读**局面**，不读状态词：`terminal.status` 那一版是前端最后一处手写的
  // run 状态名单，而名单必然漏新写法（[[护栏要扫盘不要写名单]]）。
  const showTransientRun = chat.sending
    || chat.terminal.view?.waitingOn != null;
  const transientRunHasCanonicalOwner = Boolean(
    chat.messages.at(-1)?.runId,
  );
  // 「在等人回答什么」以**会话**为准，不以这次流式连接为准。
  //
  // 2026-08-10 实测：一轮无人值守 E2E 撞上 submit_job 的高危审批，静默挂了两
  // 小时。问题、选项、连逐字的待执行命令都完整躺在 execution_events 表里，
  // 但审批 UI 只挂在 `showTransientRun && !transientRunHasCanonicalOwner` 上
  // —— 也就是**只要这个 run 在库里登记过就永不显示**，而真实科研 run 全都
  // 登记过。于是"等人"这个状态，人这一侧永远看不见问题。
  //
  // canonical 优先、transient 兜底：后者只覆盖 run 还没登记的那几百毫秒。
  /**
   * 「输入交给谁」—— **一个纯函数算一次**，下面所有渲染点照着它走。
   *
   * 这里曾经是三份各自演化的东西：`canonicalPause`（会话那份）、
   * `chat.terminal.pause`（流式那份）、以及一句 `livePause = A ?? B` 决定谁赢；
   * 再加上组件自己那道 `status === "waiting_human"` 名单。四个判据，
   * 2026-09-01 分叉了 6 小时 25 分。
   */
  const inputPlan = useMemo(
    () => (session
      ? sessionInputPlan({ session, messages: chat.messages, sending: chat.sending, lang })
      : null),
    [session, chat.messages, chat.sending, lang],
  );

  // 卡片画在哪条消息下面，由 `sessionInputPlan` 一并算出（anchorMessageId）——
  // 它和"画不画"是同一个判断的两面，分开算就会出现"藏了消息、没出现卡片"。
  const pauseAnchorMessageId = inputPlan?.kind === "prompt" ? inputPlan.anchorMessageId : null;
  const fixtureLiveBundle = useMemo(
    () => (mode === "fixture" && liveRunId ? showcaseRunBundle(projectId, sessionId, liveRunId, lang) : undefined),
    [mode, liveRunId, projectId, sessionId, lang],
  );
  const liveBanner = useMemo(
    () => projectSessionLiveBanner({
      turnRunning: Boolean(
        chat.sending
        || (!chat.sending
          && session?.execution.waitingOn?.kind !== "human"
          && session?.execution.waitingOn?.kind !== "permission"
          && session?.execution.phase === "alive"),
      ),
      waitingPause: inputPlan?.kind === "prompt" ? inputPlan.pause : null,
      events: fixtureLiveBundle?.events ?? liveEventsQuery.data,
      lang,
    }),
    [chat.sending, session?.execution.phase, session?.execution.waitingOn?.kind, inputPlan, fixtureLiveBundle?.events, liveEventsQuery.data, lang],
  );
  const requestedReview = useSearchParams().get("review");
  const reviewRef = useRef<HTMLDivElement>(null);
  const [promptVisible, setPromptVisible] = useState(false);
  useEffect(() => {
    const target = reviewRef.current;
    if (inputPlan?.kind !== "prompt" || !target) return;
    const observer = new IntersectionObserver(([entry]) => setPromptVisible(entry.isIntersecting));
    observer.observe(target);
    return () => observer.disconnect();
  }, [inputPlan?.kind, pauseAnchorMessageId, reviewId]);
  const lastFocusedReview = useRef<string | null>(null);
  useEffect(() => {
    if (!requestedReview) {
      lastFocusedReview.current = null;
      return;
    }
    if (inputPlan?.kind !== "prompt" || requestedReview !== reviewId
        || lastFocusedReview.current === requestedReview || !reviewRef.current) return;
    lastFocusedReview.current = requestedReview;
    reviewRef.current.focus({ preventScroll: true });
    reviewRef.current.scrollIntoView({ block: "center", behavior: "instant" });
  }, [inputPlan?.kind, pauseAnchorMessageId, requestedReview, reviewId]);

  useEffect(() => {
    // A persisted-message refresh can race the active POST observer. Never let
    // hydration call chat.reset(), which owns abortRef, until that observer has
    // emitted its own terminal frame.
    if (!messageQuery.data || chat.sending) return;
    if (loadedRef.current && hydratedMessagesRef.current === messageQuery.data) return;
    resetChat(initialMessages, !loadedRef.current);
    hydratedMessagesRef.current = messageQuery.data;
    loadedRef.current = true;
  }, [chat.sending, initialMessages, messageQuery.data, resetChat]);

  const hasReadySessionHeader = Boolean(
    session
    && messageQuery.data
    && !((sessionQuery.isError || messageQuery.isError) && !canKeepCachedSession(session, messageQuery.data)),
  );
  useEffect(() => {
    if (!headerSlot) return;
    headerSlot.setHasSessionHeader(hasReadySessionHeader);
    headerSlot.setDrawerEnabled(hasReadySessionHeader && mode === "api");
    return () => {
      headerSlot.setHasSessionHeader(false);
      headerSlot.setDrawerEnabled(false);
    };
  }, [headerSlot, hasReadySessionHeader, mode]);

  if ((sessionQuery.isLoading && !session) || (messageQuery.isLoading && !messageQuery.data)) {
    return (
      <div className="session-workspace-loading">
        <Skeleton height={70} rounded="sm" />
        <div><Skeleton height={18} rounded="sm" /><Skeleton height={110} rounded="sm" /></div>
      </div>
    );
  }

  if (!session || ((sessionQuery.isError || messageQuery.isError)
    && !canKeepCachedSession(session, messageQuery.data))) {
    const problem = sessionQuery.error ?? messageQuery.error;
    return (
      <div className="session-workspace-error" role="alert">
        <h1>{t({ zh: "无法加载会话", en: "Could not load this session" })}</h1>
        {/* 对面违约（ContractViolation）的 message 是写给排查的人的诊断，不照念。 */}
        <p>{problem instanceof Error && !(problem instanceof ContractViolation) ? problem.message : t({ zh: "请稍后重试。", en: "Please try again later." })}</p>
        <Link href={`/projects/${encodeURIComponent(projectId)}/chat`}><ChevronLeft size={13} />{t({ zh: "打开项目", en: "Open project" })}</Link>
      </div>
    );
  }

  const canDrive = session.capabilities.includes("drive");
  const activeDriver = sessionHasActiveDriver(session);
  const isDriver = sessionIsDrivenBy(session, user?.id);
  const isArchived = session.lifecycleStatus === "archived";
  /**
   * 「这个人能不能对这个会话动手」—— **只有后端答**（`answer.via !== "none"`）。
   *
   * 此前这里再算一遍驾驶权租约，而后端同时也在算能力与归档。两半的交集才是
   * 真的"能不能"，却没有任何一层持有那个交集 —— `canSend=true` 和一个灰着的
   * 输入框可以同时成立。fixture 模式没有后端，只读。
   */
  const canCompose = mode === "api" && inputPlan?.kind !== "locked";
  // 会话局面由 payload 直接给成品，不再依赖 /runs 列表 —— 于是「这份列表可
  // 信吗」这个问题连同它那块错误横幅一起消失了。
  /**
   * ── 局面只有一个答案 ────────────────────────────────────────────────────
   *
   * 这里曾经是**五个各自不同输入的布尔**：会话状态、恢复出来的 run 的状态、
   * 这次流式连接的终态，三个来源两两组合。它们能互相矛盾，而且确实矛盾过 ——
   * 2026-08-27 现场「Queued 徽章 + 转圈 + 一个按下去回 409 的停止按钮」就是
   * 三个布尔各答各的。
   *
   * 现在只问后端那一次现算（`session.execution`）。本地只补一件后端不知道的
   * 事：这个标签页此刻正在发送（`chat.sending`）。
   */
  const view = session.execution;
  const stopping = Boolean(view.stopping || (view.phase === "alive" && view.runId &&
    stopMutation.variables === view.runId && (stopMutation.isPending || stopMutation.isSuccess)));
  const pauseRecovery = view.pauseRecovery;
  const continuation = continueTarget(view);
  const waitingForInput = view.waitingOn?.kind === "human"
    || view.waitingOn?.kind === "permission";
  const targets = composerTargets(view, waitingForInput, stopping);
  const activeQuestion = inputPlan?.kind === "prompt" && !stopping ? inputPlan.pause : undefined;
  const backgroundRunActive = Boolean(
    !chat.sending && (stopping || !waitingForInput) && view.phase === "alive",
  );
  /**
   * 「这一轮在跑」—— 不分是这个标签页发起的（chat.sending）还是别处发起的
   * （backgroundRunActive）。
   *
   * 状态徽标原来只认后者，于是自己刚发出去的那一轮跑着的时候，徽标显示
   * 「就绪」—— 旁边的按钮正在转圈。同一块屏幕上两个互相矛盾的答案。
   */
  const turnRunning = chat.sending || backgroundRunActive;
  // 换模型那句话读它（见 turnInFlightRef）。三个来源合成一个问题的答案：
  // 正在发 / 正在跑 / 停在等人处，都算"这一轮在飞"。
  turnInFlightRef.current = waitingForInput || backgroundRunActive || chat.sending;
  // 只有"确实还能停"的 run 才给按钮。判据不是"看起来像在跑"，而是后端用
  // **`/stop` 自己那个谓词**算出来的 `canStop` —— 亮着就一定停得掉。
  const stoppableRunId = view.phase === "alive" && view.canStop ? view.runId : null;
  const stopCurrentRun = canCompose && stoppableRunId
    ? () => stopMutation.mutate(stoppableRunId)
    : undefined;
  const resourceNotice = stopping ? undefined : view.resourceNotice;
  /**
   * 「这个人能不能对这个会话动手」—— 已经在开车的，和**能接管**的，都算。
   *
   * 此前这里是 `isDriver`，另外单给一个「Take control」按钮去拿驾驶权。可是
   * 发消息这条路早就是"打字即接管"（`sendText` 里那段 acquireDriver）——
   * 于是同一件事有两套规矩：输入框自己会接管，菜单里的操作却要你先去按另一个
   * 按钮，不按就只能看着一排灰的。Take control 按钮删掉之后，这条路必须补上，
   * 不然那些操作就真的没有入口了。
   */
  // 「这个人能不能对这个会话动手」与输入框是**同一个**答案。此前这里另算
  // 一遍（isDriver || canAcquire），于是同一件事有两套规矩：输入框自己会
  // 接管，菜单里的操作却要先按另一个按钮。
  const canOperate = mode === "api" && session.source === "canonical" && canCompose;
  const openConflicts = (sessionConflicts ?? []).filter((conflict) => conflict.status === "open");
  const canPublish = mode === "api"
    && session.capabilities.includes("publish")
    && !!changeSet
    && !!sessionConflicts
    && changeSet.filesChanged > 0
    && changeSet.worktreeClean
    && openConflicts.length === 0;
  const canResolve = mode === "api" && session.capabilities.includes("resolve") && openConflicts.length > 0;
  const disabledReason = mode === "fixture"
    ? t({ zh: "演示数据，只能查看。", en: "Demo data is read-only." })
    : isArchived
      ? t({ zh: "会话已归档，只能查看。", en: "This session is archived and read-only." })
      : !canDrive
        ? t({ zh: "你只能查看这个会话，不能发送消息。", en: "You can view this session but cannot send messages." })
        : !isDriver
          ? activeDriver
            // 原文还写着「或租约到期」—— 驾驶权租约 2026-09-05 已删，开车的是最近发话的人。
            ? t({ zh: "{name} 正在使用这个会话，你只能查看。", en: "{name} is working in this session; you can only view it." }, { name: session.driverLabel })
            : undefined
          : undefined;

  /**
   * 从前这里先去拿驾驶权再执行 —— 驾驶权租约 2026-09-05 删了，「谁在开」现在
   * 是后端现算的（最近一条用户消息的作者），没有可拿的东西。留下这层薄壳只
   * 是为了不动它十几个调用点的形状。
   */
  const withDriver = async <T,>(action: () => Promise<T> | T): Promise<T> => action();

  /**
   * **一次提交只走这一条路** —— 输入框和待答卡片都到这里。
   *
   * 收的是构造好的 `Answer`（answer.ts 是整个前端唯一判断"有没有东西可发"
   * 的地方），所以这里没有空文本判断可写。此前这里是 `sendText` + `send` +
   * `answerHuman` 三层薄包装，内容全是各自的守卫和一个手工闩（answeringRef）；
   * 8-31 改了两层守卫、hook 那层原样 —— 只点选项不写附言时一次点击在四层里
   * 静默消失（2026-09-03，cuib）。
   *
   * 返回类型非 void：每条分支都要交出一个结果，裸 `return;` 是编译错误；
   * 不是 `sent` 的结果都当场说出来，没有"点了没反应"这一种。
   */
  const dispatch = async (answer: Answer, target?: InputTarget, budgetMinutes?: number,
    uploads?: UploadGroup[]): Promise<SubmitOutcome> => {
    if (!canCompose) return { kind: "locked" };
    // 「先拿驾驶权」这一步随租约一起删了（2026-09-05）：没有可拿的东西了。
    // `driver_unavailable` 这个结果因此不再产生 —— 它留在 SubmitOutcome 里
    // 只是为了让别的调用点不必同时改形状。
    // The displayed turn is part of the user's intent. The server admits
    // it under the session lock and returns its durable receipt.
    const budget = budgetMinutes ? { duration_minutes: budgetMinutes } : undefined;
    return { kind: "sent", dispatch: chat.send(answer, target, budget, submissionFiles(uploads ?? [])) };
  };

  const checkProgress = async (question: string) => {
    if (!liveRunId) return;
    const receipt = { runId: liveRunId, question, reading: true };
    setProgressReply(receipt);
    // Reuse the run-scoped event cursor. Never cancel the live reader or
    // send an extra command that could be interpreted as a new assignment.
    const fresh = await liveEventsQuery.refetch({ cancelRefetch: false });
    setProgressReply(current => current === receipt
      ? { ...receipt, reading: false, failed: fresh.isError } : current);
  };

  const renderComposer = ({
    draft, setDraft, pasteAsFile, preparingDraft, withPreparedDraft, draftPasteAttachments, draftWarning,
  }: DraftEditor) => {
    const uploadingFiles = addingFiles || preparingDraft;
    const requestStop = view.phase === "alive" && !draftPasteAttachments && !draftWarning ? stopRequest(draft) : null;
    const withFiles = picked.length > 0 || Boolean(draftPasteAttachments);
    const sendTarget = targets.queue && (withFiles || requestsNextTurn(draft)) ? targets.queue : targets.send;
    const minutes = !draftWarning && !turnRunning && !waitingForInput && !activeQuestion && !sendTarget
      ? taskMinutes(draft) : undefined;
    const typedStopId = requestStop && canCompose && !stopping && mode === "api" ? view.runId : null;

    const send = async (target?: InputTarget) => {
      if (!canCompose || draftWarning) return;
      if (requestStop) {
        if (stopping || !typedStopId) {
          pushInfo(stopping
            ? t({ zh: "已在停止本轮，没有新建任务。", en: "Already stopping. No new task was created." })
            : t({ zh: "本轮暂时无法停止，消息未排队。", en: "This run cannot be stopped yet. Nothing was queued." }));
          return;
        }
        stopMutation.mutate(typedStopId, {
          onSuccess: () => {
            setDraft(current => current === draft ? requestStop.remainder : current);
            pushInfo(requestStop.remainder
              ? t({ zh: "已请求停止本轮。后续说明保留在输入框中，未自动执行。", en: "Stop requested. The rest is saved as a draft and will not run automatically." })
              : t({ zh: "已请求停止本轮。", en: "Stop requested for this turn." }));
          },
        });
        return;
      }
      await withPreparedDraft(async text => {
        const composed = composeReply(text, activeQuestion);
        if (composed === null) {
          pushError(t({ zh: "没有可发送的内容。", en: "There is nothing to send." }), t({ zh: "未发送", en: "Not sent" }));
          return false;
        }
        // Preparing long pastes may just have produced new receipt IDs.
        const selected = uploadDraft.getState().picked;
        const issue = uploadIssue(selected);
        if (issue) {
          pushError(issue === "duplicate"
            ? t({ zh: "本次有同名附件，请移除其中一份或改名后重新上传。", en: "Remove a duplicate filename or rename and upload it again." })
            : t({ zh: "每条消息最多可附带 32 份文件。", en: "Attach up to 32 files per message." }));
          return false;
        }
        if (selected.length && waitingForInput) {
          pushError(t({ zh: "请先回答当前问题，再发送附件。", en: "Answer the current question before sending attachments." }));
          return false;
        }
        const destination = progressTarget(target, text, {
          liveRunId, stopping, answering: Boolean(activeQuestion || waitingForInput),
          hasFiles: Boolean(draftPasteAttachments || pendingFile || uploadingFiles || selected.length),
        });
        const outcome = await dispatch(composed, destination, minutes, selected);
        if (outcome.kind === "sent") {
          uploadDraft.setState(state => ({ picked: state.picked.filter(row => !selected.includes(row)) }));
        }
        if (outcome.kind === "locked") pushError(t({ zh: "当前无法向这个会话发送消息。", en: "This session can't receive messages right now." }), t({ zh: "未发送", en: "Not sent" }));
        return outcome.kind === "sent";
      });
    };

    return (
      <>
        {draftWarning}
        {pendingFile && canCompose && (
          <div className="composer-intent draft-warning material-conflict" role="status">
            {t({ zh: "「{name}」同名但内容不同。原文件已保留，新文件尚未上传。",
              en: "“{name}” has different contents. The original is intact. The new file has not been uploaded.",
            }, { name: pendingFile.name })}
            <button type="button" disabled={uploadingFiles} onClick={() => {
              const copy = new File([pendingFile], suggestedName,
                { type: pendingFile.type, lastModified: pendingFile.lastModified });
              dismissConflict();
              addFiles([copy]);
            }}>{t({ zh: "另存为 {name}", en: "Save as {name}" }, { name: suggestedName })}</button>
            <button type="button" onClick={dismissConflict}>{t({ zh: "放弃这次上传", en: "Discard upload" })}</button>
            {conflicts.length > 1 && t({ zh: "（另有 {n} 份同名文件）", en: " ({n} more conflicts)" }, { n: conflicts.length - 1 })}
          </div>
        )}
        {minutes && (
          <div className="composer-intent" role="status">{t({
            zh: "本次任务限时 {minutes} 分钟，从提交起算。已提交的远端作业可能继续运行。",
            en: "Time limit for this task: {minutes} min from submission. Remote jobs may keep running.",
          }, { minutes })}</div>
        )}
        {typedStopId && (
          <div className="composer-intent" role="status">{t({
            zh: "回车将请求停止本轮。后续说明会留在输入框里。",
            en: "Enter requests a stop. Additional instructions stay in the editor.",
          })}</div>
        )}
        <TurnQueue items={queue} actorId={canCompose ? user?.id : undefined}
          running={turnRunning} stopping={stopping} waitingForInput={waitingForInput}
          withdrawing={withdrawMutation.isPending ? withdrawMutation.variables.id : null}
          inserting={insertMutation.isPending ? insertMutation.variables.item.id : null}
          onInsert={targets.queue ? item => insertMutation.mutate({ item, runId: targets.queue!.run_id }) : undefined}
          onWithdraw={item => withdrawMutation.mutate(item)} />
        <ChatComposer
          draft={draft}
          setDraft={setDraft}
          onSend={() => void send(sendTarget)}
          stopIntent={Boolean(typedStopId)}
          sending={chat.sending}
          running={turnRunning}
          queueing={sendTarget?.mode === "next" || sendTarget?.mode === "after_stop"}
          draftBlocked={Boolean(draftWarning)}
          placeholder={stopping
            ? t({ zh: "正在停止。现在发送的消息将开启下一轮", en: "Stopping. Send a message for the next turn" })
            : activeQuestion?.kind === "permission"
            ? t({ zh: "可以先询问风险或说明限制。授权请明确说明操作或点选后确认", en: "Ask about risks or limits. To authorize, give explicit permission or select and confirm" })
            : activeQuestion
            ? t({ zh: "直接回答、补充条件，或追问原因", en: "Reply, add conditions, or ask a question" })
            : targets.queue
            ? t({ zh: "输入“进度如何？”即时查看。要排队，可以说“跑完再…”", en: "Ask “Status?” for progress. Start with “Next turn, …” to queue" })
            : turnRunning
            ? t({ zh: "正在启动，可以先写下一条消息", en: "Starting. You can draft your next message" })
            : t({ zh: "描述下一步研究任务，或提一个问题", en: "Describe the next research task or ask a question" })}
          onStop={typedStopId ? () => void send() : stopCurrentRun}
          stopping={stopping && (!view.canStop || stopMutation.isPending || stopMutation.isSuccess)}
          // 后端一直支持中途插话（同一入口机械分流成 routed=interject）。
          // 这条路以前只有换个标签页/刷新之后才走得通 —— 发起那一轮的页面
          // 自己被 sending 锁着。接上。
          canInterject={mode === "api" && canCompose}
          onQueue={canCompose && targets.queue && sendTarget?.mode === "steer" ? () => void send(targets.queue) : undefined}
          onPasteFiles={canCompose ? addFiles : undefined}
          onLongPaste={mode === "api" && canCompose ? pasteAsFile : undefined}
          uploadingFiles={uploadingFiles}
          attachments={(draftPasteAttachments || addingFiles || materials.length + picked.length + parked.length > 0) && <>
            {draftPasteAttachments}
            {addingFiles && <ul aria-live="polite">
              {pendingUploads.map(({ mutationId, file, queued }) => (
                <li key={mutationId}>
                  <span className="composer-upload">
                    {queued ? t({ zh: "等待上传", en: "Queued" }) : t({ zh: "正在上传", en: "Uploading" })}
                    {" · "}{file.name} · {formatBytes(file.size)}
                  </span>
                </li>
              ))}
            </ul>}
            {picked.length > 0 && <ul aria-label={t({ zh: "本次发送的附件", en: "Attachments for this message" })}>
              {picked.map(group => (
                <li key={group.key}>
                  <button type="button" disabled={uploadingFiles}
                    onClick={() => uploadDraft.setState({ picked: picked.filter(row => row.key !== group.key) })}>
                    <span>{t({ zh: "本次发送", en: "Sending" })} · {group.labels.join(", ")}</span>
                    <X size={13} aria-label={t({ zh: "移除", en: "Remove" })} />
                  </button>
                </li>
              ))}
            </ul>}
            {parked.length > 0 && canCompose && <ul aria-label={t({ zh: "未选中的暂存附件", en: "Unselected attachments" })}>
              {parked.map(group => (
                <li key={group.key}>
                  <button type="button" disabled={uploadingFiles} onClick={() => selectUpload(group)}>
                    <Paperclip size={13} aria-hidden="true" />
                    <span>{group.retryOf
                      ? t({ zh: "本次使用暂存原件", en: "Attach saved originals" })
                      : t({ zh: "加入本次", en: "Attach" })} · {group.labels.join(", ")}</span>
                  </button>
                </li>
              ))}
            </ul>}
            {materials.length > 0 && (
              <ul aria-label={t({ zh: "会话附件", en: "Session attachments" })}>
                {materials.map((file) => (
                  <li key={file.path}>
                    <button type="button" title={file.path} onClick={() => openWorkspaceFile(file.path)}>
                      <Paperclip size={13} aria-hidden="true" />
                      <span>{file.name}{typeof file.sizeBytes === "number" && ` · ${formatBytes(file.sizeBytes)}`}</span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </>}
          // 输入框开不开、为什么不开：同一个 plan，一个答案。
          disabled={preparingDraft || (!(stopping && canCompose) && !canUseComposer(inputPlan))}
          disabledReason={
            inputPlan?.kind === "locked"
              ? inputPlan.reason
              : undefined
          }
          context={(
            <SessionComposerBar
              science={science}
              contextWindow={contextWindow}
              target={storedTarget}
              targets={canSetTarget && !executionTargets.isError ? executionTargets.data?.targets : []}
              targetBusy={targetMutation.isPending}
              targetLocked={view.phase === "alive" || waitingForInput || stopping || chat.sending || !!pauseRecovery}
              onTargetChange={canSetTarget ? (next) => targetMutation.mutate(next) : undefined}
              mode={approval.mode}
              wildcard={approval.wildcard}
              onModeChange={(next) => modeMutation.mutate(next)}
              modeBusy={modeMutation.isPending || projectQuery.isLoading}
              canChangeMode={mode === "api" && (session.capabilities ?? []).includes("manage_settings")}
              modelLabel={session.modelBackendName ?? null}
              modelId={session.modelBackendId ?? null}
              models={(modelBackendsQuery.data ?? [])
                .filter((backend) => (
                  backend.id === session.modelBackendId
                  || !backend.roles
                  || backend.roles.length === 0
                  || backend.roles.includes("reasoning")
                ))
                .map((backend) => ({
                  id: backend.id,
                  label: modelBackendDisplayName(backend, lang),
                  detail: [modelBackendModelLabel(backend, lang), backend.base_url ?? t({ zh: "托管", en: "Managed" })]
                    .filter(Boolean)
                    .join(" · "),
                  ready: backend.status === "ready",
                }))}
              modelSyncState={api.lastModelSyncState(projectId)}
              modelListError={modelBackendsQuery.isError}
              onRefreshModels={() => void modelBackendsQuery.refetch()}
              onModelChange={(backendId) => modelMutation.mutate(backendId)}
              modelBusy={modelMutation.isPending || modelBackendsQuery.isLoading}
              onUseModelAsProjectDefault={mode === "api" && session.modelBackendId && session.capabilities.includes("manage_settings")
                ? () => modelDefaultMutation.mutate(session.modelBackendId!) : undefined}
              branch={session.gitBranch ?? null}
              // 与面板同一个答案（见 sessionUnpublishedCount）：session 字段只数
              // ChangeItem，而研究产出是直接提交进 session 分支的，那个数常年为
              // 0 —— chip 会说"无未发布改动"，而分支上躺着几十个文件。
              unpublishedCount={sessionUnpublishedCount(changeSet, session.unpublishedChangeCount)}
              onOpenChanges={() => {
                setChangesOpen((open) => {
                  const next = !open;
                  if (next) {
                    // 面板刚挂载，等一帧再滚到它。
                    requestAnimationFrame(() => {
                      document
                        .querySelector(".session-changes-panel")
                        ?.scrollIntoView({ behavior: "smooth", block: "nearest" });
                    });
                  }
                  return next;
                });
              }}
              onAddFiles={addFiles}
              addingFile={uploadingFiles}
              canAddFile={mode === "api" && canCompose}
              maxFileBytes={session.materialMaxBytes}
              state={
                stopping ? { kind: "stopping" } : waitingForInput
                  ? { kind: "answering" }
                  : turnRunning
                    ? { kind: "running" }
                    : canCompose
                      ? { kind: "idle" }
                      : { kind: "readonly", reason: disabledReason ?? t({ zh: "你对这个会话只有查看权限", en: "You only have view access to this session" }) }
              }
            />
          )}
        />
      </>
    );
  };

  const answerHuman = async (answer: Answer) => {
    if (mode === "fixture") {
      const picked = answer.kind === "choice" ? answer.label : undefined;
      pushSuccess(
        picked
          ? t({ zh: "演示模式：已选择「{choice}」（不会向后端发送请求）", en: "Demo mode: selected '{choice}' (no backend request sent)" }, { choice: picked })
          : t({ zh: "演示模式：已收到你的回复（不会向后端发送请求）", en: "Demo mode: response captured (no backend request sent)" }),
      );
      return;
    }
    const outcome = await dispatch(answer);
    if (outcome.kind === "locked") pushError(t({ zh: "当前无法向这个会话发送消息。", en: "This session can't receive messages right now." }), t({ zh: "未发送", en: "Not sent" }));
  };

  /**
   * **能点的那张卡，全页面只在这里构造一次。**
   *
   * 它只由 `inputPlan.kind === "prompt"` 产生 —— 也就是后端刚刚回答过
   * 「入口就是这张卡」。没有 `resumable`、没有可选的 `onAnswer`：
   * "看起来能点其实点不了"这个状态构造不出来。
   *
   * 挂在哪儿（锚定在提问那条消息下面，还是列表底部）是**位置**问题，
   * 由 `pauseAnchorMessageId` 决定；画不画是**入口**问题，由 plan 决定。
   * 这两件事此前搅在一起，各写一遍，其中一遍是坏的。
   */
  const answerPrompt = !stopping && inputPlan?.kind === "prompt" ? (
    <div ref={reviewRef} tabIndex={-1}>
      <DraftAwarePrompt
        key={`pause-${inputPlan.pause.offerId ?? inputPlan.anchorMessageId ?? "tail"}`}
        source={draftSource}
        pause={inputPlan.pause}
        submitting={chat.sending || addingFiles || draftSource.preparingDraft}
        onAnswer={answerHuman}
      />
    </div>
  ) : null;

  const projectName = projectQuery.data?.name ?? "";
  const showProjectCrumb = Boolean(projectName && projectName !== session.title);
  const sessionHeaderNode = (
    <header className="session-workspace-header">
      {/* 顶栏只留会话名称和常用操作。执行进展在消息和输入框旁展示；
          冲突在改动面板里处理，避免再用常驻标签重复这些信息。 */}
      <div className="session-header-primary">
        {showProjectCrumb && (
          <>
            <span className="session-crumb-project" title={projectName}>{projectName}</span>
            <span className="session-crumb-sep" aria-hidden="true">/</span>
          </>
        )}
        <SessionTitle
          session={session}
          editable={canOperate}
          onRename={(title) => withDriver(() => mutations.rename.mutateAsync({ sessionId, title }))}
        />
      </div>
      <div className="session-header-actions">
        {mode === "api" && (
          <details className="session-workspace-branch-menu">
            <summary
              aria-label={t({ zh: "研究工作区", en: "Research workspace" })}
              title={t({ zh: "研究工作区与分支", en: "Research workspaces & branches" })}
            >
              <GitBranch size={14} />
            </summary>
            <div className="session-workspace-branch-popover">
              <ResearchWorkspaces projectId={projectId} workspaceId={session.researchWorkspace?.id} canWrite={canOperate} />
            </div>
          </details>
        )}
        {mode === "api" && (
          <button
            type="button"
            className={`session-inspector-toggle${inspectorOpen ? " is-active" : ""}`}
            aria-pressed={inspectorOpen}
            onClick={() => inspectorOpen ? closePanel() : openResearchTab()}
          >
            <Route size={13} />{t({ zh: "执行过程", en: "Run details" })}</button>
        )}
        <details>
          <summary aria-label={t({ zh: "会话操作", en: "Session actions" })}><MoreHorizontal size={15} /></summary>
          <div onClick={(event) => {
            if (!(event.target instanceof Element) || !event.target.closest("a, button")) return;
            const menu = event.currentTarget.closest("details");
            menu?.removeAttribute("open");
            menu?.querySelector("summary")?.focus();
          }}>
            <Link href={`?${mode === "fixture" ? "mode=demo&" : ""}view=execution`}><History size={13} />{t({ zh: "执行历史", en: "Execution history" })}</Link>
            <button type="button" onClick={() => setAboutOpen(true)}>
              <Info size={13} />{t({ zh: "会话信息", en: "Session details" })}</button>
            {/* 与后端同一个条件（drive_session）：包里是整棵原始运行目录，只读成员
                看得到会话、拿不走它 —— 按钮也就不给他看，免得点了只换来一句权限错误。 */}
            {mode === "api" && session.source === "canonical" && canDrive && diagnostics.map(item => (
              <button key={item.scope} type="button" disabled={item.disabled}
                onClick={item.onSelect} title={item.title}>
                <FileArchive size={13} />{item.label}
              </button>
            ))}
            {/* 「项目有更新」不在菜单里：它曾打开本会话自己的改动面板，那里既看不到
                项目新提交了什么，也没有可做的操作。项目有新提交这件事写在「会话信息」
                的「项目更新」一行。 */}
            {/* 后端的 POST /runs/{id}/cancel 一直都在，前端从未调过 —— 研究员
                看着 agent 往错误方向跑（E2E v18：冻结协议里有 1000x 量纲错误）
                除了等它跑完或关浏览器什么都做不了。只在真有可停的 run 时出现。*/}
            {canOperate && stoppableRunId && (
              <button
                type="button"
                className="session-menu-sectioned"
                disabled={stopMutation.isPending}
                onClick={() => void withDriver(() => stopMutation.mutate(stoppableRunId!)).catch(() => {})}
              >
                <Square size={13} />{t({ zh: "停止执行", en: "Stop run" })}</button>
            )}
            {canOperate && (
              <button
                type="button"
                className={stoppableRunId ? undefined : "session-menu-sectioned"}
                disabled={undoMutation.isPending}
                onClick={() => void withDriver(() => undoMutation.mutate()).catch(() => {})}
                title={t({ zh: "撤销会记录在历史中，已定稿的成果无法撤销", en: "The undo is kept in history. Finalized outputs can't be undone." })}
              ><Undo2 size={13} />{t({ zh: "撤销上次文件改动", en: "Undo last file change" })}</button>
            )}
            {canOperate && (
              <button
                type="button"
                disabled={resetMutation.isPending || backgroundRunActive}
                onClick={() => void withDriver(() => resetMutation.mutate()).catch(() => {})}
                // 清的是助手的上下文，界面上的消息不会消失 —— 所以叫「清空上下文」。
                title={backgroundRunActive
                  ? t({ zh: "执行中无法清空上下文", en: "Can't clear the context while a run is in progress" })
                  : t({ zh: "助手将不再参考之前的对话；记忆、知识库和成果都会保留", en: "The assistant stops using the earlier conversation. Memory, knowledge base and outputs are kept." })}
              ><Eraser size={13} />{t({ zh: "清空上下文", en: "Clear context" })}</button>
            )}
            {/* 收起不需要持有 driver：后端 archive 只要 drive_session 能力。
                前端原来跟着 canEdit（= 你是当前 driver）走，于是"没有活跃
                driver"的会话在界面上什么都做不了。 */}
            {mode === "api" && session.source === "canonical" && !isArchived && (
              <button
                type="button"
                className="session-menu-sectioned"
                disabled={mutations.archive.isPending}
                onClick={() => mutations.archive.mutate(sessionId, {
                  onSuccess: ({ outcome }) => {
                    if (outcome === "deleted") router.replace(`/projects/${encodeURIComponent(projectId)}/chat`);
                  },
                })}
              >
                <Archive size={13} />{t({ zh: "归档会话", en: "Archive session" })}</button>
            )}
          </div>
        </details>
      </div>
    </header>
  );

  return (
    <WorkspaceFileOpenerProvider
      projectId={projectId}
      sessionId={sessionId}
      // 与右栏同一个开关 —— 两处取值必须一致，见 provider 的 enabled 注释。
      enabled={mode === "api"}
      onOpenFile={openWorkspaceFile}
    >
    <main className="session-workspace">
      {headerSlot?.host ? createPortal(sessionHeaderNode, headerSlot.host) : sessionHeaderNode}

      {/* worker 起来时持久化前提没成立 / 修好了 / 同一个问题连续出现：挂在会话上的一条非模态条幅
          （RFC_WORKER_START_IS_NOT_A_GATE §3.3）。修复按钮只给能驱动会话的人 —— 和后端同一个条件。 */}
      <SessionEnvironmentBanner
        projectId={projectId}
        sessionId={sessionId}
        enabled={mode === "api" && session.source === "canonical"}
        canDrive={canDrive}
      />

      <SessionAboutDrawer
        projectId={projectId}
        sessionId={sessionId}
        enabled={mode === "api"}
        open={aboutOpen}
        onClose={() => setAboutOpen(false)}
        facts={sessionAboutFacts(session, lang)}
      />

      {mode === "fixture" && <p className="session-fixture-provenance">{t({ zh: "演示数据，不是真实的项目记录", en: "Demo data · not real project history" })}</p>}

      <WorkspacePanelHost
        projectId={projectId}
        enabled={mode === "api"}
        mainClassName="session-document-canvas"
        filesTab={{
          render: (active) => (
            <SessionFilesPanel
              active={active}
              projectId={projectId}
              sessionId={sessionId}
              onOpenFile={openWorkspaceFile}
            />
          ),
        }}
        outputsTab={{ render: (active) => <SessionOutputsPanel key={`${projectId}:${sessionId}`}
          projectId={projectId} sessionId={sessionId} active={active} onOpenFile={openWorkspaceFile} /> }}
        progressTab={{ render: () => <SessionProgressPanel projectId={projectId} sessionId={sessionId} /> }}
        memoryTab={{ render: () => <SessionMemoryPanel projectId={projectId} sessionId={sessionId} /> }}
        researchTab={{
          render: () => (
            <SessionInspectorPanel
              key={sessionId}
              projectId={projectId}
              sessionId={sessionId}
              rootRunIds={inspectorRootRunIds}
              interruptedRunIds={interruptedRunIds}
              focus={inspectorFocus}
              onOpenFile={openWorkspaceFile}
            />
          ),
        }}
      >
        {stopping && <StopConfirmationNotice
          key={view.runId} since={view.stoppingSince} refreshing={sessionQuery.isFetching}
          refresh={() => void sessionQuery.refetch({ cancelRefetch: false })}
        />}
        {view.observation && <ObservationDetails data={view.observation} />}
        {view.transcriptIncomplete && view.outcome === "cancelled" && (
          <div className="session-live-strip is-waiting" role="status">
            <div className="session-live-strip-inner">
              <span className="session-live-strip-text">{t({
                zh: "任务已停止。部分执行记录未能载入，请核对已有产物后再继续。",
                en: "Task stopped. Some execution records could not be loaded. Check existing outputs before continuing.",
              })}</span>
            </div>
          </div>
        )}
        {resourceNotice && view.runId && (
          <ResourceHint
            key={`${view.runId}:${resourceNotice.kind}`}
            sessionId={sessionId}
            runId={view.runId}
            notice={resourceNotice}
            onStop={stopCurrentRun}
          />
        )}
        {!stopping && liveBanner && (liveBanner.kind !== "waiting" || !promptVisible) && (
          <div
            className={`session-live-strip is-${liveBanner.kind}${liveBanner.kind === "waiting" && liveBanner.isPermission ? " is-permission" : ""}`}
            role="status"
            aria-live="polite"
          >
            <div className="session-live-strip-inner">
              <span className="session-live-strip-dot" aria-hidden="true" />
              {liveBanner.kind === "running" ? (
                <>
                  <strong className="session-live-strip-badge">{liveBanner.nodeLabel}</strong>
                  <span className="session-live-strip-text">{liveBanner.headline}</span>
                  {liveBanner.progressMeta && (
                    <small className="session-live-strip-meta">{liveBanner.progressMeta}</small>
                  )}
                  {mode === "api" && liveRunId && !waitingForInput && progressReply?.runId !== liveRunId && (
                    <button type="button" className="session-live-strip-action"
                      onClick={() => void checkProgress(t({ zh: "本轮进展", en: "Run progress" }))}>
                      {t({ zh: "查进度", en: "Check progress" })}
                    </button>
                  )}
                  {liveBanner.targetNode && mode === "api" && (
                    <button
                      type="button"
                      className="session-live-strip-action"
                      onClick={() => openNodeDetail(liveBanner.targetNode!)}
                    >
                      {t({ zh: "查看执行过程", en: "Inspect" })}
                    </button>
                  )}
                </>
              ) : (
                <>
                  <strong className="session-live-strip-badge">{liveBanner.badge}</strong>
                  {liveBanner.fromNode && <em className="session-live-strip-from">{liveBanner.fromNode}</em>}
                  <span className="session-live-strip-text">{liveBanner.headline}</span>
                  <button
                    type="button"
                    className="session-live-strip-action"
                    onClick={() => reviewRef.current?.scrollIntoView({ behavior: "smooth", block: "center" })}
                  >
                    {t({ zh: "去处理", en: "Respond" })}
                  </button>
                </>
              )}
            </div>
          </div>
        )}
        {progressReply && progressReply.runId === liveRunId && !stopping && !waitingForInput && (
          <aside className="session-observation session-progress-answer" role="status">
            <strong>{progressReply.question}</strong>
            <div>{progressReply.reading
              ? t({ zh: "已收到，正在读取本轮进展…", en: "Checking this run’s latest events…" })
              : progressReply.failed
                ? t({ zh: "未能刷新执行记录。请重试，原任务不受影响。", en: "Could not refresh events. Retry without interrupting the task." })
                : progressAnswer(liveEventsQuery.data ?? [], sessionId, liveRunId, lang)}</div>
            <button type="button" className="session-live-strip-action" disabled={progressReply.reading}
              onClick={() => void checkProgress(progressReply.question)}>
              {t({ zh: "刷新进度", en: "Refresh progress" })}
            </button>
            <button type="button" className="session-live-strip-action" onClick={() => setProgressReply(null)}>
              {t({ zh: "收起", en: "Dismiss" })}
            </button>
          </aside>
        )}
        <ChatPage
          sessionKey={`${projectId}:${sessionId}`}
          messages={chat.messages}
          history={messageQuery.history}
          greeting={t({ zh: "这个会话要研究什么？", en: "What should this research session accomplish?" })}
          emptyDescription={turnRunning
            ? t({ zh: "这个会话正在后台运行，进展会自动显示在这里。", en: "This session is running in the background. Progress will appear here automatically." })
            : materials.length
            ? t({ zh: "可以直接提问，已有材料无需重新上传。", en: "Ask a question without uploading the available materials again." })
            : t({ zh: "直接提问，或拖入表格、论文和代码，告诉我你想核对什么。", en: "Ask a question or drop in data, a paper or code and tell me what to check." })}
          error={chat.error}
          onDropFiles={canCompose ? addFiles : undefined}
          composer={<DraftComposer source={draftSource}>{renderComposer}</DraftComposer>}
          bodyOwnedByAccessory={(message) => message.id === pauseAnchorMessageId || message.id === localDraft?.id}
          renderMessageAction={mode === "api" ? message => (
            <FeedbackButton compact target={messageTarget(projectId, sessionId, message, savedMessages.get(message.id))} />
          ) : undefined}
          renderMessageAccessory={(message) => {
            // 卡片只有**一个**渲染表达式（下面 `answerPrompt`），锚定与兜底
            // 位置共用它。此前是两处各写一遍：一处把 waitingOn 翻译对了，
            // 另一处把 `phase` 当状态传了进去 —— 而只有"呈递没有身份"时才会
            // 走到后者，于是缺陷藏了 5 天，直到一次 request_human_input 撞上。
            const pausePrompt = message.id === pauseAnchorMessageId ? answerPrompt : null;
            const segments = runSegmentsByMessage.get(message.id);
            const saved = savedMessages.get(message.id);
            const status = saved?.inputStatus ?? message.inputStatus;
            const receipt = <InputReceipt key={message.id} status={status}
              onEdit={canCompose ? () => restoreInput(message.text) : undefined} />;
            if (!segments?.length || status === "unused") return <>{receipt}{pausePrompt}</>;
            // 插话消息**是** run 的挂载点（messageRunSegments 把 run 名下每条消息
            // 都当挂载点 —— 之后的活动才渲染在它下面）。这里曾经另有一条"没有
            // segment 的用户消息"槽位分支去画它的回执/答复，可带 runId 的消息
            // 必然有 segment，那条分支永远走不到：让位做了、接住没做，答复两头
            // 落空（#766 实拍）。现在锚到插话的答复由它自己的窗口实例画。
            return [...segments.map((segment) => {
              const runId = segment.runId;
              const policy = deferRunHistory(runViews.get(runId), sessionRunsQuery.isPending,
                mode !== "api" || runId === liveRunId || runId === chat.terminal.runId
                || runId === localDraft?.runId || message.id === pauseAnchorMessageId);
              if (policy === "wait") return null;
              const expanded = expandedRuns.has(runId);
              const control = policy === "fold" && historyControls.get(runId) === message.id ? (
                <button
                  key={`history:${runId}`}
                  type="button"
                  className="chat-history-action"
                  aria-expanded={expanded}
                  onClick={() => setExpandedRuns(current => {
                    const next = new Set(current);
                    if (next.has(runId)) next.delete(runId);
                    else next.add(runId);
                    return next;
                  })}
                >
                  <Route size={13} aria-hidden />
                  {expanded ? t({ zh: "收起执行记录", en: "Hide run log" })
                    : t({ zh: "展开执行记录", en: "Show run log" })}
                </button>
              ) : null;
              if (policy === "fold" && !expanded) return control;
              const segmentFixture = mode === "fixture"
                ? showcaseRunBundle(projectId, sessionId, segment.runId, lang)
                : undefined;
              return [control, (
                <SessionCanonicalRunAccessory
                  key={`${segment.runId}@${segment.window.start}`}
                  runId={segment.runId}
                  fixtureDetail={segmentFixture?.detail}
                  fixtureEvents={segmentFixture?.events}
                  turnReplyText={replyTextByRun.get(segment.runId)}
                  onOpenNodeDetail={mode === "api" ? openNodeDetail : undefined}
                  sequenceWindow={segment.window}
                  interjectionMessageId={segment.interjection ? message.id : undefined}
                  enabled={mode === "api"}
                  submitting={chat.sending && segment.runId === liveRunId && segment.window.end === null}
                  localDraft={segment.runId === localDraft?.runId && segment.window.end === null ? localDraft.text : undefined}
                />
              )];
            }), receipt, pausePrompt];
          }}
        >
          {view.networkReviews?.map(item => {
            const target = networkReviewTarget(view, item.eventId);
            return (
              <div key={item.eventId} className="chat-inline-error" role="status">
                <strong>{t({ zh: "未获联网授权", en: "Network access not approved" })} · {item.host}</strong>
                <span>{item.node} · {item.blockerId} · {item.target} · {item.scope === "descendants"
                  ? t({ zh: "本次运行和子运行", en: "This run and descendants" })
                  : t({ zh: "仅本次运行", en: "This run only" })}</span>
                <span>{[item.reason, item.whatFor].filter(Boolean).join(" · ")}</span>
                {target ? (
                  <>
                    <small>{t({
                      zh: "请先核对已有材料和在途作业。申请复核不会授权，仍需在新的授权卡上确认。",
                      en: "Check existing materials and jobs first. Review grants no access. Decide on the new permission card.",
                    })}</small>
                    {canCompose && (!chat.sending || view.phase === "alive") && queue.length === 0 && (
                      <button type="button" className="btn-secondary" onClick={() => {
                        const answer = composeText(item.prompt);
                        if (answer) void dispatch(answer, target);
                      }}>{view.phase === "alive"
                        ? t({ zh: "已核对，仍缺材料，本轮结束后复核", en: "Still missing · Review after this turn" })
                        : t({ zh: "已核对，仍缺材料，申请复核", en: "Still missing after checking · Request review" })}</button>
                    )}
                  </>
                ) : (
                  <small>{t({ zh: "本轮结束后可核对是否仍需取件。", en: "Check whether retrieval is still needed when this turn ends." })}</small>
                )}
              </div>
            );
          })}
          {canCompose && continuation && !chat.sending && !science?.busy && queue.length === 0 && (
            <button type="button" className="btn-secondary" onClick={() => {
              const answer = composeText(t({ zh: "继续上次任务，先核对已有成果和已提交作业。", en: "Continue the previous task. Check existing results and submitted jobs first." }));
              if (answer) void dispatch(answer, continuation);
            }}>{t({ zh: "继续上次任务", en: "Continue previous task" })}</button>
          )}
          {pauseRecovery && (
            <div className="chat-inline-error" role="status">
              <strong>{t({ zh: "原审核已中断", en: "Review interrupted" })}</strong>
              <span>{pauseRecovery.message}</span>
              <button type="button" className="btn-secondary" disabled={pauseRecoveryMutation.isPending}
                onClick={() => pauseRecoveryMutation.mutate(pauseRecovery.id)}>
                {t({ zh: "清理失效审核", en: "Clear expired review" })}
              </button>
            </div>
          )}
          {(view.completions ?? []).map((completion) => (
            <div key={completion.runId} className="chat-inline-error" role="status">
              <strong>{t({ zh: "交付尚未核实", en: "Delivery needs verification" })}</strong>
              <span>{completion.notice ?? t({ zh: "已有成果保留，修正交付条件后可以继续。", en: "Existing work is retained. Continue after resolving the delivery conditions." })}</span>
              {!completion.recoverable && <small>{t({ zh: "现场保存失败；保持当前运行，恢复存储后重试。", en: "Saving failed. Keep this runtime open and retry after restoring storage." })}</small>}
              {completion.canResume && <button type="button" className="btn-secondary" disabled={completionMutation.isPending}
                onClick={() => completionMutation.mutate(completion.runId)}>
                {t({ zh: "继续核实交付", en: "Resume delivery verification" })}
              </button>}
            </div>
          ))}
          {recoveredLiveRunId && recoveredRunNeedsStandalone && (
            <SessionCanonicalRunAccessory
              runId={recoveredLiveRunId}
              fixtureDetail={fixtureLiveBundle?.detail}
              fixtureEvents={fixtureLiveBundle?.events}
              enabled={mode === "api"}
              submitting={false}
              // 这条 standalone accessory 也要能点开右栏 —— 漏掉它，正在跑
              // 的那张卡（最常被点的一张）就是死的（2026-08-18 实测）。
              onOpenNodeDetail={mode === "api" ? openNodeDetail : undefined}
            />
          )}
          {/*
            待答卡片没有锚点时的位置：列表底部。这**不是第二条渲染路径** ——
            画的是上面那同一个 `answerPrompt` 表达式，只是挂在别处。
            "没有锚点"是一个机械可判的明确情形（消息上没有对得上的 offerId），
            不是一条会各自演化的分支。
          */}
          {!pauseAnchorMessageId && answerPrompt}
          {backgroundRunActive && !recoveredLiveRunId && (
            <ChatRunActivity activities={[]} running view={view} />
          )}
          {showTransientRun && !transientRunHasCanonicalOwner && (
            <ChatRunActivity
              activities={chat.activities}
              running={chat.sending}
              view={view}
            />
          )}
          {/* 「N files changed」汇总面板不常驻（2026-08-17 用户拍板）：每次
              改动已经以内联卡（"Edited foo.py +17 -0"）在发生的位置原地显示，
              改完接着往下输出。这里只在两种情况出现：点了 composer 的
              changes chip（要 publish / 看全量 diff 的时候），或有待解决的
              合并冲突（不弹出来没人知道要处理）。 */}
          {(changesOpen || openConflicts.length > 0) && <SessionChangesPanel
            session={session}
            changeSet={changeSet}
            conflicts={sessionConflicts}
            loading={changeSetQuery.isLoading || (fetchConflicts && conflictsQuery.isLoading)}
            error={changeSetQuery.error ?? (fetchConflicts ? conflictsQuery.error : null) ?? mutations.publish.error ?? mutations.resolveConflict.error}
            canPublish={canPublish}
            canResolve={canResolve}
            publishing={mutations.publish.isPending}
            resolving={mutations.resolveConflict.isPending}
            onPublish={() => {
              if (!changeSet) return;
              runFreshSessionPublish(
                () => mutations.publish.reset(),
                () => mutations.publish.mutate({
                  sessionId,
                  message: `Publish ${changeSet.filesChanged} Session file change${changeSet.filesChanged === 1 ? "" : "s"}`,
                }),
              );
            }}
            onResolve={(conflictId, choice) => mutations.resolveConflict.mutate({ sessionId, conflictId, choice })}
            initiallyExpanded={changesOpen}
            requested={changesOpen}
          />}
        </ChatPage>
      </WorkspacePanelHost>
    </main>
    </WorkspaceFileOpenerProvider>
  );
}
