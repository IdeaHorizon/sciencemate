import type { ApiClient, Project, RunListResponse } from "../../lib/api.ts";
import type { Language } from "../../shared/i18n/language.ts";
import { readLimited } from "../../shared/layout/sidebar-index.ts";
import { adaptSessionNavigation, type NavigationPayload } from "../sessions/lib/session-adapter.ts";
import { projectSessionsCollectionPath } from "../sessions/lib/session-paths.ts";

/** Old personal runtimes report only an idle bit. Use their live session views,
 * scoped to this server even if another project is open on the desktop. */
export async function readRuntimeActivity(
  client: ApiClient, id: string, lang: Language, signal: AbortSignal,
) {
  const read = <T>(path: string) => client.remoteRequest<T>(id, path, { signal, cache: "no-store" });
  const [projects, lost] = await Promise.all([
    read<Project[]>("/projects/"),
    read<RunListResponse>("/runs?status=stale_unknown&limit=1").catch(() => null),
  ]);
  const { output, failed } = await readLimited(projects, signal, async project => {
    const path = projectSessionsCollectionPath(project.id, { includeArchived: true, navigation: true });
    const result = await read<NavigationPayload[] | { items: NavigationPayload[] }>(path);
    const sessions = (Array.isArray(result) ? result : result.items)
      .filter(item => item.projectId === project.id)
      .map(item => adaptSessionNavigation(item, lang));
    return sessions.map(session => ({ project: project.name, session }));
  });
  signal.throwIfAborted();
  const sessions = output.flat();
  return {
    active: sessions.filter(({ session }) => session.execution.phase === "alive" && session.execution.runId),
    hasLostTurn: !!lost?.items?.length || sessions.some(({ session }) => session.execution.phase === "interrupted"),
    partial: failed.length > 0,
  };
}
