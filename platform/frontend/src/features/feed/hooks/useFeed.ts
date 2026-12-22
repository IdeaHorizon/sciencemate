"use client";

import { useMemo } from "react";
import { keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type FeedEngagementAction, type FeedSubscriptions } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { editFeedCard, feedHead, feedTail, restoreDismissed, updateSave } from "../lib/feed-pages";
import { useLanguage, useT } from "@/shared/i18n";
import { pushError, pushSuccess } from "@/stores/notification";

export function useFeedToday(enabled = true, sources = "domain,journal,scholar,project", progressEnabled = true) {
  const language = useLanguage();
  const read = api.getFeedToday.bind(api);
  const progress = useQuery({
    queryKey: ["feed", "progress"], enabled: enabled && progressEnabled,
    subscribed: enabled && progressEnabled,
    queryFn: ({ signal }) => api.getFeedProgress(signal),
    refetchInterval: (query) => query.state.data?.pending || query.state.data?.translation_pending
      || query.state.data?.source_progress?.some((row) => ["searching", "preparing", "translating", "waiting"].includes(row.phase))
      || query.state.data?.phase === "searching"
      || query.state.data?.domain_progress?.some((row) => ["searching", "preparing", "translating", "not_started"].includes(row.phase)) ? 5000 : 60000,
  });
  const first = useQuery({
    ...feedHead(sources, language, read),
    enabled,
    subscribed: enabled,
    placeholderData: keepPreviousData,
    refetchInterval: (query) => {
      if (!enabled) return false;
      const page = query.state.data?.pages[0];
      return page?.refreshing || page?.progress?.pending || page?.progress?.translation_pending
        || page?.progress?.project_error ? 15000 : 60000;
    },
  });
  const more = useInfiniteQuery({
    ...feedTail(sources, language, first.data, read),
    subscribed: enabled && !!first.data?.pages[0].has_more,
  });
  const page = first.data?.pages[0];
  const tail = page?.has_more && !first.isPlaceholderData ? more.data : undefined;
  const data = useMemo(() => {
    if (!page) return undefined;
    const head = progressEnabled && progress.data ? { ...page, progress: progress.data } : page;
    return { pages: [head, ...(tail?.pages ?? [])], pageParams: [0, ...(tail?.pageParams ?? [])] };
  }, [page, progressEnabled, progress.data, tail]);
  return {
    ...first,
    data,
    rankingChanged: first.data?.rankingChanged,
    hasNextPage: !!page?.has_more && (!tail || more.hasNextPage),
    isFetchingNextPage: more.isFetching,
    isFetchNextPageError: more.isError,
    fetchNextPage: more.fetchNextPage,
  };
}

export function useRefreshFeedToday() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: async () => {
      const queryKey = qk.feedToday();
      await api.refreshFeedRecommendations();
      await qc.invalidateQueries({ queryKey: ["feed", "progress"] });
      await qc.cancelQueries({ queryKey });
      // Reset clears all loaded pages; the next request starts at offset 0.
      await qc.resetQueries({ queryKey }, { throwOnError: true });
    },
    onSuccess: () => pushSuccess(t({ zh: "推荐已刷新", en: "Recommendations refreshed" })),
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "刷新失败，请重试", en: "Refresh failed. Please try again." })),
  });
}

export function useFeedItems(filters: {
  domain?: string;
  kind?: string;
  saved?: boolean;
  folder_id?: string;
  limit?: number;
}, enabled = true) {
  return useQuery({
    enabled,
    subscribed: enabled,
    queryKey: qk.feedItems(filters),
    queryFn: ({ signal }) => api.listFeedItems(filters, signal),
  });
}

export function useFeedSubscriptions() {
  return useQuery({
    queryKey: qk.feedSubscriptions(),
    queryFn: () => api.getFeedSubscriptions(),
    refetchInterval: (query) => query.state.data?.scholars.some((entry) => entry.identity_status === "unresolved") ? 5000 : query.state.data?.scholars.some((entry) => entry.identity_status === "unavailable") ? 300000 : false,
  });
}

export function useFeedFolders(enabled = true) {
  return useQuery({
    queryKey: qk.feedFolders(),
    queryFn: () => api.getFeedFolders(),
    enabled,
    retry: false,
    staleTime: 60_000,
  });
}

export function useCreateFeedFolder() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: (name: string) => api.createFeedFolder(name.trim()),
    onSuccess: () => { void qc.invalidateQueries({ queryKey: qk.feedFolders() }); },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "新建收藏夹失败，请重试", en: "Could not create the folder. Please try again." })),
  });
}

export function useDeleteFeedFolder() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: (folderId: string) => api.deleteFeedFolder(folderId),
    onSuccess: () => { void qc.invalidateQueries({ queryKey: ["feed"] }); },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "删除收藏夹失败，请重试", en: "Could not delete the folder. Please try again." })),
  });
}

export function useSaveFeedItem() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: async ({ itemId, saved, folderId }: { itemId: string; saved: boolean; folderId: string | null }) => {
      if (saved) await api.moveSavedFeedItem(itemId, folderId);
      else await api.saveFeedItemToFolder(itemId, folderId);
      // These endpoints acknowledge the exact location through their successful
      // update. Academic search instead uses its returned FeedItem projection.
      return { saved: true, saved_folder_id: folderId };
    },
    onSuccess: (_, { itemId, folderId }) => updateSave(qc, itemId, true, folderId),
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "保存失败，请重试", en: "Could not save the article. Please try again." })),
  });
}

