import type { CurrentUser, Project } from "../../../lib/api";
import { canCreateSessions } from "../../auth/access.ts";
import type { SessionDataMode } from "../../sessions/api/session-repository";

export const NEW_SESSION_TITLE = { zh: "新的研究", en: "New research" };

export function canStartSession(user: CurrentUser | null, project: Project | undefined, mode: SessionDataMode) {
  return mode === "api" && canCreateSessions(user) && project?.status === "active"
    && Boolean(project.capabilities?.includes("drive"));
}

/** Only an explicit project submission creates a session. Opening a project stays read-only. */
export async function createProjectWithSession({
  user, mode, createProject, createSession,
}: {
  user: CurrentUser | null;
  mode: SessionDataMode;
  createProject: () => Promise<Project>;
  createSession: (projectId: string) => Promise<{ id: string }>;
}) {
  const project = await createProject();
  const root = `/projects/${encodeURIComponent(project.id)}`;
  const fallback = { project, href: `${root}/chat` };
  if (!canStartSession(user, project, mode) || project.active_session_count) return fallback;

  try {
    const session = await createSession(project.id);
    return {
      project: { ...project, active_session_count: 1 },
      href: `${root}/sessions/${encodeURIComponent(session.id)}`,
    };
  } catch (sessionError) {
    // The project is already committed. Reopen it to check for a lost response before a manual retry.
    return { ...fallback, sessionError };
  }
}
