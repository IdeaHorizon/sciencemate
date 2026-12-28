import type {
  RunActivityDetail,
  RunActivityNarration,
  RunActivityStep,
  RunActivitySaid,
  RunActivityTool,
  RunActivityWorkspaceChange,
} from "./run-activity-detail";
import { audienceOf } from "./event-audience.ts";
import { belongsToRun, sameRun } from "./run-scope.ts";
import { parseRunLineage } from "./research-map.ts";
import { canonicalNodeType } from "../../../shared/node-type.ts";
import { cleanAssistantDisplayText } from "../../chat/lib/chat-message-hygiene.ts";
import { replyPresentation } from "../../chat/lib/reply-presentation.ts";

/**
 * 把一次 run 的叙述和动作**按发生顺序**排回一条时间线。
 *
 * ## 为什么（wangd 2026-08-13 试用）
 *
 * > 「输出的文字都在上面，然后执行的指令、子节点记录啥的都在最下面，
 * >   应该是类似你自己这种吧，一段话，一段 tool call 细节啥的。」
 *
 * 之前的渲染把同一条事件流拆成两坨：叙述全部提到顶上，动作全部折进底下的
 * 「Research activity」。于是"它说了要干什么"和"它干了什么"隔了一整屏 ——
 * 第 3 轮那句"前两轮查得太宽泛，换精准词"回答不了任何问题，因为它旁边
 * 根本没有那次检索。
 *
 * 事件流本来就带 sequence，这里只是把顺序**还给**渲染层：
 * - 顶层叙述 → 独立段落；
 * - 顶层工具 → 各自一条（组的外壳拆掉 —— 壳只有"N recorded actions"一个
 *   信息，代价是把动作和它的解释隔开）；
 * - 子节点 run → 仍是一个可折叠组（它是委派出去的一整段工作），组内再按
 *   同样的规则交错。
 *
 * 这里只排顺序，怎么折叠、失败的动作去哪，是组件的事。
 */
export type RunTimelineItem =
  //: `child` = 这句话**引出的那个子节点**。派发语和子节点状态卡说的是同一件
  //: 事（"我要起 hypothesis" / "hypothesis 进行中"），分成两行读者要先确认它们
  //: 是不是同一个（wangd 2026-08-19：「这三个是重复的」）。合成一条：话尾那个
  //: `→ hypothesis` 直接带上状态并可点开右栏。
  | { kind: "said"; sequence: number; said: RunActivitySaid; repeats?: number; child?: RunActivityStep }
  | { kind: "narration"; sequence: number; narration: RunActivityNarration }
  | { kind: "tool"; sequence: number; tool: RunActivityTool }
  | { kind: "tools"; sequence: number; tools: RunActivityTool[] }
  | { kind: "workspace"; sequence: number; change: RunActivityWorkspaceChange }
  | { kind: "child"; sequence: number; step: RunActivityStep };

export type ChildTimelineItem =
  | { kind: "narration"; sequence: number; narration: RunActivityNarration }
  | { kind: "tool"; sequence: number; tool: RunActivityTool }
  | { kind: "workspace"; sequence: number; change: RunActivityWorkspaceChange };

/**
 * 跑完的**连续**动作收成一行「Ran N commands」；正在跑的和落单的照旧展开。
 *
 * ## 三档，判据是状态与数量（wangd 2026-08-18 指着参考图纠正）
 *
 *   · **正在跑** → 显示它自己的标题（`Waiting for CI on PR 492`）。收束是
 *     "这一批干完了"的总结，正在跑的东西没有总结可言，收起来等于把当下
 *     正在发生的事藏了；
 *   · **跑完、连续 ≥2 条** → 一行 `Ran N commands`，点开看每一条；
 *   · **跑完、只有 1 条** → 显示它自己的标题（`Merged PR 485`）。
 *     "Ran 1 commands" 既难看又比原标题信息少。
 *
 * 收束只跨**相邻**的动作：中间只要夹了一句话、一张卡、一个子节点，就断开
 * 重新计数 —— 那句话正是它们的分组理由（参考图里每一组前面都有一句）。
 */
const IN_FLIGHT: ReadonlySet<RunActivityTool["status"]> = new Set(["running", "retrying"]);

