"use client";

import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { AlertCircle, ArrowDown } from "lucide-react";
import { cn } from "@/shared/ui";
import { useInterfaceSettings } from "@/features/settings/InterfaceSettingsProvider";
import { MessageWorkspace } from "@/features/file-preview/components/WorkspaceFileOpener";
import { RichText } from "./RichText";
import { isBlankUserMessage, redundantOfferBodyIds } from "../lib/chat-message-hygiene";
import { replyPresentation } from "../lib/reply-presentation";
import type { ChatMessage, ArtifactLinkContext } from "../types";
import { useT } from "@/shared/i18n";

type ReadingPosition =
  | { kind: "latest" }
  | { kind: "history"; top: number; messageId?: string; offset: number };

const readingPositions = new Map<string, ReadingPosition>();
const NEAR_BOTTOM = 32;

function readPosition(viewport: HTMLElement, content: HTMLElement): ReadingPosition {
  const top = viewport.scrollTop;
  if (viewport.scrollHeight - viewport.clientHeight - top <= NEAR_BOTTOM) return { kind: "latest" };
  // Read the first visible message in logarithmic time, even in long sessions.
  const edge = viewport.getBoundingClientRect().top;
  let from = 0;
  let to = content.children.length;
  while (from < to) {
    const middle = Math.floor((from + to) / 2);
    if (content.children[middle].getBoundingClientRect().bottom <= edge) from = middle + 1;
    else to = middle;
  }
  const anchor = content.children[from] as HTMLElement | undefined;
  return {
    kind: "history",
    top,
    messageId: anchor?.dataset.chatMessageId,
    offset: anchor ? anchor.getBoundingClientRect().top - edge : 0,
  };
}

function rememberPosition(key: string, position: ReadingPosition) {
  readingPositions.delete(key);
  readingPositions.set(key, position);
  if (readingPositions.size > 60) readingPositions.delete(readingPositions.keys().next().value!);
}

function AssistantReply({ text, ...props }: React.ComponentProps<typeof RichText>) {
  const t = useT();
  const reply = useMemo(() => replyPresentation(text), [text]);
  return (
    <>
      <RichText text={reply.body} {...props} />
      {(reply.links || reply.notes) && (
        <div className="chat-reply-files">
          {reply.links && <RichText text={reply.links} />}
          {reply.notes && <RichText text={reply.notes} />}
          {reply.more.length > 0 && (
            <details>
              <summary>{t({ zh: "其他文件（{count}）", en: "Other files ({count})" },
                { count: reply.more.length })}</summary>
              <RichText text={reply.more.join("\n")} />
            </details>
          )}
        </div>
      )}
    </>
  );
}

export interface ChatHistory {
  loading: boolean;
  failed: boolean;
  load: () => Promise<void>;
}

