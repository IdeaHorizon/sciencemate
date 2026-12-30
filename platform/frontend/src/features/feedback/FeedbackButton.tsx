"use client";

import { useEffect, useRef, useState } from "react";
import { create } from "zustand";
import { useQueryClient } from "@tanstack/react-query";
import { MessageSquareWarning } from "lucide-react";
import { qk } from "@/lib/query/keys";
import { PRODUCT_NAME } from "@/shared/brand";
import { useT } from "@/shared/i18n";
import { saveBlobAs } from "@/shared/save-file";
import { feedbackReport, newId, type FeedbackTarget } from "./report";
import "./feedback.css";

type FeedbackContext = { target?: FeedbackTarget; version?: string | null };
const useDraft = create<{ context?: FeedbackContext }>(() => ({}));

export function openFeedback(context: FeedbackContext) {
  useDraft.setState({ context });
}

export function FeedbackHost() {
  const context = useDraft(state => state.context);
  return context ? <FeedbackDialog {...context} close={() => useDraft.setState({ context: undefined })} /> : null;
}

export function FeedbackButton({ target, version, compact }: FeedbackContext & { compact?: boolean }) {
  const t = useT();
  const label = t({ zh: "反馈问题", en: "Report a problem" });
  return <button type="button" className="feedback-action" aria-haspopup="dialog"
    aria-label={compact ? label : undefined} title={compact ? label : undefined}
    onClick={() => openFeedback({ target, version })}>
    <MessageSquareWarning size={13} aria-hidden />
    {!compact && label}
  </button>;
}

function FeedbackDialog({ target, close, version }: FeedbackContext & { close: () => void }) {
  const t = useT();
  const dialog = useRef<HTMLDialogElement>(null);
  const preview = useRef<HTMLTextAreaElement>(null);
  const cache = useQueryClient();
  // No call to the backend, even when the version query never succeeded.
  const [meta] = useState(() => ({
    created: new Date(), reportId: newId(), agent: navigator.userAgent,
    version: version ?? cache.getQueryData<{ version?: string | null }>(qk.installedVersion())?.version,
  }));
  const [description, setDescription] = useState("");
  const [expected, setExpected] = useState("");
  const [consent, setConsent] = useState(false);
  const [when, setWhen] = useState(() => new Date(meta.created.getTime() - meta.created.getTimezoneOffset() * 60000).toISOString().slice(0, 16));
  const [receipt, setReceipt] = useState("");
  const text = JSON.stringify(feedbackReport(target, meta.version, { ...meta, when, description, expected, consent }), null, 2);
  useEffect(() => {
    dialog.current?.showModal();
  }, []);

  function save() {
    try {
      saveBlobAs(new Blob([text], { type: "application/json" }), PRODUCT_NAME + "-" + meta.reportId.slice(0, 12) + ".json");
      setReceipt(t({ zh: "已请求保存，请将文件发到工作群。", en: "Download requested. Send the file in your work chat." }));
    } catch {
      setReceipt(t({ zh: "无法下载，请复制报告。", en: "Download unavailable. Please copy the report." }));
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setReceipt(t({ zh: "已复制，请粘贴到工作群。", en: "Copied. Paste it in your work chat." }));
    } catch {
      preview.current?.focus();
      preview.current?.select();
      setReceipt(t({ zh: "请按 Ctrl+C 或 ⌘C 复制。", en: "Press Ctrl+C or ⌘C to copy." }));
    }
  }

  return <dialog ref={dialog} className="feedback-dialog" onClose={close} aria-labelledby="feedback-title"
    onInput={() => setReceipt("")}>
    <h2 id="feedback-title">{target?.kind === "message"
      ? t({ zh: "反馈这条消息", en: "Report this message" })
      : target?.kind === "artifact" ? t({ zh: "反馈这份成果", en: "Report this output" })
        : target?.kind === "login" ? t({ zh: "反馈登录问题", en: "Report a sign-in problem" })
          : target?.kind === "diagnostics" ? t({ zh: "反馈诊断包下载失败", en: "Report a failed diagnostics download" })
            : t({ zh: "反馈问题", en: "Report a problem" })}</h2>
    <p>{t({ zh: "只附上可用的标识和时间，不含对话或文件正文。请勿填写密钥、隐私或研究内容。", en: "Includes available IDs and times, without chat or file contents. Keep secrets, personal data and research out of your notes." })}</p>
    <label>{t({ zh: "做了什么？遇到了什么问题？", en: "What did you do and what happened?" })}
      <textarea rows={3} maxLength={800} value={description} onChange={e => setDescription(e.target.value)} /></label>
    <label>{t({ zh: "期望结果（可选）", en: "Expected outcome (optional)" })}
      <textarea rows={2} maxLength={400} value={expected} onChange={e => setExpected(e.target.value)} /></label>
    <label>{t({ zh: "发生时间（本地）", en: "Local time of the problem" })}
      <input type="datetime-local" value={when} onChange={e => setWhen(e.target.value)} /></label>
    <label><input type="checkbox" checked={consent} onChange={e => setConsent(e.target.checked)} />
      {t({ zh: "允许团队按版本、系统和故障类型统计本次反馈", en: "Allow the team to count this report by version, OS and problem type" })}</label>
    <label>{t({ zh: "完整报告预览", en: "Full report preview" })}
      <textarea readOnly ref={preview} rows={6} spellCheck={false} value={text} /></label>
    <p role="status">{receipt || t({ zh: "请检查并将报告发到工作群。不会自动发送。", en: "Review and share in your work chat. Nothing is sent automatically." })}</p>
    <div className="feedback-buttons">
      <button type="button" className="settings-secondary-action" onClick={() => dialog.current?.close()}>{t({ zh: "关闭", en: "Close" })}</button>
      <button type="button" className="settings-secondary-action" onClick={() => void copy()}>{t({ zh: "复制报告", en: "Copy report" })}</button>
      <button type="button" className="settings-primary-action" onClick={save}>{t({ zh: "保存报告", en: "Save report" })}</button>
    </div>
  </dialog>;
}