export function collapseFinishedToolRuns(items: RunTimelineItem[]): RunTimelineItem[] {
  const out: RunTimelineItem[] = [];
  let batch: RunActivityTool[] = [];
  const flush = () => {
    if (batch.length === 0) return;
    if (batch.length === 1) {
      out.push({ kind: "tool", sequence: batch[0].sequence, tool: batch[0] });
    } else {
      out.push({ kind: "tools", sequence: batch[0].sequence, tools: batch });
    }
    batch = [];
  };
  for (const item of items) {
    if (item.kind === "tool" && !IN_FLIGHT.has(item.tool.status)) {
      batch.push(item.tool);
      continue;
    }
    flush();
    out.push(item);
  }
  flush();
  return out;
}

/**
 * 只留**对话受众**的条目 —— 左栏用。
 *
 * 生命周期/计量类条目按事件自己声明的受众判（见 event-audience.ts）。而
 * 独白、工具、said 这些"取决于是谁的 run"的条目，到得了主线的**只有调度器
 * 自己的**（run 作用域在 buildRunTimeline 已经分好了），所以在这里一律属于
 * 对话 —— 拿 audience 表的默认值来判它们，就是拿"右栏该怎么画"回答"左栏
 * 该不该画"，两个问题一个判据（[[两个视图两个问题]]）。
 */
export function conversationOnly(items: RunTimelineItem[]): RunTimelineItem[] {
  return items.filter((item) => {
    if (item.kind === "said") {
      return audienceOf(item.said.receipt ? "interrupt.acknowledged" : "orchestrator.said") === "conversation";
    }
    // 到得了主线的独白**只有调度器自己的**（子节点的进它自己的组，见
    // buildRunTimeline 的 run 作用域）—— 那是"它在跟你说它在干什么"，属于
    // 对话。event-audience 表里 "agent.message": "process" 记的是**默认归属**
    // （右栏、执行历史里子节点独白按过程完整呈现），表自己的注释写明主线
    // 归属由 run 作用域决定 —— 可这里曾拿默认值当判据，audienceOf 是常量
    // process，于是恒 false：调度器整轮说的每一句话在左栏一个字都不剩。
    // 紧挨着下面的 tool 分支就是同一个 bug 修对的那一半，narration 没跟上。
    if (item.kind === "narration") return true;
    if (item.kind === "workspace") return audienceOf("workspace.changed") === "conversation";
    // 子节点卡是"这一轮派了谁"的对话级摘要（细节在右栏），永远留在对话里。
    if (item.kind === "child") return true;
    // 到得了主线的工具调用**只有调度器自己的**（子节点的进它自己的组，见
    // buildRunTimeline）—— 那是"它在干活"，属于对话，和子节点内部过程不是
    // 一回事。2026-08-18 一度把两者一起判成过程，于是调度器在左栏变成了哑巴。
    return true;
  });
}

