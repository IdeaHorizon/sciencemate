"use client";

import { useCallback } from "react";
import { ArrowUp, ListPlus, Loader2, Square } from "lucide-react";
import {
  composerActionButtons,
  isComposerSendDisabled,
  shouldSubmitComposerKey,
} from "../lib/composer-keyboard";
import { takeFilePaste } from "../lib/clipboard-files";
import { pushError } from "@/stores/notification";
import { draftHasPendingPaste, isLongPaste } from "../lib/long-paste";
import { useT } from "@/shared/i18n";

export function ChatComposer({
  draft,
  setDraft,
  onSend,
  onQueue,
  stopIntent,
  draftBlocked,
  running = false,
  queueing = false,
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
  onPasteFiles,
}: {
  draft: string;
  setDraft: (v: string) => void;
  onSend: () => void;
  onQueue?: () => void;
  stopIntent?: boolean;
  draftBlocked?: boolean;
  running?: boolean;
  queueing?: boolean;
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
  onPasteFiles?: (files: File[]) => void;
  /**
   * 贴进来的东西够长（见 lib/long-paste）就不进输入框，交给调用方存成文件。
   * 不传 = 这里没有上传通道（全局启动器），照常贴。
   */
  onLongPaste?: (text: string, selection: { start: number; end: number }) => void;
}) {
  const t = useT();
  const starting = running && !onQueue && !queueing && !onStop;
  const sendDisabled = disabled
    || draftBlocked
    || starting
    || uploadingFiles
    || isComposerSendDisabled(draft, sending, canInterject)
    || draftHasPendingPaste(draft);
  // 输入框只在**真的不该打字**的时候灰掉（只读 / 状态未知 / 等你回答上面的
  // 问题）。原来它还额外吃一个 `sending` —— 而 sending 在一条流开着的整场
  // 都是真，于是发起那一轮的标签页几小时都打不了字。
  const inputDisabled = Boolean(disabled) || (Boolean(sending) && !canInterject);
  const { showStop, showSend } = composerActionButtons({
    draft,
    running: running || Boolean(onStop),
    canStop: Boolean(onStop),
    canInterject: Boolean(canInterject),
  });
  const sendLabel = stopIntent ? t({ zh: "请求停止本轮", en: "Request stop" })
    : onQueue ? t({ zh: "立即发给本轮", en: "Send to this turn" })
    : queueing ? t({ zh: "加入队列", en: "Add to queue" }) : t({ zh: "发送", en: "Send" });
  const stopLabel = stopping ? t({ zh: "正在停止", en: "Stopping" })
    : starting ? t({ zh: "正在启动", en: "Starting" })
    : showStop ? t({ zh: "停止当前执行", en: "Stop the current execution" })
    : t({ zh: "运行中，暂时无法停止", en: "Running. Stop is currently unavailable" });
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
      if (onPasteFiles) {
        const files = takeFilePaste(e);
        if (files) {
          if (files.length) onPasteFiles(files);
          else pushError(t({
            zh: "无法读取剪贴板中的文件，请用“添加文件”选择原件。",
            en: "Could not read the files from the clipboard. Choose them with Add a file.",
          }));
          return;
        }
      }
      if (!onLongPaste) return;
      const text = e.clipboardData.getData("text/plain");
      if (!isLongPaste(text)) return;
      e.preventDefault();
      onLongPaste(text, { start: e.currentTarget.selectionStart, end: e.currentTarget.selectionEnd });
    },
    [onLongPaste, onPasteFiles, t],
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
        aria-label={placeholder}
        value={draft}
        disabled={inputDisabled}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={handleKeyDown}
        onPaste={handlePaste}
        placeholder={placeholder}
      />
      <div className="composer-actions">
        {onQueue && !stopIntent && draft.trim() && (
          <button type="button" className="composer-defer" disabled={sendDisabled} onClick={onQueue}>
            {t({ zh: "本轮结束后发", en: "Queue for later" })}
          </button>
        )}
        {showSend && !stopIntent && (
          <button type="button" className="composer-send" disabled={sendDisabled} onClick={onSend}
            aria-label={sendLabel} title={sendLabel}>
            {queueing ? <ListPlus size={16} /> : <ArrowUp size={16} strokeWidth={2.25} />}
          </button>
        )}
        {(running || showStop) && (
          <button type="button" className="composer-stop" disabled={!showStop || stopping}
            onClick={stopIntent ? onSend : onStop} aria-label={stopIntent ? sendLabel : stopLabel} title={stopIntent ? sendLabel : stopLabel}>
            {stopping || starting ? <Loader2 className="spin" size={15} /> : <Square size={13} fill="currentColor" />}
          </button>
        )}
      </div>
    </div>
  );
}
