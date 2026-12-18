import type { ResearchSession } from "@/features/sessions/types";
import { qk } from "../../../lib/query/keys.ts";

export function researchMemoryKey(projectId: string, sessionId?: string) {
  return [...qk.projectMemory(projectId), sessionId ?? null] as const;
}

export function researchReviewKey(projectId: string, sessionId?: string) {
  return [...qk.projectMemory(projectId), "reviews", sessionId ?? null] as const;
}

// 会话只用来定位后端工作区。共享工作区里的对话仍然读取同一份研究记录。
export function researchSessionId(
  sessionId: string | undefined,
  sessions: readonly Pick<ResearchSession, "id" | "updatedAt" | "lifecycleStatus">[],
  remembered: string | null,
) {
  if (sessionId) return sessionId;
  const active = sessions.filter((session) => session.lifecycleStatus !== "archived");
  return active.find((session) => session.id === remembered)?.id
    ?? active.sort((a, b) => Date.parse(b.updatedAt) - Date.parse(a.updatedAt))[0]?.id;
}

/** Accept existing learning-workspace links alongside the canonical toolbar parameter. */
export function projectToolSession(query: Pick<URLSearchParams, "get">) {
  return query.get("sessionId") || query.get("session_id") || undefined;
}

export function projectToolHref(projectId: string, tool: string, sessionId?: string) {
  const root = `/projects/${encodeURIComponent(projectId)}`;
  if (sessionId) {
    const id = encodeURIComponent(sessionId);
    if (tool === "chat") return `${root}/sessions/${id}`;
    if (["memory", "research-state", "files", "outputs"].includes(tool)) return `${root}/${tool}?sessionId=${id}`;
  }
  return `${root}/${tool}`;
}
