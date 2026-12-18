export type Suggestion = {
  action: "evidence" | "test" | "patch" | "question";
  finding: string;
  boundary: string;
  check: string;
};
export type PendingReview = {
  id: string;
  approval_digest: string;
  suggestion: Suggestion;
  sources: Array<{ ref: string; version?: number }>;
};
export type ReviewPage = {
  can_review: boolean;
  workspace_id: string | null;
  pending: PendingReview[];
  recent: Array<{
    id: string;
    at: number;
    status: "accepted" | "rejected" | "unchanged" | "failed" | "blocked" | "archived";
    suggestion: Suggestion | null;
  }>;
};
export type ReviewAction = "accept" | "reject";

export function reviewUrl(project: string, session?: string, workspace?: string | null) {
  const params = new URLSearchParams({ project_id: project });
  if (session) params.set("session_id", session);
  if (workspace) params.set("workspace_id", workspace);
  return "/memory/reviews?" + params;
}

export function reviewDecision(page: ReviewPage, row: PendingReview, action: ReviewAction) {
  if (!page.can_review || !page.pending.some((item) =>
    item.id === row.id && item.approval_digest === row.approval_digest
  )) return null;
  return { id: row.id, approval_digest: row.approval_digest, action };
}
