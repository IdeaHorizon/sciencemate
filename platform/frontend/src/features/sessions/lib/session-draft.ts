import type { Language } from "../../../shared/i18n/language.ts";
import {
  countLines, draftHasOrphanedPaste, insertAtSelection, isLongPaste, localPasteToken, pastedFileName, pastedFileReference,
} from "../../chat/lib/long-paste.ts";

export type DraftPaste = { file: File; token: string; lines: number };
export type SessionDraft = {
  text: string;
  pastes: DraftPaste[];
  /** The question visible when this reply was written. Never infer it on reload. */
  reviewId?: string;
  omitted?: boolean;
};

export function draftIssue(draft: SessionDraft, currentReviewId?: string) {
  if (draftHasOrphanedPaste(draft.text, draft.pastes.map(paste => paste.token))) return "orphaned";
  if (draft.omitted) return "omitted";
  if (draft.text.trim() && draft.reviewId !== currentReviewId) return "changed";
  return null;
}

export function createDraftPaste(text: string, seq: number, lang: Language): DraftPaste {
  const lines = countLines(text);
  return {
    token: localPasteToken(seq, lines, lang),
    file: new File([text], pastedFileName(new Date(), seq), { type: "text/plain" }),
    lines,
  };
}

/** Removing or replacing a reference also releases its local File. */
export function editDraft(draft: SessionDraft, text: string): SessionDraft {
  if (!text) return { text: "", pastes: [] };
  return { ...draft, text, pastes: draft.pastes.filter(item => text.includes(item.token)) };
}

export function insertDraftPaste(draft: SessionDraft, paste: DraftPaste, selection: { start: number; end: number }) {
  const text = insertAtSelection(draft.text, selection.start, selection.end, paste.token);
  return editDraft({ ...draft, text, pastes: [...draft.pastes, paste] }, text);
}

export function replaceDraftPaste(draft: SessionDraft, token: string, value = "") {
  return editDraft(draft, draft.text.split(token).join(value));
}

/** Publish only on explicit send. Replace each completed upload immediately so retry skips it. */
export async function prepareDraft(
  draft: SessionDraft,
  lang: Language,
  upload: (file: File) => Promise<{ path: string }>,
  onSaved: (token: string, reference: string) => void,
) {
  let text = draft.text;
  for (const paste of draft.pastes) {
    if (!text.includes(paste.token)) continue;
    const { path } = await upload(paste.file);
    const reference = pastedFileReference(path, paste.lines, lang);
    text = text.split(paste.token).join(reference);
    onSaved(paste.token, reference);
  }
  return text;
}

export function sessionDraftKey(userId: string | undefined, projectId: string, sessionId: string) {
  return userId ? "sciencemate:draft:v1:" + JSON.stringify([userId, projectId, sessionId]) : null;
}

// Never persist a File, local placeholder, selected action, or a send intent. A reload
// populates only the editor. Private browsing and full storage must not block editing.
export function saveSessionDraft(key: string, draft: SessionDraft) {
  try {
    const text = draft.pastes.reduce((value, item) => value.split(item.token).join(""), draft.text);
    const omitted = Boolean(draft.omitted || draft.pastes.length);
    if ((!text && !omitted) || isLongPaste(text)) {
      sessionStorage.removeItem(key);
      return;
    }
    sessionStorage.setItem(key, JSON.stringify({ text, omitted, reviewId: draft.reviewId }));
  } catch {
    // A stale earlier draft is misleading when a larger write failed.
    try { sessionStorage.removeItem(key); } catch { /* storage disabled */ }
  }
}

export function readSessionDraft(key: string) {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return;
    const value = JSON.parse(raw);
    if (typeof value?.text === "string" && !isLongPaste(value.text)) {
      return {
        text: value.text as string, omitted: value.omitted === true,
        ...(typeof value.reviewId === "string" ? { reviewId: value.reviewId as string } : {}),
      };
    }
  } catch { /* storage disabled or corrupt */ }
}
