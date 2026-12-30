import type { ProjectJobBudget } from "@/lib/api";

const GiB = 1024 ** 3;
export type BudgetDraft = Record<"jobs" | "hours" | "disk", string>;

export function budgetDraft(value: unknown): BudgetDraft {
  const current = value as ProjectJobBudget | null;
  return {
    jobs: String(current?.concurrent_jobs ?? ""),
    hours: String(current?.core_hours ?? ""),
    disk: current?.disk_bytes ? String(current.disk_bytes / GiB) : "",
  };
}

export function jobBudget(draft: BudgetDraft): ProjectJobBudget | null {
  const budget: ProjectJobBudget = {};
  if (draft.jobs) budget.concurrent_jobs = Number(draft.jobs);
  if (draft.hours) budget.core_hours = Number(draft.hours);
  if (draft.disk) budget.disk_bytes = Math.round(Number(draft.disk) * GiB);
  return Object.keys(budget).length ? budget : null;
}
