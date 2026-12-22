import type { QueryClient } from "@tanstack/react-query";
import type { ResearchSession } from "../../sessions/types";
import { qk } from "../../../lib/query/keys.ts";

type Snapshot<T> = { activity: string; value: T };

/** A sibling session can publish into this workspace while the drawer is closed.
 * Compare session activity, not the time the sidebar last polled an unchanged list.
 * Keep the selected session ID in the query key, including for archived branches. */
export function projectRead<T>(client: QueryClient, projectId: string, read: (signal: AbortSignal) => Promise<T>) {
  const activity = () => JSON.stringify(client.getQueryData<ResearchSession[]>(qk.sessions(projectId))
    ?.map(({ id, updatedAt }) => [id, updatedAt]) ?? []);
  return {
    queryFn: async ({ signal }: { signal: AbortSignal }): Promise<Snapshot<T>> =>
      ({ activity: activity(), value: await read(signal) }),
    select: (snapshot: Snapshot<T>) => snapshot.value,
    staleTime: ({ state }: { state: { data?: Snapshot<T> } }) =>
      state.data?.activity === activity() ? 30_000 : 0,
    refetchOnWindowFocus: "always" as const,
  };
}
