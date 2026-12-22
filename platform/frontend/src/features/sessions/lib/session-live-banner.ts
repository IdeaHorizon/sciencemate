import { say, type Language } from "../../../shared/i18n/language.ts";
import type { ExecutionEvent } from "../../execution/lib/execution-event.ts";
import { activityForSnapshot } from "../../execution/lib/run-activity-detail.ts";
import { summarizeChildStep } from "../../execution/lib/child-step-summary.ts";
import { nodeDisplayName } from "../../execution/lib/display-names.ts";
import { parseRunLineage } from "../../execution/lib/research-map.ts";
import type { ChatPause } from "../../chat/types.ts";
import { decisionQuestion } from "../../chat/lib/decision-package.ts";

export type SessionLiveBanner =
  | {
      kind: "running";
      nodeLabel: string;
      headline: string;
      liveAction?: string;
      progressMeta?: string;
      targetNode?: { nodeType: string; stepId?: string };
    }
  | {
      kind: "waiting";
      badge: string;
      headline: string;
      fromNode?: string;
      isPermission: boolean;
    };

/**
 * Derives the conditional top-of-chat live status strip.
 *
 * - Returns `null` whenever the session is idle / ended (zero clutter on
 *   completed conversations).
 * - When actively running: tells the PI at a glance *which node is working*,
 *   *what sub-goal it is currently tackling*, and *how far along it is* — even
 *   while scrolled up reading earlier conclusions.
 * - When awaiting human input/decision/permission: pins a calm jump cue to
 *   the active HITL card so it is never lost off-screen.
 */
export function projectSessionLiveBanner(input: {
  turnRunning: boolean;
  waitingPause: ChatPause | null;
  events: readonly ExecutionEvent[] | undefined;
  lang: Language;
}): SessionLiveBanner | null {
  const { turnRunning, waitingPause, events, lang } = input;

  if (waitingPause) {
    const isPermission = waitingPause.kind === "permission";
    const badge = isPermission
      ? say({ zh: "需要你授权", en: "Approval needed" }, lang)
      : waitingPause.kind === "decision"
        ? say({ zh: "需要你决策", en: "Decision needed" }, lang)
        : say({ zh: "等你回复", en: "Input needed" }, lang);
    const fromNode = waitingPause.header
      || (waitingPause.askingNodeType ? nodeDisplayName(waitingPause.askingNodeType, lang) : undefined);
    return {
      kind: "waiting",
      badge,
      headline: decisionQuestion(waitingPause, lang),
      fromNode,
      isPermission,
    };
  }

  if (!turnRunning) return null;

  const activity = events?.length ? activityForSnapshot(events, false, lang) : undefined;
  if (activity?.rootEnded) return null;
  const activeChild = activity?.steps.findLast(
    (step) => step.kind === "child" && step.status === "running",
  );
  if (activeChild && activity) {
    const nodeType = (activeChild.runId && parseRunLineage(activeChild.runId)?.nodeType)
      || activeChild.title
      || "research";
    const summary = summarizeChildStep(activeChild, activity.narration, activity.workspaceChanges, lang);
    const meta: string[] = [];
    if (summary.turnCount > 0) {
      meta.push(say({ zh: "第 {turn} 步", en: "Step {turn}" }, lang, { turn: summary.turnCount }));
    }
    if (summary.actionCount > 0) {
      meta.push(say(
        { zh: "{count} 项操作", en: "{count} action{s}" },
        lang,
        { count: summary.actionCount, s: summary.actionCount === 1 ? "" : "s" },
      ));
    }
    return {
      kind: "running",
      nodeLabel: nodeDisplayName(nodeType, lang),
      headline: summary.headline ?? say({ zh: "正在推进研究步骤", en: "Working on this step" }, lang),
      liveAction: summary.liveAction,
      progressMeta: meta.join(" · ") || undefined,
      targetNode: { nodeType, stepId: activeChild.id },
    };
  }

  return {
    kind: "running",
    nodeLabel: say({ zh: "研究助手", en: "Research assistant" }, lang),
    headline: activity?.currentStatus ?? say({ zh: "正在处理你的请求", en: "Working on your request" }, lang),
  };
}