export function buildRunTimeline(
  activity: Pick<RunActivityDetail, "steps" | "narration">
    & { workspaceChanges?: RunActivityWorkspaceChange[]; said?: RunActivitySaid[] },
  rootRunId: string | undefined,
): RunTimelineItem[] {
  const childRunIds = new Set(
    activity.steps
      .filter((step) => step.kind === "child" && step.runId)
      .map((step) => step.runId as string),
  );
  const items: RunTimelineItem[] = [];
  // Nested dispatches still need cards. The activity projection has already
  // routed their prose to the owning node and kept replies with their anchors.
  const knownRunIds = new Set(rootRunId ? [...childRunIds, rootRunId] : childRunIds);
  // Only old, unanchored dispatch lines may be folded by text.
  const saids = [...(activity.said ?? [])]
    .filter((said) => !said.runId || knownRunIds.size === 0 || knownRunIds.has(said.runId))
    .sort((a, b) => a.sequence - b.sequence);
  for (const said of saids) {
    const previous = items.at(-1);
    // 回执不按正文去重（正文恒空，两条不同插话的回执会被错并成 ×2）。
    if (previous?.kind === "said" && !said.dispatch && !previous.said.dispatch
      && !said.receipt && !previous.said.receipt
      && isDispatchLine(said) && isDispatchLine(previous.said)
      && sameRun(previous.said.runId, said.runId) && previous.said.aboutNodeType === said.aboutNodeType
      && previous.said.text === said.text) {
      previous.repeats = (previous.repeats ?? 1) + 1;
      continue;
    }
    items.push({ kind: "said", sequence: said.sequence, said });
  }
  for (const narration of activity.narration) {
    if (narration.detailOnly) continue;
    // 子节点的话进它自己的组；只有顶层 run 的话（或归属不明的旧记录）上主线。
    if (narration.detailOnly === undefined && narration.runId && childRunIds.has(narration.runId)) continue;
    if (narration.runId && rootRunId && !belongsToRun({ runId: narration.runId }, rootRunId)) continue;
    items.push({ kind: "narration", sequence: narration.sequence, narration });
  }
  for (const change of activity.workspaceChanges ?? []) {
    // 同叙述：子节点的文件改动进它自己的组，主线只放顶层 run 的。
    if (change.runId && childRunIds.has(change.runId)) continue;
    if (change.runId && rootRunId && !belongsToRun({ runId: change.runId }, rootRunId)) continue;
    items.push({ kind: "workspace", sequence: change.sequence, change });
  }
  for (const step of activity.steps) {
    if (step.kind === "child") {
      items.push({ kind: "child", sequence: step.sequence, step });
      continue;
    }
    for (const tool of step.tools) {
      items.push({ kind: "tool", sequence: tool.sequence, tool });
    }
  }
  items.sort((a, b) => a.sequence - b.sequence);
  return foldChildIntoItsDispatchLine(items);
}

/** Match each dispatch to at most one child, preferring its runtime identity. */
function foldChildIntoItsDispatchLine(items: RunTimelineItem[]): RunTimelineItem[] {
  const lines = items.filter((item) => item.kind === "said")
    .filter(({ said }) => isDispatchLine(said) && !said.receipt);
  const children = items.filter((item) => item.kind === "child");
  const childrenByDispatch = new Map(children.flatMap(({ step }) =>
    (step.dispatchIds ?? []).map((id) => [id, step] as const),
  ));
  const assigned = new Set<RunActivityStep>();
  const repeated = new Set<RunTimelineItem>();

  for (const line of lines) {
    const id = line.said.dispatch?.dispatchId;
    const exact = id ? childrenByDispatch.get(id) : undefined;
    if (!exact) continue;
    // A resumed child can report a new dispatch id for the same activity.
    if (assigned.has(exact)) {
      repeated.add(line);
      continue;
    }
    line.child = exact;
    assigned.add(exact);
  }

  // Older events lacked the child's dispatch id. Within a parent's timeline,
  // prefer the latest matching announcement before the child's first step.
  // When the child subprocess logs `run.started` slightly BEFORE the parent logs
  // `node.dispatched` (observed in real sessions where child starts at seq N and
  // parent's dispatch record lands at seq N+5 without `parentDispatchId`), also
  // match the earliest unassigned `node.dispatched` right after the child start
  // (before the next child dispatch of the same nodeType) so we never leave an
  // orphaned "已派发" ghost next to a real child card.
  for (let idx = 0; idx < children.length; idx += 1) {
    const item = children[idx];
    const { step } = item;
    if (assigned.has(step) || step.dispatchIds?.length) continue;
    const adjacent = items[items.indexOf(item) - 1];
    const nodeType = childNodeTypeOf(step);
    const sameParent = (line: Extract<RunTimelineItem, { kind: "said" }>) =>
      !repeated.has(line)
      && !line.child
      && canonicalNodeType(line.said.aboutNodeType) === nodeType
      && (!step.parentRunId || !line.said.runId || step.parentRunId === line.said.runId);

    const beforeLine = lines.findLast((line) =>
      sameParent(line)
      && line.sequence <= step.sequence
      && (Boolean(line.said.dispatch) || line === adjacent),
    );
    if (beforeLine) {
      beforeLine.child = step;
      assigned.add(step);
      continue;
    }

    // Fallback for out-of-order ingestion where `node.dispatched` arrived right
    // after `run.started` without `parentDispatchId`. Bound the search before the
    // next child of the same nodeType so we never steal a later dispatch.
    const nextSameTypeChild = children.slice(idx + 1).find((candidate) =>
      childNodeTypeOf(candidate.step) === nodeType
      && (!step.parentRunId || !candidate.step.parentRunId || step.parentRunId === candidate.step.parentRunId),
    );
    const upperBound = nextSameTypeChild ? nextSameTypeChild.sequence : Number.POSITIVE_INFINITY;
    const afterDispatch = lines.find((line) =>
      sameParent(line)
      && Boolean(line.said.dispatch)
      && line.sequence > step.sequence
      && line.sequence < upperBound,
    );
    if (afterDispatch) {
      afterDispatch.child = step;
      assigned.add(step);
    }
  }
  return items.filter((item) => !repeated.has(item) && (item.kind !== "child" || !assigned.has(item.step)));
}

