"use client";

import { useEffect, useState } from "react";
import type { DragEvent, ReactNode } from "react";
import { ChatMessages, type ChatHistory } from "./ChatMessages";
import type { ChatMessage, ArtifactLinkContext } from "../types";
import type { ChatFailurePresentation } from "../lib/chat-error-presentation";
import { BrandIcon } from "@/shared/BrandIcon";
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
  history,
  sessionKey,
  messages,
  composer,
  artifacts,
  onArtifactClick,
  onConceptClick,
  greeting,
  emptyDescription,
  children,
  error,
  renderMessageAction,
  renderMessageAccessory,
  bodyOwnedByAccessory,
  onDropFiles,
}: {
  history?: ChatHistory;
  sessionKey: string;
  messages: ChatMessage[];
  composer: ReactNode;
  onConceptClick?: (conceptId: string) => void;
  greeting: string;
  emptyDescription?: string;
  children?: React.ReactNode;
  error?: ChatFailurePresentation | null;
  renderMessageAction?: (message: ChatMessage) => React.ReactNode;
  renderMessageAccessory?: (message: ChatMessage) => React.ReactNode;
  /** 这条消息的正文由它的 accessory 负责画 —— 别再画第二遍。 */
  bodyOwnedByAccessory?: (message: ChatMessage) => boolean;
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
  const isEmpty = mounted && realMessages.length === 0 && !history;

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
        history={history}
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
            <BrandIcon size={34} />
            <h2>{greeting}</h2>
            <p>{emptyDescription ?? t({ zh: "发送第一条消息，开始这个会话。", en: "Send your first message to start this session." })}</p>
          </div>
        )}
        {children}
      </ChatMessages>
      <div className="composer-wrapper">
        {error && <ChatFailure failure={error} />}
        {composer}
      </div>
    </div>
  );
}
