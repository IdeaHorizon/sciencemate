"use client";

import { useEffect, useState } from "react";
import type { DragEvent, ReactNode } from "react";
import { ChatMessages } from "./ChatMessages";
import { ChatComposer } from "./ChatComposer";
import type { ChatMessage, ArtifactLinkContext } from "../types";
import type { ChatFailurePresentation } from "../lib/chat-error-presentation";
import { useT } from "@/shared/i18n";

function ChatFailure({ failure }: { failure: ChatFailurePresentation }) {
  return (
    <div className="chat-inline-error" role="alert">
      <strong>{failure.title}</strong>
      <span>{failure.message}</span>
      <small>{failure.recovery}</small>
    </div>
  );
}

/**
 * Full-height chat surface: messages + bottom-anchored composer. With no
 * messages yet, the greeting and a one-line description sit above the composer.
 */
export function ChatPage({
  sessionKey,
  messages,
  draft,
  setDraft,
  onSend,
  onQueue,
  stopIntent,
  draftBlocked,
  running,
  queueing,
  composerQueue,
  sending,
  artifacts,
  onArtifactClick,
  onConceptClick,
  greeting,
  emptyDescription,
  placeholder,
  children,
  error,
  composerContext,
  composerAttachments,
  uploadingFiles,
  composerDisabled,
  composerDisabledReason,
  renderMessageAction,
  renderMessageAccessory,
  bodyOwnedByAccessory,
  onStop,
  stopping,
  canInterject,
  onLongPaste,
  onDropFiles,
}: {
  sessionKey: string;
  messages: ChatMessage[];
  draft: string;
  setDraft: (v: string) => void;
  onSend: () => void;
  onQueue?: () => void;
  stopIntent?: boolean;
  draftBlocked?: boolean;
  running: boolean;
  queueing: boolean;
  composerQueue?: ReactNode;
  sending?: boolean;
  onConceptClick?: (conceptId: string) => void;
  greeting: string;
  emptyDescription?: string;
  placeholder: string;
  children?: React.ReactNode;
  error?: ChatFailurePresentation | null;
  composerContext?: React.ReactNode;
  composerAttachments?: ReactNode;
  uploadingFiles?: boolean;
  composerDisabled?: boolean;
  composerDisabledReason?: string;
  renderMessageAction?: (message: ChatMessage) => React.ReactNode;
  renderMessageAccessory?: (message: ChatMessage) => React.ReactNode;
  /** 这条消息的正文由它的 accessory 负责画 —— 别再画第二遍。 */
  bodyOwnedByAccessory?: (message: ChatMessage) => boolean;
  onStop?: () => void;
  stopping?: boolean;
  canInterject?: boolean;
  onLongPaste?: (text: string, selection: { start: number; end: number }) => void;
  onDropFiles?: (files: File[]) => void;
} & ArtifactLinkContext) {
  const t = useT();
  // Avoid hydration mismatch when checking emptiness
  const [mounted, setMounted] = useState(false);
  const [draggingFiles, setDraggingFiles] = useState(false);
  useEffect(() => {
    setMounted(true);
  }, []);

  const realMessages = messages.filter((m) => m.id !== "welcome");
  const isEmpty = mounted && realMessages.length === 0;

  const handleDragOver = (event: DragEvent<HTMLDivElement>) => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = onDropFiles ? "copy" : "none";
    setDraggingFiles(Boolean(onDropFiles));
  };

  const handleDragLeave = (event: DragEvent<HTMLDivElement>) => {
    const next = event.relatedTarget;
    if (next instanceof Node && event.currentTarget.contains(next)) return;
    setDraggingFiles(false);
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    setDraggingFiles(false);
    const files = Array.from(event.dataTransfer.files);
    if (files.length === 0) return;
    event.preventDefault();
    onDropFiles?.(files);
  };

  return (
    <div
      className={`chat-area${draggingFiles && onDropFiles ? " is-dragging-files" : ""}`}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      <ChatMessages
        key={sessionKey}
        sessionKey={sessionKey}
        messages={realMessages}
        artifacts={artifacts}
        onArtifactClick={onArtifactClick}
        onConceptClick={onConceptClick}
        renderMessageAction={renderMessageAction}
        renderMessageAccessory={renderMessageAccessory}
        bodyOwnedByAccessory={bodyOwnedByAccessory}
      >
        {isEmpty && (
          <div className="chat-session-empty-copy">
            <h2>{greeting}</h2>
            <p>{emptyDescription ?? t({ zh: "发送第一条消息，开始这个会话。", en: "Send your first message to start this session." })}</p>
          </div>
        )}
        {children}
      </ChatMessages>
      <div className="composer-wrapper">
        {error && <ChatFailure failure={error} />}
        {composerQueue}
        <ChatComposer
          draft={draft}
          setDraft={setDraft}
          onSend={onSend}
          onQueue={onQueue}
          stopIntent={stopIntent}
          draftBlocked={draftBlocked}
          running={running}
          queueing={queueing}
          sending={sending}
          placeholder={placeholder}
          disabled={composerDisabled}
          context={composerContext}
          attachments={composerAttachments}
          uploadingFiles={uploadingFiles}
          disabledReason={composerDisabledReason}
          onStop={onStop}
          stopping={stopping}
          canInterject={canInterject}
          onLongPaste={onLongPaste}
        />
      </div>
    </div>
  );
}
