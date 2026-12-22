import assert from "node:assert/strict";
import test from "node:test";
import { InfiniteQueryObserver, QueryClient, QueryObserver } from "@tanstack/react-query";
import type { FeedToday } from "../../../lib/api";
import { qk } from "../../../lib/query/keys.ts";
import { editFeedCard, feedHead, feedTail, restoreDismissed, updateSave } from "./feed-pages.ts";

function page(offset: number): FeedToday {
  return {
    feed: Array.from({ length: 21 }, (_, i) => ({ item: { id: String(offset + i) } })),
    has_more: true,
  } as FeedToday;
}

test("eight loaded pages survive one head poll and card interactions never replay old pages", async () => {
  const client = new QueryClient();
  const requests: number[] = [];
  const read = async ({ offset }: { offset: number }) => {
    requests.push(offset);
    return page(offset);
  };
  const options = feedHead("journal", "zh", read);
  const first = new QueryObserver(client, options);
  const stop = first.subscribe(() => {});
  const result = await first.refetch();
  const moreOptions = feedTail("journal", "zh", result.data, read);
  const more = new InfiniteQueryObserver(client, moreOptions);
  const stopMore = more.subscribe(() => {});
  for (let i = 1; i < 8; i++) await more.fetchNextPage();
  assert.deepEqual(requests, [0, 21, 42, 63, 84, 105, 126, 147]);
  requests.length = 0;
  await client.invalidateQueries({ queryKey: qk.feedToday() });
  assert.deepEqual(requests, [0]);
  requests.length = 0;
  editFeedCard(client, "22", { viewed: true });
  await updateSave(client, "22", true, "folder");
  const item = more.getCurrentResult().data!.pages[0].feed[1].item;
  assert.equal(item.saved_folder_id, "folder");
  assert.equal(item.viewed, true);
  editFeedCard(client, "22", null);
  assert.equal(more.getCurrentResult().data!.pages.length, 7);
  assert.deepEqual(requests, []);
  restoreDismissed(client, "22");
  assert.equal(more.getCurrentResult().data!.pages[0].feed[1].item.id, "22");
  assert.deepEqual(requests, []);
  editFeedCard(client, "22", null);
  await more.fetchNextPage();
  assert.deepEqual(requests, [167]);
  assert.notDeepEqual(moreOptions.queryKey, feedTail("journal", "en", result.data, read).queryKey);
  assert.notDeepEqual(moreOptions.queryKey, feedTail("domain", "zh", result.data, read).queryKey);
  const nextRanking = { ...result.data!, boundary: "changed" };
  assert.notDeepEqual(moreOptions.queryKey, feedTail("journal", "zh", nextRanking, read).queryKey);
  stopMore();
  stop();
  client.clear();
});

test("leaving a recommendation page aborts its read", async () => {
  const client = new QueryClient();
  const signals: AbortSignal[] = [];
  const read = (_: unknown, signal: AbortSignal) => {
    signals.push(signal);
    return new Promise<FeedToday>((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
  };
  const first = new QueryObserver(client, feedHead("domain", "en", read));
  const stop = first.subscribe(() => {});
  stop();
  const more = new InfiniteQueryObserver(client, feedTail("domain", "en", undefined, read));
  const stopMore = more.subscribe(() => {});
  const inflight = more.fetchNextPage();
  stopMore();
  await inflight;
  assert.deepEqual(signals.map(signal => signal.aborted), [true, true]);
  client.clear();
});

test("polling a changed ranking preserves eight pages until the reader refreshes", async () => {
  const client = new QueryClient();
  let changed = false;
  const read = async ({ offset }: { offset: number }) => page(changed ? offset + 300 : offset);
  const first = new QueryObserver(client, feedHead("domain", "zh", read));
  const stop = first.subscribe(() => {});
  const result = await first.refetch();
  const tail = new InfiniteQueryObserver(client, feedTail("domain", "zh", result.data, read));
  const stopTail = tail.subscribe(() => {});
  for (let i = 1; i < 8; i++) await tail.fetchNextPage();
  changed = true;
  const poll = await first.refetch();
  assert.equal(poll.data?.rankingChanged, true);
  assert.equal(poll.data?.pages[0].feed[0].item.id, "0");
  const retained = new InfiniteQueryObserver(client, feedTail("domain", "zh", poll.data, read));
  assert.equal(retained.getCurrentResult().data?.pages.length, 7);
  // An explicit refresh clears the previous cursor and accepts the new order.
  await client.resetQueries({ queryKey: qk.feedToday() });
  assert.equal(first.getCurrentResult().data?.pages[0].feed[0].item.id, "300");
  assert.equal(first.getCurrentResult().data?.rankingChanged, undefined);
  assert.equal(tail.getCurrentResult().data, undefined);
  stopTail();
  stop();
  client.clear();
});
