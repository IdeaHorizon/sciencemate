"use client";

import { useCallback } from "react";
import { skipToken, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useAuth } from "@/features/auth";
import { readTreeLevels } from "../lib/tree-levels";
import { qk } from "@/lib/query/keys";
import { useLanguage, useT } from "@/shared/i18n";
import { pushError, pushSuccess } from "@/stores/notification";
import {
  archiveProjectSession,
  createProjectSession,
  deleteProjectSession,
  forkProjectSession,
  getProjectSession,
  getSessionChangeSet,
  getSessionProjectTree,
  listSessionConflicts,
  listProjectSessions,
  listSessionMessages,
  publishSessionChanges,
  renameProjectSession,
  resolveSessionConflict,
  restoreProjectSession,
  type SessionDataMode,
} from "../api/session-repository";
import { canonicalRunEventRegistry } from "@/features/execution/lib/run-event-registry";
import { prependHistory, unsettledInput, type MessageWindow } from "../lib/message-window";
import { invalidateSessionAfterTerminal } from "../lib/session-terminal-invalidation";
import { clearStaleSessionPublishError } from "../lib/publish-error-policy";
import type { ChatTerminalState } from "@/features/chat";

export function useProjectSessions(
  projectId: string | undefined,
  mode: SessionDataMode = "api",
  options: { enabled?: boolean; refetchInterval?: number | false; refetchInBackground?: boolean } = {},
) {
  const { user } = useAuth();
  // 适配时补的几个字（未命名、项目成员）按这一屏的语言写；换语言时
  // InterfaceSettingsProvider 会刷新使用本地化文本的查询，不用把语言放进 queryKey。
  const lang = useLanguage();
  return useQuery({
    queryKey: projectId ? qk.sessions(projectId, mode) : ["sessions", "none"],
    queryFn: projectId ? ({ signal }) => listProjectSessions(projectId, lang, user, mode, signal) : skipToken,
    enabled: !!projectId && options.enabled !== false,
    refetchInterval: options.refetchInterval ?? false,
    refetchIntervalInBackground: options.refetchInBackground ?? false,
    // A visible sidebar must catch up immediately after background polling stops.
    refetchOnWindowFocus: options.refetchInterval ? "always" : false,
  });
}

export function useSession(projectId: string, sessionId: string, mode: SessionDataMode = "api") {
  const { user } = useAuth();
  const lang = useLanguage();
  return useQuery({
    queryKey: qk.session(projectId, sessionId, mode),
    queryFn: ({ signal }) => getProjectSession(projectId, sessionId, lang, user, mode, signal),
    refetchOnWindowFocus: mode === "api" ? "always" : false,
    refetchInterval: (q) => {
      const view = q.state.data?.execution;
      if (mode !== "api" || view?.phase !== "alive") return false;
      if (!view.runId || view.stopping || view.waitingOn || q.state.error
        || view.observation?.recordingDelayed
        || (view.observation && view.observation.observer !== "connected")) return 3_000;
      return canonicalRunEventRegistry.hasRecentActivity(`${sessionId}:${view.runId}`) ? 15_000 : 3_000;
    },
  });
}

export function useSessionMessages(projectId: string, sessionId: string, mode: SessionDataMode = "api") {
  const lang = useLanguage();
  const cache = useQueryClient();
  const key = qk.sessionMessages(projectId, sessionId, mode);
  const query = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => listSessionMessages(projectId, sessionId, lang, mode, {
      signal, current: () => cache.getQueryData<MessageWindow>(key),
    }),
    refetchOnWindowFocus: mode === "api" ? "always" : false,
    refetchInterval: (q) => mode === "api" && q.state.data?.items.some(unsettledInput) ? 2_000 : false,
  });
  const before = query.data?.before;
  const history = useQuery({
    queryKey: qk.sessionHistory(projectId, sessionId, mode, before),
    queryFn: before ? ({ signal }) => listSessionMessages(projectId, sessionId, lang, mode, { signal, before }) : skipToken,
    enabled: false,
    gcTime: 0,
    retry: false,
  });
  return {
    ...query,
    data: query.data?.items,
    updateMessages: (update: (items: MessageWindow["items"]) => MessageWindow["items"] | undefined) =>
      cache.setQueryData<MessageWindow>(key, window => window && {
        ...window, items: update(window.items) ?? window.items,
      }),
    history: before ? {
      loading: history.isFetching,
      failed: history.isError,
      load: async () => {
        const result = await history.refetch({ cancelRefetch: false });
        if (result.isSuccess) {
          cache.setQueryData<MessageWindow>(key, window => prependHistory(window, before, result.data));
        }
      },
    } : undefined,
  };
}

export function useSessionChangeSet(projectId: string, sessionId: string, enabled = true) {
  return useQuery({
    queryKey: qk.sessionChangeSet(projectId, sessionId),
    queryFn: () => getSessionChangeSet(projectId, sessionId),
    enabled,
  });
}

