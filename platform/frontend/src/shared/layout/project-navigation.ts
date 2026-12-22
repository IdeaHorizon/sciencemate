import type { SessionNavigationItem } from "../../features/sessions/types.ts";
import { pendingReview } from "../../features/sessions/lib/pending-review.ts";

/** Keep the selected session and outstanding decisions visible beyond the first page. */
export function visibleSessions(sessions: SessionNavigationItem[], selectedId: string, limit: number, query = "") {
  const needle = query.trim().toLocaleLowerCase();
  const matched = sessions.filter((session) => !needle || session.title.toLocaleLowerCase().includes(needle));
  if (needle) return matched;
  const first = matched.slice(0, limit);
  const firstIds = new Set(first.map((session) => session.id));
  return [...first, ...matched.filter((session) =>
    !firstIds.has(session.id) && (session.id === selectedId || pendingReview(session)),
  )];
}
