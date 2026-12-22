import type { InfiniteData, QueryClient } from "@tanstack/react-query";
import type { FeedCard, FeedItem, FeedToday } from "../../../lib/api";
import { qk } from "../../../lib/query/keys.ts";

const pageSize = 21;
type Read = (filters: { limit: number; offset: number; ready_only: boolean; sources: string }, signal: AbortSignal) => Promise<FeedToday>;
type CachedPage = FeedToday & { dismissed?: { card: FeedCard; index: number }[] };
type Pages = InfiniteData<CachedPage, number>;
type Head = Pages & { boundary: string; language: string; rankingChanged?: boolean };

function tailKey(sources: string, language: string, boundary?: string) {
  return [...qk.feedToday(), sources, "more", language, boundary];
}

// Revalidate just the first page. An automatic ranking update must not
// replace the list underneath a reader who has scrolled into later pages.
export function feedHead(sources: string, language: string, read: Read) {
  const queryKey = [...qk.feedToday(), sources, "first"];
  return {
    queryKey,
    queryFn: async ({ signal, client }: { signal: AbortSignal; client: QueryClient }): Promise<Head> => {
      const first = await read({ limit: pageSize, offset: 0, ready_only: true, sources }, signal);
      const boundary = JSON.stringify(first.feed.map(card => card.item.id));
      const state = client.getQueryState<Head>(queryKey);
      const previous = state?.data;
      if (previous && previous.language === language && !state.isInvalidated && previous.boundary !== boundary
          && client.getQueryData<Pages>(tailKey(sources, language, previous.boundary))?.pages.length) {
        const page = previous.pages[0];
        return { ...previous, rankingChanged: true, pages: [{
          ...page, progress: first.progress, refreshing: first.refreshing,
        }] };
      }
      return { pages: [first], pageParams: [0], boundary, language };
    },
  };
}

export function feedTail(sources: string, language: string, head: Head | undefined, read: Read) {
  const offset = head?.pages[0].feed.length ?? 0;
  return {
    queryKey: tailKey(sources, language, head?.boundary),
    // Only fetchNextPage may extend the list. Invalidation must never replay
    // already loaded offsets through the infinite-query refetch loop.
    enabled: false,
    initialPageParam: offset,
    queryFn: ({ pageParam, signal }: { pageParam: number; signal: AbortSignal }) =>
      read({ limit: pageSize, offset: pageParam, ready_only: true, sources }, signal),
    getNextPageParam: (last: FeedToday, pages: FeedToday[]) => last.has_more
      ? offset + pages.reduce((sum, page) => sum + page.feed.length, 0)
      : undefined,
  };
}

export function editFeedCard(client: QueryClient, id: string, changes: Partial<FeedItem> | null) {
  const update = (cards: FeedCard[]) => changes
    ? cards.map(card => card.item.id === id ? { ...card, item: { ...card.item, ...changes } } : card)
    : cards.filter(card => card.item.id !== id);
  client.setQueriesData<Pages>({ queryKey: qk.feedToday() }, current => {
    if (!current?.pages.some(page => page.feed.some(card => card.item.id === id))) return undefined;
    return { ...current, pages: current.pages.map(page => {
      const index = page.feed.findIndex(card => card.item.id === id);
      if (index < 0) return page;
      const feed = update(page.feed);
      if (changes) return { ...page, feed };
      return { ...page, feed, dismissed: [...(page.dismissed ?? []), { card: page.feed[index], index }] };
    }) };
  });
  if (!changes) return;
  client.setQueriesData<InfiniteData<FeedCard[]>>({ queryKey: qk.feedSubscriptionItems() },
    current => current && ({ ...current, pages: current.pages.map(update) }));
  client.setQueriesData<FeedItem[]>({ queryKey: qk.feedItems() },
    items => items?.map(item => item.id === id ? { ...item, ...changes } : item));
}

export function restoreDismissed(client: QueryClient, id: string) {
  // The tail is intentionally not refetched. Keep the local undo record in
  // the page it belongs to so changing filters cannot restore it elsewhere.
  client.setQueriesData<Pages>({ queryKey: qk.feedToday() }, current => {
    if (!current?.pages.some(page => page.dismissed?.some(row => row.card.item.id === id))) return undefined;
    return { ...current, pages: current.pages.map(page => {
      const row = page.dismissed?.find(entry => entry.card.item.id === id);
      if (!row) return page;
      const feed = [...page.feed];
      if (!feed.some(card => card.item.id === id)) feed.splice(row.index, 0, row.card);
      return { ...page, feed, dismissed: page.dismissed?.filter(entry => entry !== row) };
    }) };
  });
}

export function updateSave(client: QueryClient, id: string, saved: boolean, folder: string | null) {
  editFeedCard(client, id, { saved, saved_folder_id: folder });
  return Promise.all([qk.feedItems(), qk.feedSavedIndex(), qk.feedFolders()].map(queryKey =>
    client.invalidateQueries({ queryKey })));
}
