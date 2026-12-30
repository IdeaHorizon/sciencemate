import assert from "node:assert/strict";
import test from "node:test";
import { budgetDraft, jobBudget } from "./job-budget.ts";

test("a blank job budget clears the project setting without implicit defaults", () => {
  assert.equal(jobBudget(budgetDraft(null)), null);
  assert.deepEqual(jobBudget({ jobs: "3", hours: "", disk: "1.25" }), {
    concurrent_jobs: 3, disk_bytes: 1342177280,
  });
});

test("project job budgets round trip without rounding hours or changing byte units", () => {
  const budget = { core_hours: 2.75, disk_bytes: 11324519099, concurrent_jobs: 2 };
  assert.deepEqual(jobBudget(budgetDraft(budget)), budget);
});
