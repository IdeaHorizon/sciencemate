import assert from "node:assert/strict";
import test from "node:test";

import { reviewDecision, reviewUrl, type ReviewPage } from "./reviews.ts";

test("review decisions stay bound to the selected project, session and returned workspace", () => {
  assert.equal(reviewUrl("a", "s & b", "other"), "/memory/reviews?project_id=a&session_id=s+%26+b&workspace_id=other");
  assert.equal(reviewUrl("b"), "/memory/reviews?project_id=b");
});

test("read-only, changed or settled suggestions cannot be submitted", () => {
  const page: ReviewPage = {
    can_review: true, workspace_id: "a", recent: [],
    pending: [{
      id: "item", approval_digest: "snapshot", sources: [],
      suggestion: { action: "test", finding: "private", boundary: "monthly", check: "repeat" },
    }],
  };
  const row = page.pending[0];
  assert.equal(reviewDecision({ ...page, can_review: false }, row, "reject"), null);
  assert.equal(reviewDecision({ ...page, pending: [] }, row, "accept"), null);
  assert.equal(reviewDecision(page, { ...row, approval_digest: "old" }, "accept"), null);
  assert.deepEqual(reviewDecision(page, row, "accept"), {
    action: "accept", id: "item", approval_digest: "snapshot",
  });
});
