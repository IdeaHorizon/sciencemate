"use client";

import { useEffect, useState } from "react";
import { useQueries } from "@tanstack/react-query";
import { api, API_BASE_URL, ApiError } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { useAuth } from "@/features/auth";
import { listProjectSessions } from "@/features/sessions/api/session-repository";
import { adaptSessionNavigation, type NavigationPayload } from "@/features/sessions/lib/session-adapter";
import { pendingReview } from "@/features/sessions/lib/pending-review";
import type { SessionNavigationItem } from "@/features/sessions/types";
import { useLanguage, useT, type Language } from "@/shared/i18n";
import { matchingProjects, readLimited, sidebarGroups, type SidebarProject, type Title } from "./sidebar-index";

async function readGroup(
  view: "titles" | "pending", ids: string[], lang: Language, signal: AbortSignal,
) {
  const response = await api.fetchWithAuth(`${API_BASE_URL}/sidebar/${view}`, {
    method: "POST", body: JSON.stringify({ projectIds: ids }),
    headers: { "Content-Type": "application/json" }, signal,
  }, { "X-Project": ids[0] });
  const titles: Title[] = [];
  const pending: SessionNavigationItem[] = [];
  const legacy = response.status === 404 || response.status === 405;
  const failed: string[] = [];
  if (legacy) {
    // Stagger reads on older servers. Clearing search cancels both work in
    // flight and work that has not yet started.
    const lists = await readLimited(ids, signal, id => listProjectSessions(id, lang, null, "api", signal));
    failed.push(...lists.failed);
    for (const row of lists.output.flat()) {
      if (view === "titles") titles.push({ projectId: row.projectId, title: row.title });
      else if (pendingReview(row)) pending.push(row);
    }
  } else {
    if (!response.ok) throw ApiError.fromBody(await response.json().catch(() => ({})), response.status);
    if (view === "titles") return { titles: await response.json() as Title[], pending, legacy, failed };
    else {
      const payload: { items: NavigationPayload[] } = await response.json();
      for (const item of payload.items) pending.push(adaptSessionNavigation(item, lang));
    }
  }
  return { titles, pending, legacy, failed };
}

export function useSidebarIndex(
  projects: SidebarProject[], collapsed: Set<string>, query: string, alertsEnabled: boolean,
) {
  const { user } = useAuth();
  const lang = useLanguage();
  const t = useT();
  const enabled = process.env.NEXT_PUBLIC_SESSION_MODE !== "demo";
  const searching = enabled && !!query.trim();
  const [ready, setReady] = useState(false);
  useEffect(() => {
    if (!searching) { setReady(false); return; }
    const timer = setTimeout(() => setReady(true), 180);
    return () => clearTimeout(timer);
  }, [searching]);
  // Switching projects in quick succession should not start a new aggregate
  // for every intermediate set. Keep the last set alive until navigation settles.
  const [subscribed, setSubscribed] = useState(collapsed);
  useEffect(() => {
    const timer = setTimeout(() => setSubscribed(collapsed), 300);
    return () => clearTimeout(timer);
  }, [collapsed]);

  const all = sidebarGroups(searching ? projects : []);
  const watched = sidebarGroups(projects.filter(project => subscribed.has(project.id)));
  // Separate observers let a slow or unreachable remote fail independently.
  const titles = useQueries({ queries: all.map(ids => ({
    queryKey: qk.sidebar("titles", user?.id, ids),
    enabled: ready,
    queryFn: ({ signal }: { signal: AbortSignal }) => readGroup("titles", ids, lang, signal),
    staleTime: 15_000,
    // Keep a live search current across clients without ever scheduling
    // a full fan-out on servers that predate the sidebar endpoint.
    refetchInterval: (q: { state: { data?: { legacy: boolean } } }) => q.state.data?.legacy ? false as const : 15_000,
    refetchOnWindowFocus: true,
  })) });
  const reviews = useQueries({ queries: watched.map(ids => ({
    queryKey: qk.sidebar("pending", user?.id, ids),
    enabled,
    queryFn: ({ signal }: { signal: AbortSignal }) => readGroup("pending", ids, lang, signal),
    refetchInterval: 15_000,
    refetchIntervalInBackground: alertsEnabled,
    refetchOnWindowFocus: "always" as const,
    staleTime: 0,
    gcTime: 0,
  })) });
  const pending = new Map<string, SessionNavigationItem[]>();
  reviews.forEach(({ data }, i) => {
    if (!data) return;
    for (const id of watched[i]) if (!data.failed.includes(id)) pending.set(id, []);
    for (const item of data.pending) pending.get(item.projectId)?.push(item);
  });
  const matches = new Map<string, number>();
  for (const result of titles) {
    const ids = matchingProjects(result.data?.titles ?? [], query, t({ zh: "未命名的研究", en: "Untitled research" }));
    for (const id of ids) matches.set(id, result.dataUpdatedAt);
  }
  const failures = titles.filter(result => result.isError || result.data?.failed.length);
  return {
    matches,
    pending,
    loading: titles.some(result => result.isPending),
    failed: failures.length > 0,
    retry: () => { for (const result of failures) void result.refetch(); },
  };
}
