import type { Phrase } from "../../../shared/i18n/language";
import type { ResearchSession } from "../types";

export const SCIENCE_LABEL: Phrase = { zh: "科学增强", en: "Science boost" };

// Chat owns execution state. The menu only needs the session preference and its revision.
export interface ScienceGoal {
  enabled: boolean;
  revision: number;
}

export type ScienceGoalPatch = { action: "enable" | "disable"; expectedRevision: number };

export function canManageScienceGoal(session: Pick<ResearchSession, "capabilities" | "lifecycleStatus" | "source">) {
  return session.source === "canonical" && session.lifecycleStatus === "active" && session.capabilities.includes("drive");
}

export function toggleScienceGoal(goal: ScienceGoal, enable: boolean): ScienceGoalPatch | null {
  if (goal.enabled === enable) return null;
  return { action: enable ? "enable" : "disable", expectedRevision: goal.revision };
}

// A drag sets the destination explicitly. A short tap falls through to the button's native click.
export function dragDestination(deltaX: number) {
  return Math.abs(deltaX) >= 5 ? deltaX > 0 : null;
}
