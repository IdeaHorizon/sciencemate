"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/features/auth";
import { useProject } from "@/features/projects/hooks/useProjects";
import { canStartSession, NEW_SESSION_TITLE } from "@/features/projects/lib/project-entry";
import { Button, Empty, Skeleton } from "@/shared/ui";
import { latestSessionId, recalledProjectSession, type SessionDataMode } from "../api/session-repository";
import { useProjectSessions, useSessionMutations } from "../hooks/useSessions";
import { useT } from "@/shared/i18n";

export function ProjectChatRedirect({ projectId, mode = "api" }: { projectId: string; mode?: SessionDataMode }) {
  const t = useT();
  const router = useRouter();
  const { user } = useAuth();
  const project = useProject(projectId);
  const sessions = useProjectSessions(projectId, mode);
  const { create } = useSessionMutations(projectId);
  const canCreate = canStartSession(user, project.data, mode);
  const opening = create.isPending || create.isSuccess;
  // Use a fresh sidebar result during a poll. Archive/delete invalidates the
  // list immediately, so a stale result must still wait for its replacement.
  const current = sessions.isSuccess && (!sessions.isFetching || !sessions.isStale) ? sessions.data : undefined;

  useEffect(() => {
    if (!current || opening) return;
    const remembered = recalledProjectSession(projectId);
    const validRemembered = current.find((session) => session.id === remembered && session.lifecycleStatus !== "archived");
    const sessionId = validRemembered?.id ?? latestSessionId(current);
    const suffix = mode === "fixture" ? "?mode=demo" : "";
    if (sessionId) {
      router.replace(`/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}${suffix}`);
      return;
    }
  }, [mode, opening, projectId, router, current]);

  if (sessions.isError) {
    return (
      <div className="session-workspace-error" role="alert">
        <h1>{t({ zh: "无法加载会话列表", en: "Could not load sessions" })}</h1>
        <p>{sessions.error instanceof Error ? sessions.error.message : t({ zh: "请稍后重试。", en: "Please try again later." })}</p>
        <button type="button" onClick={() => void sessions.refetch()}>{t({ zh: "重试", en: "Retry" })}</button>
      </div>
    );
  }

  const hasSession = current?.some((session) => session.lifecycleStatus !== "archived");
  if (!current || hasSession || project.isLoading) {
    return (
      <div className="session-redirect-loading">
        <Skeleton height={54} rounded="sm" />
        <span>{t({ zh: "正在打开会话…", en: "Opening session…" })}</span>
      </div>
    );
  }

  return (
    <Empty
      title={t({ zh: "当前项目没有可继续的会话", en: "No active sessions in this project" })}
      hint={canCreate ? undefined : t({ zh: "你可以从顶部查看项目文件、成果和进展。", en: "You can view project files, outputs and progress above." })}
      action={canCreate && (
        <Button variant="primary" loading={opening} onClick={() => create.mutate(t(NEW_SESSION_TITLE), {
          onSuccess: (session) => router.replace(`/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(session.id)}`),
        })}>
          {t({ zh: "新建会话", en: "New session" })}
        </Button>
      )}
    />
  );
}
