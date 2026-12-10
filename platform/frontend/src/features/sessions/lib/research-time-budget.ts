import type { ChatRequest } from "@/lib/generated/chat-request";

export type ResearchTimeBudget = NonNullable<ChatRequest["time_budget"]>;
export type BudgetMode = "duration" | "deadline";

export function parseTimeBudget(mode: BudgetMode, input: string, now: number): ResearchTimeBudget | null {
  if (mode === "duration") {
    const minutes = Number(input);
    if (!Number.isSafeInteger(minutes) || minutes <= 0 || !Number.isFinite(new Date(now + minutes * 60_000).getTime())) {
      return null;
    }
    return { duration_minutes: minutes };
  }
  const local = new Date(input);
  if (!Number.isFinite(local.getTime()) || local.getTime() <= now) return null;
  return { deadline_at: local.toISOString() };
}

export function budgetEndTime(budget: ResearchTimeBudget, now: number): number {
  if ("duration_minutes" in budget) {
    return now + budget.duration_minutes * 60_000;
  }
  return Date.parse(budget.deadline_at);
}

export function confirmedDeadline(observation: unknown): string | null {
  if (!observation || typeof observation !== "object" || !("deadline_at" in observation)) return null;
  const value = observation.deadline_at;
  return typeof value === "string" && Number.isFinite(Date.parse(value)) ? value : null;
}

export function formatBudgetTime(value: string | number, language: string): string {
  return new Intl.DateTimeFormat(language, {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "short",
  }).format(new Date(value));
}