function childNodeTypeOf(step: RunActivityStep): string {
  return canonicalNodeType((step.runId && parseRunLineage(step.runId)?.nodeType) || step.title || "");
}

/**
 * 去掉与本轮回复正文相同的顶层叙述。框架可能在正式消息末尾附加文件和核对结果。
 *
 * ## 为什么（2026-08-17，会话 c9deb4f2）
 *
 * 调度器一轮收尾的那段话走**两个通道**送达前端：回复契约 → 持久的
 * assistant 消息正文；transcript 摄取 → `agent.message` 叙述事件。单轮 turn
 * 里这俩就是同一句话 —— 用户看到回复正文下面紧跟一条一模一样的「第 1 轮」。
 *
 * 比较时双方使用历史消息相同的显示规则，只剥离已识别的框架尾注。中间轮次
 * 的叙述与回复不同，不受影响 —— 它们只存在于事件流里（刷新后 assistant 消息
 * 只有终稿），必须继续上时间线。
 *
 * 回复缺失（刷新后旧会话、终稿没送到）时原样保留 —— 此时叙述是那段话的
 * 唯一记录，删了内容就丢了。
 */
export function withoutReplyEcho(
  items: RunTimelineItem[],
  replyText: string | undefined | null,
): RunTimelineItem[] {
  const reply = cleanAssistantDisplayText(replyText ?? "");
  if (!reply) return items;
  const { body } = replyPresentation(reply);
  // One delivered reply can replace at most one narration in this window.
  // Earlier observations, including a repeated answer after a correction, survive.
  const echo = items.findLastIndex((item) => {
    if (item.kind !== "narration" || item.narration.previewOnly) return false;
    const text = cleanAssistantDisplayText(item.narration.text);
    return text === reply || text === body;
  });
  return echo < 0 ? items : items.filter((_, index) => index !== echo);
}

/** 子节点组内部的时间线：它自己的叙述、工具与文件改动，同样按发生顺序交错。 */
/** 锚到某条消息的答复/回执在**那条消息的槽位**里渲染，不占 run 窗口 ——
 * 否则同一句话画两遍，或只画在错的位置。没锚的照旧：老事件和 CLI 投递没有
 * message_id，不能让它们无处可去。
 *
 * 判据只认**消息锚**（`repliesToMessageId`）。派发线（带 aboutNodeType、尾巴上
 * 折着子节点卡的那句）在一轮之内说出来时只带提交号，不是回声 —— 2026-09-02
 * 实测它被当回声滤掉，子节点卡随之消失（见 run-activity-detail.ts 的
 * RunActivitySaid.repliesToMessageId 注释）。这个函数从组件里抽出来，是为了
 * 能拿真实事件页当输入做变异测试；组件里的 JSX 链测不到。 */
/** 这句话是不是**派发线** —— 它引出了一个子节点。
 *
 * 一条规则，三个消费者：run 窗口的让位（`withoutMessageAnchoredSaids`）、
 * 折叠（`foldChildIntoItsDispatchLine`）、以及组件里画不画 `→ node` 那个胶囊。
 * 此前它只是 `withoutMessageAnchoredSaids` 里的一个内联布尔，组件那边各判一遍
 * —— 于是插话槽位里的**答复**也被画上了 `→ experiment`，而答复没有子节点卡可
 * 折，标签退化成 `is-static`：一段灰字、点不开、不说进行中也不说完成（#776）。
 *
 * **答复不是派发。** `aboutNodeType` 在一条答复上说的是"这句话在讲哪个节点"
 * （"我把这四条注入到正在跑的 experiment 节点"），不是"这句话派了 experiment"。
 * 给它画一个派发affordance 是在承诺一个不存在的去处。
 *
 * 另一条修法是让槽位里的答复也去折一张卡 —— 那要靠"这句话之后最先开跑 / 最近
 * 的那张"去**猜**它指哪一次派发。猜出来的关系点开就是错的卡；不画才是如实的。
 */
