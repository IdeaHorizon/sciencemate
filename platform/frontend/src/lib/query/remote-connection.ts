import type { QueryClient } from "@tanstack/react-query";
import { api, type Project } from "../api.ts";
import { qk } from "./keys.ts";

/** Every successful connection change refreshes desktop and server views together. */
export async function refreshRemoteConnection(cache: QueryClient, id: string) {
  const projects = cache.getQueryData<Project[]>(qk.projects()) ?? [];
  api.invalidateRemoteAvailability(id);
  await cache.cancelQueries({ queryKey: qk.remoteAvailability(id) });
  await Promise.all([
    cache.invalidateQueries({ queryKey: qk.remoteServers(), exact: true }),
    cache.invalidateQueries({ queryKey: qk.remoteVersion(id) }),
    cache.invalidateQueries({ queryKey: qk.remoteAvailability(id) }),
    cache.invalidateQueries({ queryKey: qk.runtimeModels(id) }),
    cache.invalidateQueries({ queryKey: qk.runtimeModelRoles(id) }),
    cache.invalidateQueries({ queryKey: qk.projectFoldersPrefix(id) }),
    cache.invalidateQueries({ queryKey: qk.projects(), exact: true }),
    ...projects.filter(project => project.home?.kind === "remote" && project.home.connection_id === id)
      .flatMap(project => [
        cache.invalidateQueries({ queryKey: qk.project(project.id) }),
        cache.invalidateQueries({ queryKey: qk.sessionsPrefix(project.id) }),
      ]),
  ]);
}
