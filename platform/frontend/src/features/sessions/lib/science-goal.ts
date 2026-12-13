import type { Phrase } from "../../../shared/i18n/language";
import type { ResearchSession } from "../types";

export const SCIENCE_LABEL: Phrase = { zh: "科学增强", en: "Science boost" };
export const SCIENCE_STATUS = {
  off: { zh: "已关闭", en: "Off" },
  ready: { zh: "发送研究目标后开始", en: "Send a research goal to start" },
  running: { zh: "进行中", en: "In progress" },
  paused: { zh: "已暂停", en: "Paused" },
  blocked: { zh: "受阻", en: "Blocked" },
  completed: { zh: "已完成", en: "Completed" },
  ended: { zh: "已结束", en: "Ended" },
} satisfies Record<string, Phrase>;

export const SCIENCE_DECISIONS: Record<string, Phrase> = {
  initial: { zh: "建立研究目标", en: "Initial goal" },
  pause: { zh: "暂停研究", en: "Pause research" },
  revise_proposal: { zh: "修订方案", en: "Revise proposal" },
  revise_plan: { zh: "修订计划", en: "Revise plan" },
  execute: { zh: "继续验证", en: "Continue testing" },
  revise_manuscript: { zh: "修订稿件", en: "Revise manuscript" },
  ready: { zh: "达到投稿准备标准", en: "Ready for submission" },
  blocked: { zh: "受阻", en: "Blocked" },
};

interface ScienceAssessment {
  manuscriptId: string;
  revision: number;
  gaps: string[];
  round: number;
  proposalVersion: number;
  planVersion: number;
  proposal: string;
  plan: string;
  reason: string;
  nextStep: string;
}

export interface ScienceGoal extends ScienceAssessment {
  goalId: string | null;
  enabled: boolean;
  status: keyof typeof SCIENCE_STATUS;
  goal: string;
  amendments: { text: string; at: string }[];
  history: (ScienceAssessment & { at: string; evidence: string; decision: string; reviewId: string })[];
  resourceUsage: {
    limits: Record<string, number | null>;
    activeJobs: number;
    activeJobKeys: string[];
    usedCoreHours: number;
    usedDiskBytes: number;
    completedJobs: number;
  } | null;
  updatedAt: string | null;
  remainingSeconds: number | null;
}

export type ScienceGoalPatch = { expectedRevision: number } & (
  | { action: "enable" | "pause" | "end" }
  | { action: "revise"; goal: string }
);

export function canManageScienceGoal(session: Pick<ResearchSession, "capabilities" | "lifecycleStatus" | "source">) {
  return session.source === "canonical" && session.lifecycleStatus === "active" && session.capabilities.includes("drive");
}

export function hasOpenGoal(goal: ScienceGoal) {
  return Boolean(goal.goal) && (goal.status === "running" || goal.status === "paused" || goal.status === "blocked");
}

export function toggleScienceGoal(goal: ScienceGoal, enable: boolean): ScienceGoalPatch | null {
  if (goal.enabled === enable) return null;
  return { action: enable ? "enable" : "pause", expectedRevision: goal.revision };
}

// A drag sets the destination explicitly. A short tap falls through to the button's native click.
export function dragDestination(deltaX: number) {
  return Math.abs(deltaX) >= 5 ? deltaX > 0 : null;
}
