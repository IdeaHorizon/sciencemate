import type { Method, MethodAction } from "../types.ts";

// This is a display filter only. Each action rechecks scope, revision and permissions.
export function methodActions(row: Method, canReview: boolean, canManage: boolean): MethodAction[] {
  if (row.status === "pending") {
    if (!canReview) return [];
    return row.truncated ? ["reject"] : ["accept", "reject"];
  }
  if (!canManage) return [];
  if (row.status === "verified" && row.can_rollback) return ["rollback"];
  if (row.status === "verified" && row.head === row.expected_head && !row.truncated) return ["activate"];
  if (row.status === "active" || row.status === "blocked" && row.head === row.revision) return ["withdraw"];
  return [];
}

export function needsReason(action: MethodAction) {
  return action === "accept" || action === "reject" || action === "withdraw";
}