export function useFeedSubscriptionSearch(kind: "journal" | "scholar", query: string) {
  return useQuery({
    queryKey: qk.feedSubscriptionSearch(kind, query),
    queryFn: ({ signal }) => api.searchFeedSubscriptions(kind, query, signal),
    enabled: query.trim().length > 0,
  });
}

export function useFeedSubscriptionItems(kind: "domain" | "journal" | "scholar" | "all" = "all") {
  return useInfiniteQuery({
    queryKey: [...qk.feedSubscriptionItems(), kind],
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => api.getFeedSubscriptionItems(pageParam, 100, kind, signal),
    getNextPageParam: (lastPage, _pages, lastPageParam) =>
      lastPage.length === 100 ? lastPageParam + 100 : undefined,
  });
}

export function useSaveFeedSubscriptions() {
  const t = useT();
  const qc = useQueryClient();
  const mutationKey = ["feed", "save-subscriptions"];
  return useMutation({
    mutationKey,
    scope: { id: "feed-subscriptions" },
    mutationFn: api.saveFeedSubscriptions.bind(api),
    onMutate: (next: FeedSubscriptions) => {
      // Publish synchronously so rapid clicks build on the preceding choice.
      void qc.cancelQueries({ queryKey: qk.feedSubscriptions(), exact: true });
      const previous = qc.getQueryData<FeedSubscriptions>(qk.feedSubscriptions());
      qc.setQueryData(qk.feedSubscriptions(), next);
      return { previous };
    },
    onError: (_error, next, context) => {
      if (context?.previous !== undefined && qc.getQueryData(qk.feedSubscriptions()) === next) {
        qc.setQueryData(qk.feedSubscriptions(), context.previous);
      }
      pushError(t({ zh: "保存订阅失败，请重试", en: "Could not save subscriptions. Please try again." }));
    },
    onSuccess: (saved) => {
      if (qc.isMutating({ mutationKey }) === 1) {
        qc.setQueryData(qk.feedSubscriptions(), saved);
      }
    },
    onSettled: () => {
      if (qc.isMutating({ mutationKey }) !== 1) return;
      // Keep the page mounted and the search results stable. Recommendations
      // refresh on return to their tab, rather than interrupting subscriptions.
      void qc.invalidateQueries({ queryKey: qk.feedToday(), refetchType: "none" });
      void qc.invalidateQueries({ queryKey: qk.feedSubscriptions(), exact: true });
      void qc.invalidateQueries({ queryKey: qk.feedSubscriptionItems() });
    },
  });
}

export function useFeedInterests() {
  return useQuery({
    queryKey: qk.feedInterests(),
    queryFn: () => api.getFeedInterests(),
  });
}

export function useFeedDomains(enabled: boolean) {
  return useQuery({
    queryKey: qk.feedDomains(),
    queryFn: () => api.getFeedDomainCatalog(),
    enabled,
    // 词表是 arXiv 分类骨架 —— 它不会在一次会话里变。
    staleTime: 60 * 60 * 1000,
  });
}

export function useFeedStatus() {
  return useQuery({
    queryKey: qk.feedStatus(),
    queryFn: () => api.getFeedStatus(),
  });
}

/** 曝光只上报，不影响已加载的列表。 */
export function useFeedImpression() {
  return useMutation({
    mutationFn: (itemId: string) => api.recordFeedEngagement(itemId, "impression"),
  });
}

/** 互动成功后只改对应卡片。撤销“不感兴趣”时按原页和原位置放回。 */
export function useFeedEngagement() {
  const t = useT();
  const qc = useQueryClient();
  const record = useMutation({
    mutationFn: (vars: { itemId: string; action: FeedEngagementAction }) =>
      api.recordFeedEngagement(vars.itemId, vars.action),
    onSuccess: (_, { itemId, action }) => {
      if (action === "open") editFeedCard(qc, itemId, { viewed: true });
      if (action === "dismiss") editFeedCard(qc, itemId, null);
      if (action === "save") return updateSave(qc, itemId, true, null);
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "操作失败，请重试", en: "Action failed. Please try again." })),
  });
  const undo = useMutation({
    mutationFn: (vars: { itemId: string; action: FeedEngagementAction }) =>
      api.undoFeedEngagement(vars.itemId, vars.action),
    onSuccess: (_, { itemId, action }) => {
      if (action === "save") return updateSave(qc, itemId, false, null);
      if (action === "dismiss") return restoreDismissed(qc, itemId);
      if (action === "open") editFeedCard(qc, itemId, { viewed: false });
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "取消操作失败，请重试", en: "Could not undo the action. Please try again." })),
  });
  return { record, undo };
}

export function useSaveInterests() {
  const t = useT();
  const qc = useQueryClient();
  return useMutation({
    mutationKey: ["feed", "save-interests"],
    mutationFn: (domains: string[]) => api.saveFeedInterests(domains),
    // 失败只在这里说一次，InterestPicker 不再另弹。
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "保存学科失败", en: "Could not save your fields" })),
    onSuccess: () => {
      // 兴趣变了，今天的选摘在后端已经被作废重算，前端也得跟着重取 ——
      // 不然用户刚选完方向，日报还是老三条，看起来像设置没生效。
      void qc.invalidateQueries({ queryKey: ["feed"] });
    },
  });
}

export function useShareLink() {
  const t = useT();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: { url: string; comment?: string; visibility?: "platform" | "organization" }) =>
      api.shareFeedLink(data),
    // 分享失败最不能静默：用户会以为已经分享出去了。后端的拒收原因是说人话写的（内网地址、
    // 打不开、没标题），原样给用户 —— 他要能分辨是链接的问题还是平台的问题。只在这里说一次，
    // ShareLinkForm 不再另弹。
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "分享失败", en: "This link could not be shared" })),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["feed"] });
    },
  });
}
