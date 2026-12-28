"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useLanguage, useT } from "@/shared/i18n";
import { useSettingsModal } from "@/stores/settings-modal";
import { pendingReview, reviewSessionHref } from "../sessions/lib/pending-review";
import { readRuntimeActivity } from "./runtime-activity";

export function RuntimeActivity({ id, onOpen }: { id: string; onOpen?: () => void }) {
  const t = useT();
  const language = useLanguage();
  const { data, isError } = useQuery({
    queryKey: ["remote-activity", id, language],
    queryFn: ({ signal }) => readRuntimeActivity(api, id, language, signal),
    retry: false, staleTime: 10_000, refetchInterval: 30_000,
  });
  if (isError) return <p role="alert">{t({
    zh: "无法读取当前任务，请检查连接。", en: "Could not read current tasks. Check the connection.",
  })}</p>;
  if (!data) return <p role="status">{t({ zh: "正在查看任务…", en: "Checking tasks…" })}</p>;
  return <div className="runtime-activity">
    {!!data.active.length && <ul>
      {data.active.map(({ project, session }) => {
        const { execution, projectId, id: sessionId } = session;
        const pause = pendingReview(session);
        const href = pause ? reviewSessionHref(session, pause)
          : `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}`;
        return <li key={sessionId}>
          <div>
            <strong>{session.title}</strong>
            <span>{project} · {execution.label}</span>
          </div>
          <Link href={href} prefetch={false} onNavigate={() => {
            onOpen?.();
            useSettingsModal.getState().closeSettings();
          }}>{pause ? t({ zh: "去处理", en: "Review" }) : t({ zh: "打开会话", en: "Open session" })}</Link>
        </li>;
      })}
    </ul>}
    {data.active.some(({ session }) => session.execution.canStop && !session.execution.stopping) && <p>{t({
      zh: "要停止任务，请打开会话，点输入框旁的方形「停止当前执行」按钮。",
      en: "To stop a task, open its session and select the square Stop button next to the message box.",
    })}</p>}
    {data.hasLostTurn && <p>{t({
      zh: "服务器有状态未确认的运行记录。旧版后端可能因此一直显示忙碌。",
      en: "Some runs have an unknown outcome. Older servers may stay busy because of these records.",
    })}</p>}
    {data.partial ? <p>{t({ zh: "部分项目的任务状态暂时无法读取。", en: "Some projects could not be checked." })}</p>
      : !data.active.length && !data.hasLostTurn && <p>{t({
        zh: "未查到活跃会话。服务器可能正在处理请求或排队消息，请稍后再检查。",
        en: "No active sessions found. The server may be processing a request or queued message. Check again shortly.",
      })}</p>}
  </div>;
}
