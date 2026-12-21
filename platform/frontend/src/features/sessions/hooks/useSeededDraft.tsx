"use client";

import { useEffect, useRef, useState, type SetStateAction } from "react";
import { createStore, useStore } from "zustand";
import { X } from "lucide-react";
import { useLanguage, useT } from "@/shared/i18n";
import { formatBytes } from "@/shared/format/numbers";
import { pushError } from "@/stores/notification";
import {
  createDraftPaste, draftIssue, editDraft, insertDraftPaste, prepareDraft, readSessionDraft,
  replaceDraftPaste, saveSessionDraft, type SessionDraft,
} from "../lib/session-draft";

type Editor = SessionDraft & { scope: string | null };
const empty: SessionDraft = { text: "", pastes: [] };

export function useSeededDraft({
  scope, seed, reviewId, maxBytes, upload,
}: {
  scope: string | null;
  seed: string | null;
  reviewId?: string;
  maxBytes?: number | null;
  upload: (file: File) => Promise<{ path: string }>;
}) {
  const lang = useLanguage();
  const t = useT();
  // Per mounted workspace, never a global store. Sending, withdrawals and
  // receipts can edit the draft without subscribing the transcript to typing.
  const [editor] = useState(() => createStore<Editor>(() => ({ scope: null, text: seed ?? "", pastes: [] })));
  const [preparingDraft, setPreparingDraft] = useState(false);
  const pasteSeq = useRef(0);
  const sending = useRef(false);
  const live = useRef<string | null | undefined>(undefined);
  const hydrated = useRef<string | null | undefined>(undefined);

  useEffect(() => {
    live.current = scope;
    return () => { live.current = undefined; };
  }, [scope]);

  // Both hydration and persistence are scoped. Never briefly show, upload or
  // persist the previous user's input while a new account is being loaded.
  useEffect(() => {
    if (hydrated.current === scope) return;
    hydrated.current = scope;
    const saved = scope ? readSessionDraft(scope) : undefined;
    editor.setState({ scope, text: seed ?? "", pastes: [], ...saved }, true);
  }, [editor, scope, seed]);

  useEffect(() => {
    if (!scope) return;
    const save = (current: Editor) => {
      if (current.scope === scope) saveSessionDraft(scope, current);
    };
    save(editor.getState());
    return editor.subscribe(save);
  }, [editor, scope]);

  const update = (edit: (previous: SessionDraft) => SessionDraft) => {
    editor.setState(previous => previous.scope === scope ? { ...edit(previous), scope } : previous, true);
  };
  const setDraft = (value: SetStateAction<string>) => {
    update(previous => {
      const text = typeof value === "function" ? value(previous.text) : value;
      const next = editDraft(previous, text);
      // Hydration, a URL seed and a whitespace edit cannot approve a later request.
      if (!text.trim() || text.trim() === previous.text.trim()) return next;
      if (typeof value === "function" && previous.text.trim()) return next;
      return { ...next, reviewId };
    });
  };
  const pasteAsFile = (text: string, selection: { start: number; end: number }) => {
    const paste = createDraftPaste(text, ++pasteSeq.current, lang);
    if (maxBytes && paste.file.size > maxBytes) {
      pushError(t({
        zh: "粘贴的文本大小为 {size}，超过单个文件上限 {limit}，未能粘贴。",
        en: "The pasted text is {size}, above the {limit} file limit. It was not pasted.",
      }, { size: formatBytes(paste.file.size), limit: formatBytes(maxBytes) }));
      return;
    }
    update(previous => ({
      ...insertDraftPaste(previous, paste, selection),
      reviewId: previous.text.trim() ? previous.reviewId : reviewId,
      omitted: false,
    }));
  };

  const prepare = async (draft: SessionDraft, submit: (text: string) => Promise<boolean>) => {
    // A second keypress can precede React committing the disabled state.
    if (sending.current || live.current !== scope || draftIssue(draft, reviewId)) return;
    sending.current = true;
    if (draft.pastes.length) setPreparingDraft(true);
    try {
      const text = await prepareDraft(draft, lang, file => {
        if (live.current !== scope) throw new Error(t({ zh: "会话已切换，请回到原会话重试。", en: "The session changed. Return to the original session to retry." }));
        return upload(file);
      }, (token, reference) => update(previous => replaceDraftPaste(previous, token, reference)));
      if (live.current === scope && await submit(text)) {
        update(previous => previous.text === text ? empty : previous);
      }
    } catch (error) {
      if (live.current === scope) pushError(t({
        zh: "未能发送，草稿已保留。{why}",
        en: "Could not send. Your draft was kept. {why}",
      }, { why: error instanceof Error ? error.message : String(error) }));
    } finally {
      sending.current = false;
      setPreparingDraft(false);
    }
  };

  return { editor, scope, reviewId, setDraft, update, pasteAsFile, preparingDraft, prepare };
}

// Only the input and a visible question need the text.
export function useDraftEditor(source: ReturnType<typeof useSeededDraft>) {
  const { editor, scope, reviewId, setDraft, update, pasteAsFile, preparingDraft, prepare } = source;
  const t = useT();
  const draft = useStore(editor, current => current.scope === scope ? current : empty);
  const issue = draftIssue(draft, reviewId);
  const withPreparedDraft = (submit: (text: string) => Promise<boolean>) => prepare(draft, submit);

  const draftPasteAttachments = draft.pastes.length > 0 && (
    <ul aria-label={t({ zh: "暂存的长文本", en: "Local text attachments" })}>
      {draft.pastes.map(paste => (
        <li key={paste.token}>
          <button type="button" disabled={preparingDraft}
            aria-label={t({ zh: "移除{token}", en: "Remove {token}" }, { token: paste.token })}
            onClick={() => update(previous => replaceDraftPaste(previous, paste.token))}>
            <span>{paste.token} · {preparingDraft
              ? t({ zh: "正在上传", en: "Uploading" })
              : t({ zh: "仅本页暂存，发送时上传", en: "Only on this page until sent" })}</span>
            <X size={13} aria-hidden="true" />
          </button>
        </li>
      ))}
    </ul>
  );

  const draftWarning = issue && (
    <div className="composer-intent draft-warning" role="alert">
      {issue === "changed" ? t({
        zh: "草稿与当前问题不匹配。请核对并修改后再发送，或清空草稿重新选择。",
        en: "This draft belongs to a different context. Check and edit it before sending, or clear it to choose again.",
      }) : issue === "orphaned" ? t({
        zh: "暂存标记对应的长文本已移除。请删除标记，再重新粘贴原文。",
        en: "This local paste is missing. Remove the marker and paste the original text again.",
      }) : <>
        {t({
          zh: "刷新后长文本未保留，请重新粘贴。",
          en: "Long text was not retained on reload. Paste it again.",
        })}
        <button type="button" onClick={() => update(previous => ({ ...previous, omitted: false }))}>
          {draft.text.trim()
            ? t({ zh: "只保留现有文字", en: "Keep only the remaining text" })
            : t({ zh: "放弃这份长文本", en: "Discard this paste" })}
        </button>
      </>}
    </div>
  );
  return { draft: draft.text, setDraft, pasteAsFile, preparingDraft, withPreparedDraft, draftPasteAttachments, draftWarning };
}