export function ChatMessages({
  history,
  sessionKey,
  messages,
  artifacts,
  onArtifactClick,
  onConceptClick,
  renderMessageAction,
  renderMessageAccessory,
  bodyOwnedByAccessory,
  children,
}: {
  history?: ChatHistory;
  sessionKey: string;
  messages: ChatMessage[];
  onConceptClick?: (conceptId: string) => void;
  renderMessageAction?: (message: ChatMessage) => React.ReactNode;
  renderMessageAccessory?: (message: ChatMessage) => React.ReactNode;
  /**
   * 这条消息的正文由它的 accessory 负责画。
   *
   * 唯一的用处是待答提问：run 停下来问人时，问句被原样写成一条 assistant
   * 消息，而能点的那张卡片画的是同一句话。从前用**文案一字不差**把消息整条
   * 藏掉（`pause-echo.ts`，已删）—— 拿文案当身份，正是决策卡无限重现那次
   * 事故的引擎。现在按呈递 id 判定，而且不是"藏掉"：卡片就长在这条消息的
   * 位置上，时间顺序因此天然是对的。
   */
  bodyOwnedByAccessory?: (message: ChatMessage) => boolean;
  children?: React.ReactNode;
} & ArtifactLinkContext) {
  const t = useT();
  const { settings: interfaceSettings } = useInterfaceSettings();
  const messagesRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const prepend = useRef<{ anchor: HTMLElement; viewportTop: number; firstId?: string } | null>(null);
  // Preserve the message under the reader's eyes even if the browser already
  // applied some scroll anchoring of its own while the older page mounted.
  useLayoutEffect(() => {
    const saved = prepend.current;
    const viewport = messagesRef.current;
    if (!saved || !viewport || messages[0]?.id === saved.firstId) return;
    if (saved.anchor.isConnected) {
      viewport.scrollTop += saved.anchor.getBoundingClientRect().top - saved.viewportTop;
    }
    prepend.current = null;
  }, [messages]);
  const [showJump, setShowJump] = useState(false);
  const followActiveRun = interfaceSettings.follow_active_run;
  const redundantOfferIds = useMemo(() => redundantOfferBodyIds(messages), [messages]);
  useLayoutEffect(() => {
    const viewport = messagesRef.current;
    const content = contentRef.current;
    if (!viewport || !content) return;

    let saved: ReadingPosition = readingPositions.get(sessionKey) ?? { kind: "latest" };
    let restoring = true;
    // A scroll event for our own write can arrive after the next render has
    // added more activity. Such an event isn't a reader scrolling
    // up. Keep following until the actual scroll position changes.
    let followedTop: number | undefined;
    const setAnchoring = () => {
      // The browser otherwise shifts scrollTop when earlier activity rows
      // hydrate, before ResizeObserver can anchor the new bottom.
      viewport.style.overflowAnchor = saved.kind === "latest" && followActiveRun ? "none" : "";
    };
    setAnchoring();
    const update = () => {
      if (restoring && saved.kind === "history") {
        const { messageId, offset, top: savedTop } = saved;
        const anchor = messageId ? Array.from(content.children).find(
          (element) => (element as HTMLElement).dataset.chatMessageId === messageId,
        ) : undefined;
        const edge = viewport.getBoundingClientRect().top;
        const top = anchor
          ? viewport.scrollTop + anchor.getBoundingClientRect().top - edge - offset
          : savedTop;
        // History and the run's activity records are loaded independently.
        // Wait for enough content to restore the recorded position.
        if (top > viewport.scrollHeight - viewport.clientHeight) return;
        viewport.scrollTop = Math.max(0, top);
      } else if (saved.kind === "latest" && (restoring || followActiveRun)) {
        viewport.scrollTop = viewport.scrollHeight;
        followedTop = viewport.scrollTop;
      }
      restoring = false;
      setShowJump(viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop > NEAR_BOTTOM);
    };
    const onScroll = () => {
      if (saved.kind === "latest" && followedTop !== undefined && viewport.scrollTop >= followedTop) return;
      followedTop = undefined;
      restoring = false;
      saved = readPosition(viewport, content);
      setAnchoring();
      rememberPosition(sessionKey, saved);
      setShowJump(saved.kind === "history");
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(content);
    observer.observe(viewport);
    viewport.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      observer.disconnect();
      viewport.style.overflowAnchor = "";
      viewport.removeEventListener("scroll", onScroll);
      rememberPosition(sessionKey, saved);
    };
  }, [sessionKey, followActiveRun]);

  return (
    <div className="chat-transcript-viewport">
      <div className="messages" ref={messagesRef}>
        <div className="chat-transcript-content" ref={contentRef}>
          {history && (
            <button
              type="button"
              className="chat-history-action"
              disabled={history.loading}
              onClick={() => {
                const anchor = contentRef.current?.querySelector<HTMLElement>("[data-chat-message-id]");
                if (anchor) prepend.current = {
                  anchor, viewportTop: anchor.getBoundingClientRect().top, firstId: messages[0]?.id,
                };
                void history.load();
              }}
            >
              {history.loading ? t({ zh: "正在加载更早的消息…", en: "Loading earlier messages…" })
                : history.failed ? t({ zh: "重试加载更早的消息", en: "Retry loading earlier messages" })
                  : t({ zh: "加载更早的消息", en: "Load earlier messages" })}
            </button>
          )}
          {messages.map((m) => {
            const accessory = renderMessageAccessory?.(m);
            const suppressBody = isBlankUserMessage(m) || redundantOfferIds.has(m.id);
            const bodyOwned = suppressBody || (Boolean(accessory) && Boolean(bodyOwnedByAccessory?.(m)));
            const systemRunOwnedByCanonicalActivity = m.role === "system" && Boolean(accessory);
            if (suppressBody && !accessory) return null;
            const richText = { artifacts, onArtifactClick, conceptAnnotations: m.conceptAnnotations, onConceptClick };
            return (
              <div
                key={m.id}
                data-chat-message-id={m.id}
                className={cn(
                  "message",
                  m.role,
                  m.id.startsWith("__scheduler_") && "system-status",
                )}
              >
                <MessageWorkspace runId={m.runId}>
                  {bodyOwned ? null : m.role === "system" && !systemRunOwnedByCanonicalActivity ? (
                    <div className="message-system-alert" role="alert">
                      <AlertCircle size={13} aria-hidden="true" />
                      <p>{m.text}</p>
                    </div>
                  ) : m.role !== "system" ? (
                    <>
                      <span>{m.role === "assistant" ? t({ zh: "助手", en: "Assistant" }) : t({ zh: "你", en: "You" })}</span>
                      <div className="message-body">
                        {/* 空 assistant 消息**不再**画三个跳动的点。
                            状态行（chat-transcript-status：Thinking / Analyzing tool
                            results / Waiting for your input…）本来就在正下方，说的是
                            同一件事而且说得更具体 —— 两个都在动，读者要先分辨它们是
                            不是同一件事（wangd 2026-08-19：「有两个表示他正在思考的
                            内容…这两个可以删去一个」）。留信息多的那个。 */}
                        {m.role === "assistant"
                          ? <AssistantReply text={m.text} {...richText} />
                          : <RichText text={m.text} {...richText} />}
                      </div>
                    </>
                  ) : null}
                  {m.role === "user" && renderMessageAction?.(m)}
                  {accessory && <div className="message-run-accessory">{accessory}</div>}
                  {m.role !== "user" && renderMessageAction?.(m)}
                </MessageWorkspace>
              </div>
            );
          })}
          {children}
        </div>
      </div>
      {showJump && (
        <button
          type="button"
          className="chat-jump-to-latest"
          onClick={() => {
            const viewport = messagesRef.current;
            if (viewport) viewport.scrollTop = viewport.scrollHeight;
          }}
        >
          <ArrowDown size={14} aria-hidden />
          {t({ zh: "跳到最新", en: "Jump to latest" })}
        </button>
      )}
    </div>
  );
}
