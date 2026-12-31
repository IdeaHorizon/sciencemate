import type { ChatPause } from "@/features/chat";
import type { InputTarget } from "@/lib/generated/chat-request";
import type { ResearchSession, RunExecutionView, SessionExecutionView } from "../types";
import type { Language } from "../../../shared/i18n/language.ts";
import { toChatPause } from "./session-presentation.ts";

/**
 * 决策卡与聊天输入框的呈现由同一个纯函数决定，组件照着渲染。
 *
 * ## 为什么这件事必须是纯函数（2026-09-01 的第二半）
 *
 * 那次锁死的最后一跳发生在 JSX 里：
 *
 *     <ChatRunActivity status={session.execution.phase} … />   ← 传的是 "alive"
 *     const waiting = status === "waiting_human" || status === "waiting_permission";
 *     if (!running && !attention && !failed) return null;      ← 整张卡没了
 *
 * 同一个组件在**另一个**调用点把 waitingOn 翻译对了。两个调用点、两份翻译，
 * 而 prop 类型是 `string | null` —— `"alive"` 落进去编译器一声不吭。
 *
 * 这个仓库的前端测试是 `node --test` 跑 `*.test.ts`，**碰不到 .tsx**。也就是说
 * 判断只要待在 JSX 里，就没有任何东西测得到它。所以修法不是"把那一行改对"，
 * 是**把判断搬出 JSX**：组件退化成一个 `switch (plan.kind)`，没有自己的条件
 * 可以写错；判断落在这里，能用现场那份真 payload 直接回放。
 *
 * 不可测的地方不许有判断。
 */
/** 认领锚点只需要这两样。会话消息与聊天消息都满足它，不必二选一。 */
type OfferBearingMessage = { id: string; offerId?: string | null };

export type SessionInputPlan =
  /** 显示快捷选项，同时保留聊天。`pause` 已可直接渲染。 */
  | { kind: "prompt"; pause: ChatPause; anchorMessageId: string | null }
  /** 只显示聊天。`degraded` 有值时说明卡片无法呈现，如实告诉用户。 */
  | { kind: "composer"; degraded?: string }
  /** 谁都不能动。`recheckAt` 是这个判断自己会过期的时刻。 */
  | { kind: "locked"; reason: string; recheckAt: string | null };

export function canUseComposer(plan: SessionInputPlan | null): boolean {
  return plan !== null && plan.kind !== "locked";
}

/** Resolve both buttons against the same turn shown in the composer. */
export function composerTargets(
  view: Pick<RunExecutionView, "phase" | "runId">,
  waitingForInput: boolean,
  stopping: boolean,
): { send?: InputTarget; queue?: InputTarget } {
  const run_id = view.runId;
  if (!run_id || view.phase !== "alive") return {};
  if (stopping) return { send: { run_id, mode: "after_stop" } };
  if (waitingForInput) return {};
  return { send: { run_id, mode: "steer" }, queue: { run_id, mode: "next" } };
}

/** A single continuation action for every mode. Never replace a live decision
 * or a delivery recovery with a new turn. */
export function continueTarget(view: Pick<SessionExecutionView,
  "runId" | "phase" | "outcome" | "answer" | "waitingOn" | "stopping" | "pauseRecovery" | "completions"
>): InputTarget | undefined {
  if (!view.runId || view.phase === "alive" || view.waitingOn || view.stopping ||
      view.answer.via !== "composer" || view.pauseRecovery ||
      view.completions?.some(item => item.runId === view.runId)) return;
  if (view.phase === "interrupted" || view.outcome === "cancelled" ||
      view.outcome === "failed" || view.outcome === "incomplete") {
    return { mode: "continue", run_id: view.runId };
  }
}

/** Reviewing a blocker starts a new turn. Only a fresh operation may ask for consent. */
export function networkReviewTarget(view: SessionExecutionView, eventId: string): InputTarget | undefined {
  if (!view.runId || view.phase === "interrupted" || view.outcome === "cancelled" || view.stopping ||
      view.waitingOn || view.answer.via !== "composer" || view.pauseRecovery ||
      view.completions?.some(item => item.runId === view.runId) ||
      !view.networkReviews?.some(item => item.ready && item.eventId === eventId)) return;
  return { mode: "continue", run_id: view.runId, review_event_id: eventId };
}

/** A just-started run can be visible before its worker can be interrupted.
 * Rechecking must never redirect a stop to the next run in this session. */
export function canInterruptRun(runId: string, view?: Pick<RunExecutionView, "phase" | "runId" | "canStop" | "stopping">) {
  return Boolean(runId && view?.runId === runId && view.phase === "alive" && view.canStop && !view.stopping);
}

/** Explicit dialog controls only. Conditional questions, quotes, and stopping a
 * particular subtask go to the current run as text, never to the cancel API.
 * Preserve instructions after a stop as an editable draft, not a new run. */
