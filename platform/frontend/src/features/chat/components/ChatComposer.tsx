"use client";

import { useCallback } from "react";
import { ArrowUp, Loader2, Square } from "lucide-react";
import {
  composerActionButtons,
  isComposerSendDisabled,
  shouldSubmitComposerKey,
} from "../lib/composer-keyboard";
import { draftHasPendingPaste, isLongPaste } from "../lib/long-paste";
import { useT } from "@/shared/i18n";

export function ChatComposer({
  draft,
  setDraft,
  onSend,
  onQueue,
  sending,
  placeholder,
  disabled,
  context,
  attachments,
  uploadingFiles,
  disabledReason,
  onStop,
  stopping,
  canInterject,
  onLongPaste,
}: {
  draft: string;
  setDraft: (v: string) => void;
  onSend: () => void;
  onQueue?: () => void;
  sending?: boolean;
  placeholder: string;
  disabled?: boolean;
  context?: React.ReactNode;
  attachments?: React.ReactNode;
  uploadingFiles?: boolean;
  disabledReason?: string;
  /** 有正在跑的轮时传入 —— 运行中始终可见，不因草稿有字而消失。 */
  onStop?: () => void;
  stopping?: boolean;
  /**
   * 这个会话支持中途插话（后端把话投进正在跑的调度器的收件箱）。
   *
   * 为真时，「跑着」不再禁用输入框和发送键 —— 跑着恰恰是最该让人说话的
   * 时候（调方向、问进度、叫停某个子任务）。为假的场合（全局启动器）保持
   * 原样：一次提交没回来之前别让人重复发。
   */
  canInterject?: boolean;
  /**
   * 贴进来的东西够长（见 lib/long-paste）就不进输入框，交给调用方存成文件。
   * 不传 = 这里没有上传通道（全局启动器），照常贴。
   */
  onLongPaste?: (text: string, selection: { start: number; end: number }) => void;
}) {
  const t = useT();
  const sendDisabled = disabled
    || uploadingFiles
    || isComposerSendDisabled(draft, sending, canInterject)
    || draftHasPendingPaste(draft);
  // 输入框只在**真的不该打字**的时候灰掉（只读 / 状态未知 / 等你回答上面的
  // 问题）。原来它还额外吃一个 `sending` —— 而 sending 在一条流开着的整场
  // 都是真，于是发起那一轮的标签页几小时都打不了字。
  const inputDisabled = Boolean(disabled) || (Boolean(sending) && !canInterject);
  const { showStop, showSend } = composerActionButtons({
    draft,
    running: Boolean(sending) || Boolean(onStop),
    canStop: Boolean(onStop),
    canInterject: Boolean(canInterject),
  });
  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
      // 原生事件整个递给判据：它要看哪些字段由它自己读（isComposing 之外还有
      // keyCode —— WebKit 上中文输入法选词那下回车只在 keyCode 上留了记号）。
      if (!shouldSubmitComposerKey(e.nativeEvent)) return;
      e.preventDefault();
      if (!sendDisabled) onSend();
    },
    [onSend, sendDisabled],
  );
  const handlePaste = useCallback(
    (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
      if (!onLongPaste) return;
      const text = e.clipboardData.getData("text/plain");
      if (!isLongPaste(text)) return;
      e.preventDefault();
      onLongPaste(text, { start: e.currentTarget.selectionStart, end: e.currentTarget.selectionEnd });
    },
    [onLongPaste],
  );

  return (
    <div className="composer">
      {attachments && <div className="composer-attachments">{attachments}</div>}
      {(context || disabledReason) && (
        <div className="composer-context">
          {context}
          {disabledReason && <small>{disabledReason}</small>}
        </div>
      )}
      <textarea
        value={draft}
        disabled={inputDisabled}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={handleKeyDown}
        onPaste={handlePaste}
        placeholder={placeholder}
      />
      <div className="composer-actions">
        {showStop && (
          <button
            type="button"
            className="composer-stop"
            disabled={stopping}
            onClick={onStop}
            aria-label={t({ zh: "停止当前执行", en: "Stop the current execution" })}
            title={t({ zh: "停止当前执行并保留会话", en: "Stop the current execution and keep this session" })}
          >
            {stopping ? <Loader2 className="spin" size={14} /> : <Square size={11} fill="currentColor" />}
          </button>
        )}
        {onQueue && draft.trim() && (
          <button type="button" className="btn-secondary" disabled={sendDisabled} onClick={onQueue}>
            {t({ zh: "本轮结束后发送", en: "Send after this turn" })}
          </button>
        )}
        {showSend && (
          <button
            type="button"
            className="composer-send"
            disabled={sendDisabled}
            onClick={onSend}
            aria-label={t({ zh: "发送", en: "Send" })}
            title={stopping ? t({ zh: "排到停止后的下一轮", en: "Queue for the turn after stopping" }) : canInterject && sending ? t({ zh: "助手正在执行，这条消息会直接发给它", en: "The assistant is working; this message goes straight to it" }) : t({ zh: "发送", en: "Send" })}
          >
            {sending && !canInterject ? <Loader2 className="spin" size={16} /> : <ArrowUp size={16} strokeWidth={2.25} />}
          </button>
        )}
      </div>
    </div>
  );
}
