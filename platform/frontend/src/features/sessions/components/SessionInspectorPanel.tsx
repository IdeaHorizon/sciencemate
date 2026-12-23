"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueries, useQuery } from "@tanstack/react-query";
import { API_BASE_URL, api } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { useInterfaceSettings } from "@/features/settings/InterfaceSettingsProvider";
import { createExecutionReadClient } from "@/features/execution/lib/execution-read-client";
import type { ExecutionEvent } from "@/features/execution/lib/execution-event";
import { eventReadPolicy } from "@/features/execution/lib/run-event-recovery";
import {
  mergeCanonicalRunEvents,
  readCanonicalRunEventsAfter,
} from "@/features/execution/lib/run-event-reader";
import { createHistoryQueue, publicationChanged } from "../lib/inspector-history";
import { projectResearchFlow } from "@/features/execution/lib/research-flow";
import { ResearchFlowView } from "@/features/execution/components/ResearchFlowView";
import { useT, useLanguage } from "@/shared/i18n";

function combineHistories(queries: readonly { isLoading: boolean; data?: ExecutionEvent[] }[]) {
  return {
    histories: queries.map(query => query.data),
    loading: queries.some(query => query.isLoading),
  };
}

/**
 * 右栏「执行过程」面板：因果研究流程图与决策驾驶舱。
 *
 * 顶部固定呈现现状（此刻在做什么）、四阶段进度与假说裁决摘要；
 * 主体按真实因果时间线纵向呈现完整研究流程、关键决策拐点、以及
 * 「遇到什么问题 → 如何调整」的配对链路。底层工具日志按需展开，不喧宾夺主。
 *
 * 真相源：
 * - 执行事件流：与对话列共用同一批 React Query key（qk.runEvents）
 * - 账本历史：/repository/records?includeHistory=true（含 research_state 版本链与 review_critique）
 */
export function SessionInspectorPanel({
  projectId,
  sessionId,
  rootRunIds,
  interruptedRunIds,
  focus,
  onOpenFile,
}: {
  projectId?: string;
  sessionId: string;
  /** 会话的 owning run id 列表，按时间序（消息流权威，见 inspectorRunIds）。 */
  rootRunIds: readonly string[];
  /** 哪些 owning run 没走到终点就断了 —— 一个集合，不是一份状态名单。 */
  interruptedRunIds?: ReadonlySet<string>;
  /** 左栏状态卡点过来时要定位的节点；nonce 让同一节点连点两次也生效。 */
  focus?: { nodeType: string; stepId?: string; nonce: number } | null;
  /** 点击产物芯片时，在右栏打开对应文件预览。 */
  onOpenFile?: (path: string) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const { settings } = useInterfaceSettings();
  const containerRef = useRef<HTMLDivElement>(null);
  const openedFocus = useRef<typeof focus>(null);
  const [expandedStepIds, setExpandedStepIds] = useState<Set<string>>(() => new Set());

  const client = useMemo(() => createExecutionReadClient({
    baseUrl: API_BASE_URL,
    fetchImpl: (input, init) => api.fetchWithAuth(input, init),
  }), []);

  const readHistory = useMemo(() => createHistoryQueue(), []);
  const { histories, loading } = useQueries({
    queries: rootRunIds.map((runId) => ({
      queryKey: qk.runEvents(sessionId, runId),
      ...eventReadPolicy(true, false),
      queryFn: ({ signal }: { signal: AbortSignal }) => readHistory(signal, async () => mergeCanonicalRunEvents(
        [],
        await readCanonicalRunEventsAfter(client, sessionId, runId, 0, signal, 1000),
        sessionId,
        runId,
      )),
      staleTime: Number.POSITIVE_INFINITY,
      structuralSharing: false,
    })),
    combine: combineHistories,
  });

  const recordsQuery = useQuery({
    queryKey: qk.projectRecordsHistory(projectId ?? "", sessionId),
    queryFn: ({ signal }) => api.getProjectRecords(projectId!, sessionId, undefined, { includeHistory: true, view: "flow", signal }),
    enabled: Boolean(projectId),
    refetchOnMount: "always",
    retry: false,
  });

  const perRunEvents = useMemo(
    () => histories.filter((data): data is ExecutionEvent[] => Boolean(data?.length)),
    [histories],
  );
  const publications = useRef(new Map<string, string>());
  const pendingRefresh = useRef<number | null>(null);
  const { refetch: refetchRecords } = recordsQuery;
  useEffect(() => {
    if (!projectId || !publicationChanged(publications.current, sessionId, rootRunIds, histories)) return;
    if (pendingRefresh.current !== null) return;
    pendingRefresh.current = window.setTimeout(() => {
      pendingRefresh.current = null;
      void refetchRecords();
    }, 150);
  }, [projectId, sessionId, rootRunIds, histories, refetchRecords]);
  useEffect(() => () => {
    if (pendingRefresh.current !== null) window.clearTimeout(pendingRefresh.current);
    pendingRefresh.current = null;
  }, [projectId, sessionId]);

  const flow = useMemo(
    () => projectResearchFlow(perRunEvents, {
      records: recordsQuery.data?.records ?? [],
      interruptedRunIds,
      lang,
    }),
    [perRunEvents, recordsQuery.data?.records, interruptedRunIds, lang],
  );

  const toggleStepExpand = useCallback((stepId: string) => {
    setExpandedStepIds((prev) => {
      const next = new Set(prev);
      if (next.has(stepId)) next.delete(stepId);
      else next.add(stepId);
      return next;
    });
  }, []);

  const highlightElement = useCallback((el: Element | null) => {
    if (!el) return false;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("is-focused");
    window.setTimeout(() => el.classList.remove("is-focused"), 2000);
    return true;
  }, []);

  const jumpToId = useCallback((id: string) => {
    const root = containerRef.current;
    if (!root) return;
    const byFlowId = root.querySelector(`[data-flow-id="${CSS.escape(id)}"]`);
    const byStepId = root.querySelector(`[data-step-id="${CSS.escape(id)}"]`);
    highlightElement(byFlowId ?? byStepId);
  }, [highlightElement]);

  // 左栏状态卡点击「查看详情」→ 精确定位到本次派发卡片、展开其执行过程并高亮。
  useEffect(() => {
    if (!focus || openedFocus.current === focus) return;
    const root = containerRef.current;
    if (!root) return;
    const stepItems = flow.items.filter((item) => item.kind === "step");
    const target = focus.stepId
      ? stepItems.find((item) => item.stepId === focus.stepId)
      : stepItems.findLast((item) => item.nodeType === focus.nodeType);
    if (!target) return;

    setExpandedStepIds((prev) => {
      if (prev.has(target.stepId)) return prev;
      const next = new Set(prev);
      next.add(target.stepId);
      return next;
    });

    const el = root.querySelector(`[data-step-id="${CSS.escape(target.stepId)}"]`);
    if (highlightElement(el)) {
      openedFocus.current = focus;
    }
  }, [focus, flow.items, highlightElement]);

  return (
    <div
      ref={containerRef}
      className="session-inspector-content"
      aria-label={t({ zh: "执行过程", en: "Run details" })}
    >
      <ResearchFlowView
        model={flow}
        loading={loading}
        trace={settings.execution_detail === "trace"}
        expandedStepIds={expandedStepIds}
        onToggleStepExpand={toggleStepExpand}
        onOpenFile={onOpenFile}
        onJumpToId={jumpToId}
      />
    </div>
  );
}
