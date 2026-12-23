"use client";

import { useRef, useState } from "react";
import { create } from "zustand";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { qk } from "@/lib/query/keys";
import { PRODUCT_NAME } from "@/shared/brand";
import { saveBlobAs } from "@/shared/save-file";
import { useT } from "@/shared/i18n";
import type { MessageWindow } from "../sessions/lib/message-window";
import type { ResearchSession } from "../sessions/types";
import { quickReport, type ExportAttempt } from "./quick-report";
import { canonicalRunEventRegistry } from "../execution/lib/run-event-registry";
import type { EventReadFailure } from "../execution/lib/run-event-recovery";
import type { ExecutionEvent } from "../execution/lib/execution-event";

type Document = { text: string; name: string };
const useReport = create<{ file?: Document }>(() => ({}));

function snapshot(cache: QueryClient, project?: string, session?: string, version?: string | null) {
  const now = Date.now();
  const attempts: ExportAttempt[] = [];
  const mutations = cache.getMutationCache().findAll({
    mutationKey: project && session ? ["session-diagnostics", project, session] : ["session-diagnostics"],
  });
  for (const { state } of mutations.slice(-6)) {
    if (state.variables !== "summary" && state.variables !== "detailed") continue;
    if (state.status === "idle") continue;
    const failure = state.error as { status?: number; requestId?: string; code?: string; elapsed?: number } | null;
    const success = state.data as { elapsed?: number; requestId?: string } | undefined;
    attempts.push({
      scope: state.variables, started: state.submittedAt, status: state.status, http: failure?.status,
      requestId: failure?.requestId ?? success?.requestId, code: failure?.code,
      elapsed: failure?.elapsed ?? success?.elapsed ?? Math.max(0, now - state.submittedAt),
    });
  }
  const detail = project && session ? cache.getQueryData<ResearchSession>(qk.session(project, session)) : undefined;
  const runId = detail?.execution?.runId;
  const events = session && runId ? cache.getQueryState<ExecutionEvent[]>(qk.runEvents(session, runId)) : undefined;
  const stream = session && runId ? canonicalRunEventRegistry.snapshot(`${session}:${runId}`) : undefined;
  const report = quickReport({
    project, session, attempts, build: process.env.SCIENCEMATE_BUILD_VERSION,
    agent: navigator.userAgent, online: navigator.onLine,
    version: version || cache.getQueryData<{ version?: string }>(qk.installedVersion())?.version,
    detail,
    reader: session && runId && (events || stream) ? {
      runId, history: events?.status, stream: stream?.phase,
      cursor: events?.data?.at(-1)?.sequence, updated: events?.dataUpdatedAt,
      failures: [cache.getQueryData<EventReadFailure>(qk.runEventFailure(session, runId)),
        stream?.lastStreamFailure, stream?.lastBackfillFailure],
    } : undefined,
    messages: project && session ? cache.getQueryData<MessageWindow>(qk.sessionMessages(project, session))?.items : undefined,
  });
  return { text: JSON.stringify(report, null, 2), name: PRODUCT_NAME + "-diagnostics-" + report.report_id.slice(0, 12) + ".json" };
}

function download(file: Document) {
  saveBlobAs(new Blob([file.text], { type: "application/json" }), file.name);
}

// Trigger synchronously in the click handler, including when the backend is gone.
// Keep a selectable copy because a WebView can silently cancel the OS save dialog.
export function useQuickDownload(project?: string, session?: string, version?: string | null) {
  const cache = useQueryClient();
  const t = useT();
  return {
    scope: "local" as const, disabled: false,
    label: t({ zh: "一键下载诊断报告", en: "Download quick diagnostics" }),
    title: t({ zh: "在本机生成，含版本、状态和可用的标识，不含对话正文或原始日志。后端无响应时仍可用。",
      en: "Generated locally with version, status and available IDs. Works without the backend. No chat text or raw logs." }),
    onSelect: () => {
      const file = snapshot(cache, project, session, version);
      useReport.setState({ file });
      try { download(file); } catch { /* selectable copy remains open */ }
    },
  };
}

