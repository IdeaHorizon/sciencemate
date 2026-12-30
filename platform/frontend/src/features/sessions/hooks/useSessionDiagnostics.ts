"use client";

import { useMutation, useMutationState } from "@tanstack/react-query";
import { useLanguage, useT } from "@/shared/i18n";
import { saveBlobAs } from "@/shared/save-file";
import { measure } from "@/features/feedback/metrics";
import { useQuickDownload } from "@/features/feedback/QuickDownload";
import { beginDiagnostics } from "../components/DiagnosticsProgress";
import { pushFailure, pushInfo, pushSuccess } from "@/stores/notification";
import { DiagnosticsError, fetchSessionDiagnostics } from "../api/session-repository";
import type { DiagnosticsScope } from "../lib/diagnostics";

/** The sidebar and session menu share progress, scope labels and privacy notices. */
export function useSessionDiagnostics(projectId: string, sessionId: string) {
  const t = useT();
  const lang = useLanguage();
  const quick = useQuickDownload(projectId, sessionId);
  const mutationKey = ["session-diagnostics", projectId, sessionId];
  const [pending] = useMutationState({
    filters: { mutationKey, status: "pending" },
    select: ({ state }) => state.variables as DiagnosticsScope,
  });
  const download = useMutation({
    mutationKey,
    retry: false,
    mutationFn: async (scope: DiagnosticsScope) => {
      const started = Date.now();
      const finish = measure(scope === "summary" ? "summary" : "diagnostics");
      const task = beginDiagnostics(scope, sessionId);
      try {
        const { blob, filename, requestId } = await fetchSessionDiagnostics(
          projectId, sessionId, lang, scope, task.signal, task.update,
        );
        task.signal.throwIfAborted();
        try {
          saveBlobAs(blob, filename);
        } catch {
          throw new DiagnosticsError(t({
            zh: "诊断包已生成，但无法启动保存。请检查下载设置。",
            en: "The archive is ready but the download could not start. Check download settings.",
          }), 0, "save_failed", requestId);
        }
        finish("ok");
        return { requestId, elapsed: Date.now() - started };
      } catch (error) {
        const failure = task.signal.aborted
          ? new DiagnosticsError(t({ zh: "已取消诊断导出", en: "Diagnostics export cancelled" }),
            0, "diagnostics_client_disconnected")
          : error;
        if (failure instanceof DiagnosticsError) failure.elapsed = Date.now() - started;
        if (!task.signal.aborted) finish(failure instanceof DiagnosticsError ? failure.code : "network");
        throw failure;
      } finally {
        task.close();
      }
    },
    onSuccess: (_, scope) => pushSuccess(scope === "summary" ? t({
      zh: "诊断摘要已开始下载，包含会话标识和近期运行状态，不含对话正文。",
      en: "Summary download started. It includes session IDs and run status, without conversation text.",
    }) : t({
      zh: "诊断包已开始下载。可能包含完整对话、工具输出和其他会话的日志，分享前请检查。",
      en: "Download started. Check conversations, tool output and possible logs from other sessions before sharing.",
    })),
    onError: (error) => {
      if (error instanceof DiagnosticsError && error.code === "diagnostics_client_disconnected") {
        pushInfo(error.message);
        return;
      }
      pushFailure(error.message, t({ zh: "诊断包下载失败", en: "Diagnostics download failed" }), {
        label: quick.label, onClick: quick.onSelect,
      });
    },
  });

  return [quick, ...(["summary", "detailed"] as const).map((scope) => ({
    scope,
    label: pending === scope ? t({ zh: "正在打包…", en: "Packing…" })
      : scope === "summary" ? t({ zh: "下载诊断摘要", en: "Diagnostics summary" })
        : t({ zh: "下载诊断包（含对话）", en: "Diagnostics with chat" }),
    title: scope === "summary"
      ? t({ zh: "包含版本、会话标识、近期运行和事件索引，不含对话或日志原文", en: "Download a diagnostics summary with version, IDs, runs and event headers, without conversation text or raw logs." })
      : t({ zh: "可能包含完整对话、工具输出和同时段的其他日志，分享前请检查", en: "May include full conversations, tool output and other logs from the same period. Check before sharing." }),
    disabled: Boolean(pending),
    onSelect: () => download.mutate(scope),
  }))];
}
