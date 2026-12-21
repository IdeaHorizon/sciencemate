import type { ResearchSession } from "../types";

// Read the previous wire format only for resumable, saved mandates.
export interface ScienceGoal {
  enabled: boolean;
  revision: number;
  goal: string;
  status: "off" | "ready" | "running" | "paused" | "ended" | "completed" | "blocked";
}

export function hasSavedMandate(goal?: ScienceGoal | null): goal is ScienceGoal {
  return !!goal?.goal?.trim() && ["ready", "running", "paused", "blocked"].includes(goal.status);
}

export type ScienceGoalPatch = { action: "enable" | "disable"; expectedRevision: number };

export function canManageScienceGoal(session: Pick<ResearchSession, "capabilities" | "lifecycleStatus" | "source">) {
  return session.source === "canonical" && session.lifecycleStatus === "active" && session.capabilities.includes("drive");
}

export function toggleScienceGoal(goal: ScienceGoal): ScienceGoalPatch {
  return { action: goal.enabled ? "disable" : "enable", expectedRevision: goal.revision };
}
