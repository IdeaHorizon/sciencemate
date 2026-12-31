import type { InputTarget } from "../../../lib/generated/chat-request.ts";
import { activityForSnapshot } from "../../execution/lib/run-activity-detail.ts";
import type { ExecutionEvent } from "../../execution/lib/execution-event.ts";
import { belongsToRun } from "../../execution/lib/run-scope.ts";
import { cleanNarrationSnippet } from "../../execution/lib/child-step-summary.ts";
import { say, type Language } from "../../../shared/i18n/language.ts";
import { projectSessionLiveBanner } from "./session-live-banner.ts";

// Only a whole, standalone status query is read-only. A mixed request,
// quoted command or explicit queue selection must reach the normal inbox.
export function isProgressQuestion(text: string): boolean {
  const line = text.trim();
  if (/^\/progress$/iu.test(line)) return true;
  if (!line || line.length > 140 || /[\r\n]/u.test(line)) return false;
  const clauses = line.replace(/[?？!！。.]+$/u, "").split(/[?？]+\s*/u);
  const chinese = /^(?:请问|问一下|请告诉我)?(?:这次|当前|现在|目前)?(?:的)?(?:任务|实验|仿真|模拟|计算|研究)?(?:现在|目前|当前)?(?:执行到哪(?:一)?步了?|到哪(?:一)?步了?|跑到哪(?:里|一步)了?|进度(?:怎么样了?|如何了?|是多少|到哪了|呢)?|进展(?:怎么样了?|如何了?|是什么|呢)?|有什么(?:新)?进展|最新进展是什么|最近一次进展是什么|有新进展吗)$/u;
  const english = /^(?:status(?: update)?|progress(?: update)?|any (?:news|updates?|progress)|how(?:[’\x27]s| is) (?:it|the (?:task|simulation|experiment|run)) going|what(?:[’\x27]s| is) the (?:current status|latest (?:update|progress)))$/iu;
  return clauses.every(clause => chinese.test(clause) || english.test(clause));
}

/** Only a standalone question about the displayed turn bypasses its worker.
 * The ordinary chat request still owns delivery, retries and durable history.
 */
export function progressTarget(
  target: InputTarget | undefined, text: string,
  context: { liveRunId?: string | null; answering: boolean; stopping: boolean; hasFiles: boolean },
): InputTarget | undefined {
  if (target?.mode !== "steer" || target.review_event_id || target.run_id !== context.liveRunId
      || context.answering || context.stopping || context.hasFiles || !isProgressQuestion(text)) {
    return target;
  }
  return { mode: "progress", run_id: target.run_id };
}

export function progressAnswer(
  events: readonly ExecutionEvent[], sessionId: string, runId: string, lang: Language,
) {
  // The backend marks lifecycle and spoken updates as summary events.
  // Keep them for the activity projection, never include private traces.
  const visible = events.filter(event =>
    event.sessionId === sessionId && belongsToRun(event, runId)
    && (event.visibility === "summary" || event.visibility === "standard"));
  const progress = /^(?:agent\.message|orchestrator\.said|step\.|tool\.|task\.|artifact\.|research\.checkpoint|node\.dispatched|run\.(?:parked|blocked|status_unknown|resumed|completed|failed|incomplete|cancelled|retrying|recovering))/;
  const index = visible.findLastIndex(event => progress.test(event.kind));
  const last = visible[index];
  const snapshot = visible.slice(0, index + 1);
  const banner = projectSessionLiveBanner({
    turnRunning: true, waitingPause: null, events: snapshot, lang,
  });
  if (!last || banner?.kind !== "running") {
    return say({
      zh: "本轮还没有可确认的新进展。查询不会打断正在执行的任务。",
      en: "No progress to report yet for this run. Checking does not interrupt the task.",
    }, lang);
  }
  const time = new Date(last.at);
  const at = Number.isNaN(time.valueOf()) ? null : time.toLocaleString(lang === "zh" ? "zh-CN" : "en-US");
  const label = at ? say({ zh: "最近记录于 {time}", en: "Last recorded {time}" }, lang, { time: at }) : null;
  // Child events contribute status, never statements. A legacy dispatch can
  // have text and the same event kind as a genuine interrupt reply.
  const activity = activityForSnapshot(snapshot, false, lang);
  const utterance = last.kind === "agent.message"
    ? activity.narration.findLast(item => item.id === last.id && !item.detailOnly)
    : activity.said.findLast(item => item.id === last.id && !item.dispatch && !item.receipt);
  const statement = utterance && cleanNarrationSnippet(utterance.text);
  if (statement) return [label, statement].filter(Boolean).join(" · ");
  return [label, banner.nodeLabel, banner.headline, banner.progressMeta]
    .filter(Boolean).join(" · ");
}