export function QuickDownloadHost() {
  const file = useReport(state => state.file);
  return file ? <Receipt file={file} /> : null;
}

function Receipt({ file }: { file: Document }) {
  const t = useT();
  const preview = useRef<HTMLTextAreaElement>(null);
  const [notice, setNotice] = useState("");
  function select() {
    preview.current?.focus();
    preview.current?.select();
    setNotice(t({ zh: "请按 Ctrl+C 或 ⌘C 复制。", en: "Press Ctrl+C or ⌘C to copy." }));
  }
  async function copy() {
    try {
      await navigator.clipboard.writeText(file.text);
      setNotice(t({ zh: "报告已复制。", en: "Report copied." }));
    } catch { select(); }
  }
  return <dialog className="feedback-dialog" aria-labelledby="quick-title" ref={el => { if (el && !el.open) el.showModal(); }}
    onClose={() => useReport.setState({ file: undefined })}>
    <h2 id="quick-title">{t({ zh: "诊断报告已在本机生成", en: "Local report ready" })}</h2>
    <p>{t({ zh: "请检查下载目录中的 {name}。若未保存，可重新下载或复制下方内容。", en: "Check Downloads for {name}. If missing, retry or copy the contents below." }, { name: file.name })}</p>
    <p>{t({ zh: "仅包含当前窗口可用的版本、状态和标识。分享前请检查，报告不会自动上传。", en: "Only available version, status and IDs from this window. Review before sharing. Nothing is uploaded." })}</p>
    <textarea readOnly ref={preview} aria-label={t({ zh: "诊断报告", en: "Diagnostics report" })} rows={13} value={file.text} spellCheck={false} />
    <p role="status">{notice}</p>
    <div className="feedback-buttons">
      <button type="button" className="settings-secondary-action" onClick={e => e.currentTarget.closest("dialog")?.close()}>{t({ zh: "关闭", en: "Close" })}</button>
      <button type="button" className="settings-secondary-action" onClick={() => void copy()}>{t({ zh: "复制报告", en: "Copy report" })}</button>
      <button type="button" className="settings-primary-action" onClick={() => { try { download(file); } catch { select(); } }}>{t({ zh: "重新下载", en: "Download again" })}</button>
    </div>
  </dialog>;
}

export function DiagnosticsDownloads({ version }: { version?: string | null }) {
  const quick = useQuickDownload(undefined, undefined, version);
  const t = useT();
  const [error, setError] = useState(false);
  function saveTool() {
    try {
      const data = Uint8Array.from(atob(process.env.SCIENCEMATE_RESCUE_PAGE ?? ""), c => c.charCodeAt(0));
      if (!data.length) throw Error();
      saveBlobAs(new Blob([data], { type: "text/html;charset=utf-8" }), PRODUCT_NAME + "-Diagnostics.html");
      setError(false);
    } catch { setError(true); }
  }
  return <div className="settings-row-group">
    <div className="settings-row">
      <span><strong>{t({ zh: "快速诊断", en: "Quick diagnostics" })}</strong><small>{quick.title}</small></span>
      <button type="button" className="settings-primary-action" onClick={quick.onSelect}>{quick.label}</button>
    </div>
    <div className="settings-row">
      <span><strong>{t({ zh: "备用诊断工具", en: "Standalone tool" })}</strong>
        <small>{t({ zh: "保存后可双击打开，也可发给打不开软件的同事。", en: "Save and open later, or share with a colleague whose app won't start." })}</small>
        {error && <small role="alert">{t({ zh: "无法启动下载，请检查下载权限。", en: "Check your download permissions." })}</small>}</span>
      <button type="button" className="settings-secondary-action" onClick={saveTool}>{t({ zh: "下载诊断工具", en: "Download tool" })}</button>
    </div>
  </div>;
}
