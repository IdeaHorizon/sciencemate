import type { SessionNavigationItem, SessionPendingApproval } from "../types.ts";

export function pendingReview(session: SessionNavigationItem): SessionPendingApproval | undefined {
  const answer = session.execution.answer;
  return session.lifecycleStatus === "archived" || answer.via !== "pause" ? undefined : answer.pause;
}

export function reviewPresentation(pause: SessionPendingApproval): string {
  const offerId = pause.offer?.offer_id;
  return typeof offerId === "string" && offerId ? offerId : `${pause.runId}:${pause.askedAt ?? ""}`;
}

export function reviewSessionHref(session: SessionNavigationItem, pause: SessionPendingApproval): string {
  const query = new URLSearchParams({ review: reviewPresentation(pause) });
  return `/projects/${encodeURIComponent(session.projectId)}/sessions/${encodeURIComponent(session.id)}?${query}`;
}
