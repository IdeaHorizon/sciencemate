"use client";

import { Suspense, useEffect, useRef } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Server } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { availabilityPollInterval, type RemoteAvailability } from "@/lib/remote-runtime";
import { Button } from "@/shared/ui";
import { useSettingsModal } from "@/stores/settings-modal";
import { useLanguage, useT } from "@/shared/i18n";
import { RemoteRuntimeUpdate, useRemoteRuntime } from "@/features/update/RemoteRuntimeUpdate";

function SessionRuntimeUpdate({ serverId }: { serverId: string }) {
  const query = useSearchParams();
  const settingsOpen = useSettingsModal(state => state.open);
  const demo = query.get("mode") === "demo" || process.env.NEXT_PUBLIC_SESSION_MODE === "demo";
  const runtime = useRemoteRuntime(demo || settingsOpen || query.get("view") === "execution" ? "" : serverId);
  return <RemoteRuntimeUpdate runtime={runtime} surface="session" />;
}

export function RemoteConnectionStatus({ projectId, serverId, name, sessionId, updating }: {
  projectId: string; serverId: string; name: string; sessionId: string; updating: boolean;
}) {
  const t = useT();
  const language = useLanguage();
  const cache = useQueryClient();
  const previous = useRef<RemoteAvailability["state"] | "checking" | "updating">("checking");
  const lastSuccess = useRef<string | null>(null);
  const connection = useQuery({
    queryKey: qk.remoteAvailability(serverId),
    queryFn: () => api.remoteServerAvailability(serverId),
    enabled: !updating,
    staleTime: 0,
    retry: false,
    refetchInterval: (query) => query.state.error ? 15_000
      : availabilityPollInterval(query.state.data?.state),
  });
  const state = updating ? "updating" : connection.isError ? "unavailable" : connection.data?.state ?? "checking";

  useEffect(() => {
    if (state === "online") {
      lastSuccess.current = connection.data?.checked_at ?? null;
      if (previous.current !== "online" && previous.current !== "checking") {
        // Resume reads, never replay a submit/stop command after a network failure.
        void cache.invalidateQueries({ queryKey: qk.project(projectId) });
        void cache.invalidateQueries({ queryKey: qk.sessionsPrefix(projectId) });
        if (sessionId) void cache.invalidateQueries({ queryKey: qk.sessionRunsPrefix(sessionId) });
        void cache.invalidateQueries({ queryKey: qk.projectModelBackends(projectId) });
        void cache.invalidateQueries({ queryKey: qk.projects() });
      }
    }
    previous.current = state;
  }, [state, connection.data, cache, projectId, sessionId]);

  const unavailable = state !== "online" && state !== "checking" && state !== "updating";
  const label = state === "online" ? t({ zh: "API 已连接", en: "API connected" })
    : state === "updating" ? t({ zh: "后端更新中", en: "Updating server" })
    : state === "checking" ? t({ zh: "正在检查 API 连接…", en: "Checking API connection…" })
    : state === "disconnected" ? t({ zh: "连接已手动断开，任务状态待确认", en: "Manually disconnected; task status unconfirmed" })
    : state === "authentication_required" ? t({ zh: "连接需要重新认证，任务状态待确认", en: "Sign in again to confirm task status" })
    : state === "verification_required" ? t({ zh: "请核对服务器身份，任务状态待确认", en: "Verify the server identity to confirm task status" })
    : state === "incompatible" ? t({ zh: "请更新远程后端，任务状态待确认", en: "Update the remote runtime to confirm task status" })
    : t({ zh: "API 暂时不可用，任务状态待确认", en: "API temporarily unavailable; task status unconfirmed" });

  return <div className={`project-runtime-status${unavailable ? " is-unavailable" : ""}`}
    data-connection-state={state}>
    <Server size={13} />
    <span>{t({ zh: "运行位置：{name}", en: "Running on: {name}" }, { name })}</span>
    <strong role="status">{label}</strong>
    {sessionId && (state === "online" || updating) && (
      <Suspense fallback={null}>
        <SessionRuntimeUpdate key={sessionId} serverId={serverId} />
      </Suspense>
    )}
    {unavailable && <span className="runtime-stale-note">
      {t({ zh: "保留最后一次已知进度，每 15 秒自动检查。连接中断不会取消远程任务。", en: "Showing the last known progress; checking every 15 seconds. Connection loss does not cancel remote tasks." })}
      {lastSuccess.current && ` ${t({ zh: "最近连接成功：{time}", en: "Last connected: {time}" }, {
        time: new Date(lastSuccess.current).toLocaleTimeString(language === "zh" ? "zh-CN" : "en-US"),
      })}`}
    </span>}
    {state === "unavailable" && <Button size="sm" variant="ghost" disabled={connection.isFetching}
      onClick={() => void connection.refetch()}>
      {connection.isFetching ? t({ zh: "正在检查…", en: "Checking…" }) : t({ zh: "立即重试", en: "Retry now" })}
    </Button>}
    <Link
      href="/settings/runtimes"
      onClick={(event) => {
        if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
          event.preventDefault();
          useSettingsModal.getState().openSettings("runtimes");
        }
      }}
    >
      {t({ zh: "管理连接", en: "Manage connection" })}
    </Link>
  </div>;
}
