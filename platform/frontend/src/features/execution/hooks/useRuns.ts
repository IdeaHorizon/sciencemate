"use client";

import { useEffect, useMemo, useState } from "react";
import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { API_BASE_URL, api, type RunDetailResponse } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { useLanguage } from "@/shared/i18n";
import {
  invalidateSessionAfterTerminal,
  invalidateSessionLifecycle,
} from "@/features/sessions/lib/session-terminal-invalidation";
import { assertCanonicalRunDetail } from "../lib/run-detail-contract";
import { createExecutionReadClient } from "../lib/execution-read-client";
import type { ExecutionEvent } from "../lib/execution-event";
import {
  mergeCanonicalRunEvents,
  readCanonicalRunEventsAfter,
} from "../lib/run-event-reader";
import { readCanonicalRunEventStream } from "../lib/run-event-stream";
import {
  readCanonicalRunEventStreamViaWs,
  WebSocketTransportUnavailableError,
} from "../lib/run-event-ws";
import { canonicalRunEventRegistry, type RunEventRegistrySnapshot } from "../lib/run-event-registry";
import { eventReadFailure, eventReadPolicy, historyRefreshInterval } from "../lib/run-event-recovery";

const DETAIL_REFRESH_EVENT_KINDS = new Set([
  "decision.required",
  "decision.resolved",
  "permission.required",
  "permission.resolved",
  "run.paused",
  "run.suspended",
  "run.resumed",
  "run.interrupt_requested",
  "run.retrying",
  "run.recovering",
]);

export function useProjectRuns(projectId: string | undefined, limit = 50) {
  return useQuery({
    queryKey: projectId ? qk.runs(projectId, limit) : ["runs", "none"],
    queryFn: projectId ? () => api.listRuns(projectId, limit) : skipToken,
    refetchInterval: 5000,
  });
}

export function useVisibleRuns(limit = 4) {
  return useQuery({
    queryKey: qk.visibleRuns(limit),
    queryFn: () => api.listRuns(undefined, limit),
    refetchInterval: 5000,
  });
}

export function useSessionRuns(sessionId: string, enabled = true, limit = 10) {
  return useQuery({
    queryKey: qk.sessionRuns(sessionId, limit),
    queryFn: ({ signal }) => api.listRuns(undefined, limit, sessionId, signal),
    enabled: enabled && !!sessionId,
  });
}

export function useRunDetail(runId: string | null, enabled = true) {
  return useQuery({
    queryKey: runId ? qk.run(runId) : ["run", "none"],
    queryFn: runId
      ? async ({ signal }) => assertCanonicalRunDetail(await api.getRun(runId, signal), runId)
      : skipToken,
    enabled,
  });
}