export function stopRequest(draft: string): { remainder: string } | null {
  const line = draft.trim();
  if (/[\r\n?？]/u.test(line)) return null;
  const match = /^(?:(?:请|麻烦)?(?:先)?(?:停一下|暂停一下|停一停|停下|停|暂停|停止|取消本轮|别再跑了|别跑了|别再继续了|不要再跑了)(?:当前执行|当前任务|本轮任务|本轮|这次执行|运行|执行)?|(?:please\s+)?(?:stop|pause)(?:\s+(?:now|this run|the current run))?)(?:[。.!！…\s]*|[，,。！!]\s*(.+))$/iu.exec(line);
  if (!match) return null;
  const remainder = match[1]?.trim() ?? "";
  if (/^(?:会|是否|能否|要是|假如|如果|when\b|if\b|will\b|would\b)/iu.test(remainder)) return null;
  return { remainder };
}

/** Stay on this turn by default. Only a leading, explicit deferral queues work. */
export function requestsNextTurn(draft: string): boolean {
  return /^\s*(?:等?(?:本轮|这轮|这次)?(?:跑完|做完|完成|结束)(?:后|以后)?再|(?:下一轮|下轮)(?:请|再|帮|做|执行|[，,：:\s])|(?:after (?:this|the current) (?:run|turn)(?: finishes)?|next turn)[,: ]+\S)/iu.test(draft)
    && !/[?？]/u.test(draft);
}

/** Only a standalone time-limit clause for a new task. Keep measurements,
 * quotations, hypothetical limits and multiple time values as ordinary text. */
export function taskMinutes(raw: string): number | undefined {
  if (raw.length > 1600 || /[?？“”「」"'"`\r\n]/u.test(raw)) return;
  const draft = raw.normalize("NFKC");
  if (draft.match(/\d+\s*(?:分钟|小时|minutes?\b|hours?\b)/giu)?.length !== 1) return;
  const clause = /(?:^|[，,。；;!！])\s*(?:(?:这次|本次|本轮)?(?:最多(?:用|运行|花)?|限时|时间上限(?:为)?)\s*([1-9]\d{0,4})\s*(分钟|小时)|(?:time limit[: ]+|(?:spend |take )?at most |up to )([1-9]\d{0,4})\s*(minutes?|hours?))\s*(?=$|[，,。；;!！.])/iu.exec(draft);
  if (!clause) return;
  return Number(clause[1] ?? clause[3]) * (/^(?:小时|hours?)$/iu.test(clause[2] ?? clause[4]) ? 60 : 1);
}

export function sessionInputPlan(input: {
  session: ResearchSession;
  messages: readonly OfferBearingMessage[];
  /** 这个标签页此刻正在发送 —— 后端不知道的唯一一件事。 */
  sending: boolean;
  /** 呈递没带问句时，卡片上补的那一句用哪种语言。 */
  lang: Language;
}): SessionInputPlan {
  const answer = input.session.execution.answer;
  if (input.sending) {
    // 在飞的那一刻手里这份 view 已经是旧的：拿它渲染一张"待答卡片"，人可能
    // 会去回答一个刚刚已经被答掉的问题。等这一轮的终帧带回新的局面。
    return { kind: "composer" };
  }
  if (answer.via === "none") {
    return { kind: "locked", reason: answer.reason, recheckAt: answer.until ?? null };
  }
  if (answer.via === "pause") {
    const pause = toChatPause(answer.pause, input.lang);
    // 类型上 via==="pause" 就该有卡；真转不出来（问句都没有）时**不许**留在
    // prompt 分支 —— 那就是"说了走卡片却没有卡片"。降级成输入框，别锁人。
    if (!pause) return { kind: "composer", degraded: "pause_body_unavailable" };
    return { kind: "prompt", pause, anchorMessageId: anchorFor(pause, input.messages) };
  }
  return { kind: "composer", degraded: answer.degraded };
}

/**
 * 待答卡片画在**它自己那条消息**的位置上。
 *
 * 按呈递 id 认领（消息带着后端 `session_messages.offer_id`），不拿文案当身份
 * —— 拿文案当身份正是决策卡无限重现那次事故的引擎。
 *
 * 认不领时返回 null：卡片改画在列表底部。那不是"第二条路径"，是"没有锚点"
 * 这个明确情形的出口，判据机械可判。
 *
 * ⚠️ 2026-09-01：底部那条出口此前**是坏的**（它是传错 status 的那个调用点），
 * 而只有"呈递没有身份"时才会走到它 —— 于是缺陷藏了起来：带 offer_id 的
 * 决策卡一切正常，不带的（`request_human_input`、老会话）整张卡消失。
 * 现在两个位置渲染的是同一个 plan，不存在"另一条分支"。
 */
function anchorFor(
  pause: ChatPause,
  messages: readonly OfferBearingMessage[],
): string | null {
  const offerId = pause.offerId?.trim();
  if (!offerId) return null;
  return messages.findLast((message) => message.offerId === offerId)?.id ?? null;
}
