"use client";

import { recalledProjectSession } from "@/features/sessions/api/session-repository";
import { useProjectSessions } from "@/features/sessions/hooks/useSessions";
import { researchSessionId } from "../lib/research-session";

/** 只有项目级入口才需要推断会话，分支 B 的新活动不能把 A 的视图切过去。 */
export function useProjectTruthSession(projectId: string, sessionId?: string): {
  sessionId: string | undefined;
  isLoading: boolean;
} {
  const sessions = useProjectSessions(sessionId ? undefined : projectId);
  let remembered = null;
  if (!sessionId && sessions.data) {
    try { remembered = recalledProjectSession(projectId); } catch { /* Web storage disabled */ }
  }
  return {
    sessionId: researchSessionId(sessionId, sessions.data ?? [], remembered),
    isLoading: !sessionId && sessions.isLoading,
  };
}