export function useRunEvents(
  sessionId: string,
  projectId: string,
  runId: string,
  follow: boolean,
  enabled = true,
) {
  const queryClient = useQueryClient();
  const lang = useLanguage();
  const streamKey = `${sessionId}:${runId}`;
  const [stream, setStream] = useState<{
    key: string; phase: RunEventRegistrySnapshot["phase"]; error?: unknown; draft: string;
  }>();
  const key = useMemo(() => qk.runEvents(sessionId, runId), [runId, sessionId]);
  const client = useMemo(() => createExecutionReadClient({
    baseUrl: API_BASE_URL,
    fetchImpl: (input, init) => api.fetchWithAuth(input, init, { "X-Project": projectId }),
  }), [projectId]);
  const query = useQuery({
    queryKey: key,
    queryFn: async ({ signal }) => {
      const cached = queryClient.getQueryData<ExecutionEvent[]>(key) ?? [];
      try {
        const incoming = await readCanonicalRunEventsAfter(
          client, sessionId, runId, cached.at(-1)?.sequence ?? 0, signal, 1000,
        );
        return mergeCanonicalRunEvents(
          queryClient.getQueryData<ExecutionEvent[]>(key) ?? [], incoming, sessionId, runId,
        );
      } catch (error) {
        if (!signal.aborted) queryClient.setQueryData(qk.runEventFailure(sessionId, runId), eventReadFailure("history", error));
        throw error;
      }
    },
    ...eventReadPolicy(enabled && !!sessionId && !!runId, follow),
    staleTime: Number.POSITIVE_INFINITY,
    structuralSharing: false,
  });

  // A failed manual refresh must not disconnect an already healthy stream.
  const hasSnapshot = query.data !== undefined;
  useEffect(() => {
    // Seed the observer with the completed paginated snapshot. Starting at zero
    // concurrently replayed thousands of old events one at a time, repeatedly
    // rebuilding history and invalidating session state for old lifecycle events.
    if (!enabled || !follow || !hasSnapshot || !sessionId || !projectId || !runId) return;

    const storeEvents = (incoming: ExecutionEvent[], previous?: ExecutionEvent[], added?: ExecutionEvent[]) => {
      if (queryClient.getQueryData(key) === incoming) return;
      let merged: ExecutionEvent[] = [];
      let novel: ExecutionEvent[] = [];
      queryClient.setQueryData<ExecutionEvent[]>(key, (current = []) => {
        // The registry already checked scope, sequence and id conflicts. Only
        // reconcile the full snapshot if a separate fetch raced this delivery.
        if (current === previous && added) {
          novel = added;
          merged = incoming;
          return incoming;
        }
        const knownIds = new Set(current.map((event) => event.id));
        novel = incoming.filter((event) => !knownIds.has(event.id));
        merged = mergeCanonicalRunEvents(current, incoming, sessionId, runId);
        return merged;
      });
      queryClient.setQueryData<RunDetailResponse>(qk.run(runId), (current) => current
        ? { ...current, eventCount: merged.length }
        : current);
      // run 的状态**不在这里合成**。这里曾有一份 RUN_STATUS_BY_EVENT 映射，
      // 把事件 kind 直接写成 run.status 塞进缓存 —— 那是第二个真相源，而且
      // 是唯一一个**没有活性矫正**的：一条运行时早已丢失的 run，只要事件流
      // 里最后一条是 run.started，客户端就会一直显示「运行中」。
      // 状态由后端现算（run_liveness + execution_view），这里只负责让它去问。
      const sawRunLifecycle = novel.some((event) => event.kind.startsWith("run."));
      const needsDetail = novel.some((event) => DETAIL_REFRESH_EVENT_KINDS.has(event.kind));
      if (sawRunLifecycle || needsDetail) {
        void queryClient.invalidateQueries({ queryKey: qk.run(runId), exact: true });
      }
      // run 生命周期事件 → 会话 runs 列表也要追上来。这份列表是很多判断的
      // 依据（standaloneLiveRun 的"在跑吗"、右栏检查器的 owning run 清单），
      // 而它原本只在 turn 终态时刷新 —— 新会话第一轮跑着的时候永远是空快照，
      // header 显示 Ready、右栏显示"还没有节点跑过"（2026-08-17 实测）。
      if (sawRunLifecycle) {
        void queryClient.invalidateQueries({ queryKey: qk.sessionRunsPrefix(sessionId) });
        // session 对象也得跟上：`executionState` 是 run 状态的投影，`title` 由
        // agent 在跑的过程中生成 —— 两者都只在这里之外的「终态」路径被刷新过，
        // 于是一轮跑起来之后顶栏会一直挂着**上一轮**的终态（实测：上一次 503
        // 的 Failed + 标题生成之前那段原始 prompt）。
        void invalidateSessionLifecycle(queryClient, projectId, sessionId);
      } else if (needsDetail) {
        // A decision or permission may arrive before a run pause. Refresh the
        // answer affordance immediately even while live polling is throttled.
        void invalidateSessionLifecycle(queryClient, projectId, sessionId);
      }
      return merged.at(-1)?.sequence ?? 0;
    };

    return canonicalRunEventRegistry.acquire({
      key: streamKey,
      sessionId,
      runId,
      initialEvents: queryClient.getQueryData<ExecutionEvent[]>(key) ?? [],
      readStream: async (afterSequence, signal, onEvent, onToken, onTokenGap, onReady) => {
        if (typeof WebSocket === "function") {
          try {
            return await readCanonicalRunEventStreamViaWs({
              baseUrl: API_BASE_URL,
              token: api.authToken(),
              projectId,
              sessionId,
              runId,
              afterSequence,
              language: lang,
              signal,
              onEvent,
              onToken,
              onTokenGap,
              onReady,
            });
          } catch (error) {
            if (!(error instanceof WebSocketTransportUnavailableError)) throw error;
          }
        }
        return readCanonicalRunEventStream({
          baseUrl: API_BASE_URL,
          fetchImpl: (input, init) => api.fetchWithAuth(input, init, { "X-Project": projectId }),
          sessionId,
          runId,
          afterSequence,
          signal,
          onEvent,
          onToken,
          onTokenGap,
          onReady,
        });
      },
      readFallback: (afterSequence, signal) => readCanonicalRunEventsAfter(
        client,
        sessionId,
        runId,
        afterSequence,
        signal,
        1000,
      ),
      onEvents: storeEvents,
      async onTerminal(end) {
          queryClient.setQueryData<RunDetailResponse>(qk.run(runId), (current) => current
            ? {
                ...current,
                eventCount: queryClient.getQueryData<ExecutionEvent[]>(key)?.length ?? current.eventCount,
                run: { ...current.run, status: end.status },
              }
            : current);
          await invalidateSessionAfterTerminal(queryClient, projectId, sessionId, runId);
          await queryClient.invalidateQueries({ queryKey: qk.sessionRunsPrefix(sessionId) });
      },
    }, (snapshot) => {
      const { phase, error, assistantDraft: draft } = snapshot;
      setStream(prev => prev?.key === streamKey && prev.phase === phase && prev.error === error && prev.draft === draft
        ? prev : { key: streamKey, phase, error, draft });
    });
  }, [client, enabled, follow, hasSnapshot, key, lang, projectId, queryClient, runId, sessionId, streamKey]);

  const current = enabled && follow && stream?.key === streamKey ? stream : undefined;
  const error = query.error ?? current?.error;
  return {
    ...query,
    error,
    isError: query.isError || current?.phase === "error",
    autoRetry: Boolean(historyRefreshInterval(follow, error)),
    polling: current?.phase === "polling",
    reconnecting: current?.phase === "reconnecting" && Boolean(current.error),
    retryRead: () => {
      if (query.isError || !current) void query.refetch({ cancelRefetch: false });
      else canonicalRunEventRegistry.retry(streamKey);
    },
    assistantDraft: current?.draft ?? "",
  };
}