/** One timer for the root and every visible folder in the same workspace. */
export function useSessionProjectTree(
  projectId: string,
  sessionId: string,
  paths: readonly string[],
  active = true,
) {
  const enabled = !!projectId && active;
  return useQuery({
    queryKey: qk.sessionProjectTree(projectId, sessionId, paths),
    queryFn: ({ signal }) => readTreeLevels(paths,
      (path, expanded) => getSessionProjectTree(projectId, sessionId, path, expanded, signal),
      signal,
    ),
    enabled,
    placeholderData: (previous, query) => query?.queryKey[1] === projectId
      && query.queryKey[2] === sessionId ? previous : undefined,
    staleTime: 0,
    gcTime: 0,
    refetchInterval: enabled ? 5000 : false,
  });
}

export function useSessionConflicts(projectId: string, sessionId: string, enabled = true) {
  return useQuery({
    queryKey: qk.sessionConflicts(projectId, sessionId),
    queryFn: () => listSessionConflicts(projectId, sessionId),
    enabled,
  });
}

export function useSessionTerminalRefresh(projectId: string, sessionId: string) {
  const queryClient = useQueryClient();
  return useCallback(
    (terminal: ChatTerminalState) => invalidateSessionAfterTerminal(
      queryClient,
      projectId,
      sessionId,
      terminal.runId,
    ),
    [projectId, queryClient, sessionId],
  );
}

export function useSessionMutations(projectId: string) {
  const queryClient = useQueryClient();
  const t = useT();
  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: qk.sidebarPrefix() });
    return queryClient.invalidateQueries({ queryKey: qk.sessionsPrefix(projectId) });
  };
  // A removed session can no longer answer detail, message or workspace queries.
  const invalidateList = () => {
    void queryClient.invalidateQueries({ queryKey: qk.sidebarPrefix() });
    return queryClient.invalidateQueries({ queryKey: qk.sessions(projectId), exact: true });
  };
  const invalidateRevisionState = () => Promise.all([
    invalidate(),
    queryClient.invalidateQueries({ queryKey: qk.artifacts(projectId) }),
  ]);
  const create = useMutation({
    mutationFn: (title: string) => createProjectSession(projectId, title),
    onSuccess: () => { void invalidate(); },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "新建会话失败", en: "Could not create session" })),
  });
  const rename = useMutation({
    mutationFn: ({ sessionId, title }: { sessionId: string; title: string }) => renameProjectSession(projectId, sessionId, title),
    onSuccess: () => { void invalidate(); },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "重命名失败", en: "Could not rename session" })),
  });
  const archive = useMutation({
    mutationFn: (sessionId: string) => archiveProjectSession(projectId, sessionId),
    // 空会话是被**删掉**的，不是归档 —— 后端在 outcome 里说了做了哪一件，
    // 这里照着讲。两种结果讲同一句话，人会以为它还躺在归档里。
    onSuccess: (result) => {
      if (result.outcome === "deleted") void invalidateList();
      else void invalidate();
      pushSuccess(result.outcome === "deleted"
        ? t({ zh: "空会话已删除", en: "Empty session deleted" })
        : t({ zh: "会话已归档", en: "Session archived" }));
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "归档失败", en: "Could not archive session" })),
  });
  const restore = useMutation({
    mutationFn: (sessionId: string) => restoreProjectSession(projectId, sessionId),
    onSuccess: () => {
      void invalidate();
      pushSuccess(t({ zh: "会话已恢复", en: "Session restored" }));
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "恢复会话失败", en: "Could not restore session" })),
  });
  const fork = useMutation({
    mutationFn: ({ sessionId, title }: { sessionId: string; title?: string }) =>
      forkProjectSession(projectId, sessionId, { title, forkWorkspace: true }),
    onSuccess: () => {
      void invalidate();
      pushSuccess(t({ zh: "已分叉出新的独立研究会话", en: "Forked into a new independent session" }));
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "分叉会话失败", en: "Could not fork session" })),
  });
  const remove = useMutation({
    mutationFn: (sessionId: string) => deleteProjectSession(projectId, sessionId, true),
    onSuccess: () => {
      void invalidateList();
      pushSuccess(t({ zh: "会话已永久删除", en: "Session permanently deleted" }));
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "删除会话失败", en: "Could not delete session" })),
  });
  const publish = useMutation({
    mutationFn: ({ sessionId, message }: { sessionId: string; message?: string }) =>
      publishSessionChanges(projectId, sessionId, message),
    onSuccess: (published) =>
      pushSuccess(t({ zh: "改动已发布（版本 {sha}）", en: "Changes published (revision {sha})" }, { sha: published.commitSha.slice(0, 8) })),
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "发布失败", en: "Could not publish changes" })),
    onSettled: () => invalidateRevisionState(),
  });
  const resolveConflict = useMutation({
    mutationFn: ({
      sessionId,
      conflictId,
      choice,
    }: {
      sessionId: string;
      conflictId: string;
      choice: "use_project" | "use_proposed";
    }) => resolveSessionConflict(projectId, sessionId, conflictId, choice),
    onSuccess: () => {
      clearStaleSessionPublishError(() => publish.reset());

    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "解决冲突失败", en: "Could not resolve the conflict" })),
    onSettled: () => invalidateRevisionState(),
  });
  return { create, rename, archive, restore, fork, remove, publish, resolveConflict };
}
