import { isImeHandledKey } from "../../../shared/keyboard.ts";

/**
 * 判据要看的字段 —— 原生 KeyboardEvent 天然满足这个形状，调用方把
 * `e.nativeEvent` 整个递过来就行，别在调用处手抄字段：抄漏了哪个，这里就
 * 少一道防线（抄漏 keyCode 正是中文输入法选词把消息发出去的那个 bug）。
 */
export type ComposerKeyInput = {
  key: string;
  shiftKey?: boolean;
  metaKey?: boolean;
  ctrlKey?: boolean;
  isComposing?: boolean;
  keyCode?: number;
};

export function shouldSubmitComposerKey(input: ComposerKeyInput) {
  if (input.key !== "Enter" || isImeHandledKey(input)) return false;
  return !input.shiftKey || Boolean(input.metaKey || input.ctrlKey);
}

/**
 * 发送键什么时候不能按。
 *
 * `sending` 曾经一票否决 —— 那是把两件事当成一件：「这次提交还在飞」和
 * 「agent 还在干活」。会话里一轮能跑几小时，SSE 流全程开着，于是发起那一
 * 轮的这个标签页整场都按不了发送、输入框也是灰的 —— 而后端**一直支持**
 * 中途插话（同一个入口机械分流成 routed=interject）。能插话的场合，跑着
 * 恰恰是最该让人说话的时候。
 *
 * 所以 `canInterject` 为真时，跑着不再禁用；只有"没字可发"才禁。
 */
export function isComposerSendDisabled(
  draft: string,
  sending?: boolean,
  canInterject?: boolean,
) {
  if (draft.trim().length === 0) return true;
  return canInterject ? false : Boolean(sending);
}

/**
 * 右下角动作槽的显示状态（第一性原理：急刹车与补充发送是两个正交意图）。
 *
 * - 停止（急刹车）：只要有可中断的运行（running && canStop）就**永远保持可见**，
 *   绝不因为输入框里有草稿而消失（用户最常需要点停止的时刻，恰恰是刚发现发错
 *   消息、已经在框里改好草稿准备先停再重发的时候）。
 * - 发送：空闲时常驻；运行中仅在输入框有字且允许插话时与停止键并排出现，避免
 *   在运行且无字时多摆一个灰掉的无效发送钮。
 */
export function composerActionButtons({
  draft,
  running,
  canStop,
  canInterject = true,
}: {
  draft: string;
  running: boolean;
  canStop: boolean;
  canInterject?: boolean;
}): { showStop: boolean; showSend: boolean } {
  const showStop = running && canStop;
  const hasDraft = draft.trim().length > 0;
  const showSend = !showStop || (canInterject && hasDraft);
  return { showStop, showSend };
}

/** 保留向后兼容的主动作判断。 */
export function composerPrimaryAction({ draft, running, canStop }: {
  draft: string;
  running: boolean;
  canStop: boolean;
}): "send" | "stop" {
  if (draft.trim().length > 0) return "send";
  return running && canStop ? "stop" : "send";
}