export function isDispatchLine(said: RunActivitySaid, child?: RunActivityStep): boolean {
  // 答复由它锚的那条消息的槽位负责画，它本身不派发任何东西。
  if (said.repliesToMessageId) return false;
  return Boolean(said.aboutNodeType) || Boolean(child);
}

export function withoutMessageAnchoredSaids(items: RunTimelineItem[]): RunTimelineItem[] {
  return items.filter((item) => {
    if (item.kind !== "said") return true;
    // 真锚（回答某条消息）：那条消息的槽位负责画它。
    if (item.said.repliesToMessageId) return false;
    // 只带提交号的**纯答复文字**：它就是这一趟的回复正文，消息侧已经有一份
    // （老数据没有专用锚字段时靠这条让位，见 run-activity-detail.test 的用例）。
    // 派发线不是回声：它记录的是"派了谁"，尾巴上折着子节点卡 —— 留在 run 窗口。
    if (item.said.submissionId && !isDispatchLine(item.said, item.child)) return false;
    return true;
  });
}

/** 锚到某条消息的回执与答复 —— 那条消息的槽位要画的全部内容。
 *
 * 与 withoutMessageAnchoredSaids 是同一条规则的两面：那边把它们从 run 窗口里
 * 让出去，这边把它们收进消息槽位。两边共用一个判据（真锚优先；老数据没有专用
 * 锚字段时，提交号恰好就是那条消息的 id —— 调用方知道 messageId，所以是精确
 * 匹配，不是猜）。抽成纯函数是为了能拿真实事件页做变异测试：#766 的现场就是
 * 让位做了、接住没做 —— 两头落空，而 JSX 里的判断谁都测不到。
 *
 * 回执是"还没人说话"期间的占位：模型一开口就让位；因此有 replies 时不返回
 * receipt。 */
export function saidsAnchoredTo(
  said: readonly RunActivitySaid[],
  messageId: string,
): { replies: RunActivitySaid[]; receipt?: RunActivitySaid } {
  const anchored = said.filter(
    (item) => !item.dispatch && (item.repliesToMessageId === messageId || item.submissionId === messageId),
  );
  const replies = anchored.filter((item) => !item.receipt);
  const receipt = replies.length ? undefined : anchored.findLast((item) => item.receipt);
  return { replies, receipt };
}

export function belongsToChildDispatch(
  step: RunActivityStep,
  item: { runId?: string; sequence: number; detailOnly?: boolean },
): boolean {
  // Legacy subagent steps sometimes shared their parent run ID.
  if (item.detailOnly === false) return false;
  return Boolean(step.runId && belongsToRun({ runId: item.runId }, step.runId))
    && (step.dispatchStart === undefined || item.sequence >= step.dispatchStart)
    && (step.nextDispatchStart === undefined || item.sequence < step.nextDispatchStart);
}

export function buildChildTimeline(
  step: RunActivityStep,
  narration: readonly RunActivityNarration[],
  workspaceChanges: readonly RunActivityWorkspaceChange[] = [],
): ChildTimelineItem[] {
  const items: ChildTimelineItem[] = [];
  for (const item of narration) {
    if (!belongsToChildDispatch(step, item)) continue;
    items.push({ kind: "narration", sequence: item.sequence, narration: item });
  }
  for (const change of workspaceChanges) {
    if (!belongsToChildDispatch(step, change)) continue;
    items.push({ kind: "workspace", sequence: change.sequence, change });
  }
  for (const tool of step.tools) {
    items.push({ kind: "tool", sequence: tool.sequence, tool });
  }
  return items.sort((a, b) => a.sequence - b.sequence);
}
