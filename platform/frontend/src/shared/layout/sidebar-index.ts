import type { SessionNavigationItem } from "../../features/sessions/types.ts";
import { pendingReview, reviewPresentation } from "../../features/sessions/lib/pending-review.ts";
import type { Project } from "../../lib/api.ts";

export type SidebarProject = Pick<Project, "id" | "home">;
export type Title = { projectId: string; title: string };

// Each backend authorizes its own projects. Never forward the local title index
// or another server's project ids to the currently selected remote project.
export function sidebarGroups(projects: SidebarProject[]) {
  const homes = new Map<string, string[]>();
  for (const { id, home } of projects) {
    const key = !home || home.kind === "local" ? "local" : home.kind + "/" + home.connection_id;
    const ids = homes.get(key) ?? [];
    ids.push(id);
    homes.set(key, ids);
  }
  const groups: string[][] = [];
  for (const [, ids] of [...homes].sort(([a], [b]) => a.localeCompare(b))) {
    ids.sort();
    for (let i = 0; i < ids.length; i += 500) groups.push(ids.slice(i, i + 500));
  }
  return groups;
}

export function matchingProjects(titles: Title[], query: string, untitled: string) {
  const needle = query.trim().toLocaleLowerCase();
  return new Set(titles.filter(row =>
    (row.title || untitled).toLocaleLowerCase().includes(needle),
  ).map(row => row.projectId));
}

export async function readLimited<T, R>(
  items: T[], signal: AbortSignal, read: (item: T) => Promise<R>,
) {
  const output: R[] = [];
  const failed: T[] = [];
  let next = 0;
  async function worker() {
    while (next < items.length) {
      signal.throwIfAborted();
      const i = next++;
      try {
        output[i] = await read(items[i]);
      } catch {
        signal.throwIfAborted();
        // One unreachable project should not discard the rest of a legacy
        // home or start another batch while this batch is still running.
        failed.push(items[i]);
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(items.length, 3) }, worker));
  return { output, failed };
}

// A newer aggregate can arrive while a collapsed project's full list is still
// fresh in the cache. Only invalidate that list when its actual offers differ.
export function reviewsChanged(cached: SessionNavigationItem[], reviews: SessionNavigationItem[]) {
  const offers = new Map<string, string>();
  for (const row of cached) {
    const pause = pendingReview(row);
    if (pause) offers.set(row.id, reviewPresentation(pause));
  }
  return offers.size !== reviews.length || reviews.some(row => {
    const pause = pendingReview(row);
    return !pause || offers.get(row.id) !== reviewPresentation(pause);
  });
}
