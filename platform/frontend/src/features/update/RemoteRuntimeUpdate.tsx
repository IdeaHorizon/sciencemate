"use client";

import { useEffect, useId, useRef, useState } from "react";
import { skipToken, useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import { CircleCheck, Loader2 } from "lucide-react";
import { api, ApiError } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import {
  createSettingsVersionReader, retryRemoteOperation,
  runtimeUpdateMode, runtimeUpdateOffer, runtimeUpdateStep, runtimeVersionSummary, shouldPromptRuntimeUpdate,
  type RuntimeOperation, type RuntimeUpdateSurface, type RuntimeVersion,
} from "@/lib/remote-runtime";
import { useT } from "@/shared/i18n";
import { Button } from "@/shared/ui";
import { RuntimeActivity } from "./RuntimeActivity";
import { pushError, pushSuccess } from "@/stores/notification";

// "Later" lasts for this window and this pair of versions. The inline action stays available.
const deferred = new Set<string>();

const settingsVersion = createSettingsVersionReader((id, signal) => api.remoteRuntimeVersion(id, signal));

export function useRemoteRuntime(home: string, surface: "settings" | "live" = "live") {
  const id = home.startsWith("remote:") ? home : "";
  // The prompt unmounts on confirmation. Follow the selected server even after switching away.
  const update = useMutationState({
    filters: { mutationKey: qk.remoteUpdates() },
    select: ({ options, state }) => ({
      id: options.mutationKey?.[1], status: state.status, startedAt: state.submittedAt,
      error: state.error, target: state.data,
    }),
  }).findLast(item => item.id === id);
  const updating = update?.status === "pending";
  const version = useQuery({
    queryKey: qk.remoteVersion(id),
    queryFn: ({ signal }) => surface === "settings" ? settingsVersion(id, signal) : api.remoteRuntimeVersion(id, signal),
    enabled: !!id && !updating,
    refetchInterval: query => query.state.data?.update_available
      && query.state.data.update_idle === false ? 30_000 : false,
    staleTime: surface === "settings" ? 30_000 : 0,
    retry: surface === "settings" ? retryRemoteOperation : false,
  });
  // Keep an open busy confirmation mounted during the 30-second recheck.
  // A cached idle result must never start an update during a fresh check.
  const checking = !!id && version.isFetching && version.data?.update_idle !== false;
  const data = !checking && !version.isError ? version.data : undefined;
  return {
    id, data, update, updating, checking, error: version.error, retry: version.refetch,
    unsupported: data?.supports_unattended === false,
  };
}

export function RemoteRuntimeUpdate({ runtime, surface }: {
  runtime: ReturnType<typeof useRemoteRuntime>; surface: RuntimeUpdateSurface;
}) {
  const t = useT();
  const { id, data, update, updating, checking, error, retry } = runtime;
  if (!id) return null;
  if (updating && update) return <UpdateProgress key={id} id={id} version={data} startedAt={update.startedAt} surface={surface} />;
  if (checking && surface === "session") return null;
  if (checking) return <small className="runtime-version-note" role="status">
    {t({ zh: "正在检查远程后端版本…", en: "Checking the server version…" })}
  </small>;
  if (error) return <div className="runtime-version-note" role="alert">
    <span>{update?.error
      ? t({ zh: "无法确认后端更新结果。{reason}", en: "Could not confirm the server update. {reason}" }, { reason: update.error.message })
      : t({ zh: "无法检查远程版本。{reason}", en: "Could not check the server version. {reason}" }, { reason: error.message })}</span>
    {surface !== "settings" && <Button type="button" size="sm" onClick={() => void retry()}>{t({ zh: "重试", en: "Retry" })}</Button>}
  </div>;
  if (!data) return null;
  const offer = runtimeUpdateOffer(id, data);
  if (offer) return <UpdatePrompt key={offer.key} id={id} version={data} offer={offer}
    error={update?.error} surface={surface} />;
  if (data.remote_version && update?.status === "success" && data.remote_version === update.target) {
    return <div className="runtime-update-result" role="status">
      <CircleCheck size={16} aria-hidden="true" />
      {t(surface !== "project"
        ? { zh: "后端已更新至 {version}", en: "Server updated to {version}" }
        : { zh: "{name} 的后端已更新至 {version}，可以创建项目了。", en: "{name} is now running {version}. You can create the project." },
        { name: data.name, version: data.remote_version })}
    </div>;
  }
  return surface === "settings" ? <small className="runtime-version-note" role="status">{t(runtimeVersionSummary(data))}</small> : null;
}

function UpdateProgress({ id, version, startedAt, surface }: {
  id: string; version?: RuntimeVersion; startedAt: number; surface: RuntimeUpdateSurface;
}) {
  const t = useT();
  const panel = useRef<HTMLDivElement>(null);
  // The mutation owns polling. This observer never starts a second request.
  const { data } = useQuery<RuntimeOperation | null>({ queryKey: qk.remoteUpdateProgress(id), queryFn: skipToken });
  const [seconds, setSeconds] = useState(() => Math.floor((Date.now() - startedAt) / 1000));
  useEffect(() => {
    if (surface === "project") panel.current?.scrollIntoView({ block: "nearest" });
    const timer = window.setInterval(() => setSeconds(Math.floor((Date.now() - startedAt) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, [startedAt, surface]);

  const { label, percent } = runtimeUpdateStep(data);
  return <div className="runtime-update-progress update-progress" ref={panel}>
    <div className="update-progress-label">
      <Loader2 size={16} className="is-spinning" aria-hidden="true" />
      <strong>{version?.desktop_version
        ? t({ zh: "正在更新 {name} 的后端 {current} → {target}", en: "Updating {name} {current} → {target}" },
          { name: version.name, current: version.remote_version ?? "", target: version.desktop_version })
        : t({ zh: "正在更新远程后端", en: "Updating the server" })}</strong>
      <span className="runtime-update-time">{t({ zh: "已用 {seconds} 秒", en: "{seconds}s elapsed" }, { seconds })}</span>
    </div>
    <div className="runtime-update-detail">
      <span role="status">{t(label)}</span>{percent != null && <span> {percent}%</span>}
      {surface === "project" && t({ zh: "。更新完成后即可创建项目。", en: ". You can create the project once the update finishes." })}
    </div>
    {percent != null && <progress max={100} value={percent} aria-label={t({ zh: "安装包上传进度", en: "Update upload progress" })} />}
  </div>;
}

function UpdatePrompt({ id, version, offer, error, surface }: {
  id: string; version: RuntimeVersion; offer: NonNullable<ReturnType<typeof runtimeUpdateOffer>>;
  error?: Error | null; surface: RuntimeUpdateSurface;
}) {
  const t = useT();
  const cache = useQueryClient();
  const dialog = useRef<HTMLDialogElement>(null);
  const [reviewing, setReviewing] = useState(false);
  const titleId = useId();
  const descriptionId = useId();
  const { name } = version;
  const { remote_version: remote, desktop_version: desktop } = offer.versions;
  // Only send a notification when no open view is showing this server.
  const showingServer = () => cache.getQueryCache().find({ queryKey: qk.remoteVersion(id) })?.getObserversCount();
  const update = useMutation({
    mutationKey: qk.remoteUpdate(id),
    retry: false,
    mutationFn: async (mode: "automatic" | "manual" | "confirm_busy") => {
      cache.setQueryData(qk.remoteUpdateProgress(id), null);
      const { operation_id } = await api.updateRemoteRuntime(id,
        mode === "automatic" ? { ...offer.versions, automatic: true }
          : mode === "confirm_busy" ? { ...offer.versions, confirm_busy: true } : offer.versions);
      // Installation continues on the desktop even if this form closes. Only poll reads.
      for (;;) {
        const result = await cache.fetchQuery({
          queryKey: qk.remoteOperation(operation_id), staleTime: 0, retry: retryRemoteOperation,
          queryFn: () => api.remoteConnectionOperation(operation_id),
        });
        if (result.done) {
          if (result.phase === "ready") return desktop;
          if (result.busy) throw new ApiError(result.error ?? "", 423);
          throw new Error(result.error || t({ zh: "更新失败，请检查服务器连接。", en: "Update failed. Check the server connection." }));
        }
        cache.setQueryData(qk.remoteUpdateProgress(id), result);
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
    },
    onSuccess: () => {
      void cache.invalidateQueries({ queryKey: qk.remoteServers() });
      void cache.invalidateQueries({ queryKey: qk.projectFoldersPrefix(id) });
      if (!showingServer()) pushSuccess(t({ zh: "{name} 已更新至 {desktop}", en: "{name} updated to {desktop}" }, { name, desktop }));
    },
    onError: (error, mode) => {
      // Re-read the live busy state after work arrived during an upload.
      // Authentication and installation errors require an explicit retry.
      if (mode === "automatic" && error instanceof ApiError && error.status === 423) return;
      deferred.add(offer.key);
      if (!showingServer()) pushError(error.message, t({ zh: "未能确认 {name} 的更新结果", en: "Could not confirm the update on {name}" }, { name }));
    },
    onSettled: () => { void cache.invalidateQueries({ queryKey: qk.remoteVersion(id) }); },
  });
  const { mutate } = update;
  const mode = runtimeUpdateMode(id, version, deferred);
  const automatic = mode === "automatic";
  const busy = mode === "wait";
  useEffect(() => {
    if (automatic) {
      // Strict Mode and multiple surfaces may observe the same fresh result.
      if (!cache.isMutating({ mutationKey: qk.remoteUpdate(id) })) mutate("automatic");
      return;
    }
    const panel = dialog.current!;
    if (!busy && shouldPromptRuntimeUpdate(surface, offer.key, deferred)) panel.showModal();
    return () => panel.close();
  }, [automatic, busy, cache, id, mutate, offer.key, surface]);

  if (automatic) return <div className="runtime-version-note" role="status">
    {t(runtimeVersionSummary(version))} · {t({ zh: "准备自动更新…", en: "Preparing automatic update…" })}
  </div>;

  const dismiss = () => {
    if (!busy) deferred.add(offer.key);
    setReviewing(false);
    dialog.current?.close();
  };
  return <>
    {error && !(busy && error instanceof ApiError && error.status === 423 && !deferred.has(offer.key)) && <div className="runtime-update-result is-error" role="alert">
      {t({ zh: "后端更新未完成。{reason}", en: "Server update incomplete. {reason}" }, { reason: error.message })}
    </div>}
    <div className="runtime-version-note is-available">
      <span role="status">{t(runtimeVersionSummary(version))}
        {busy && (deferred.has(offer.key)
          ? t({ zh: " · 服务器忙碌，空闲后可重试", en: " · Busy. Retry when idle" })
          : t({ zh: " · 服务器忙碌，空闲后自动更新", en: " · Busy. Updates automatically when idle" }))}
      </span>
      <Button type="button" size="sm" variant={surface === "settings" ? "primary" : "secondary"} onClick={() => {
        setReviewing(true);
        dialog.current?.showModal();
      }}>
        {busy ? surface === "settings" ? t({ zh: "立即更新", en: "Update now" })
          : t({ zh: "查看任务并更新", en: "Review tasks and update" })
          : error ? t({ zh: "重试更新", en: "Retry update" }) : t({ zh: "更新后端", en: "Update server" })}
      </Button>
    </div>
    {busy && surface === "settings" && <RuntimeActivity id={id} />}
    <dialog className="runtime-update-dialog" ref={dialog} aria-labelledby={titleId}
      aria-describedby={descriptionId} onCancel={dismiss}
      onKeyDown={event => { if (event.key === "Escape") event.stopPropagation(); }}>
      <h2 id={titleId}>{t({ zh: "要更新 {name} 的后端吗？", en: "Update the server on {name}?" }, { name })}</h2>
      <div id={descriptionId}>
        <p>{t({ zh: "远程后端为 {remote}，低于桌面端的 {desktop}。", en: "The server runs {remote}. Your desktop runs {desktop}." }, { remote, desktop })}</p>
        {version.update_idle == null && <p>{t({
          zh: "此版本无法确认服务器空闲。首次更新请先确认所有研究均已结束，再手动更新。",
          en: "This version cannot confirm idle status. Finish all research before this first manual update.",
        })}</p>}
        {version.supports_unattended === false && <p>{t({ zh: "要使用「无人值守」，请先更新远程后端。", en: "Update the server to use Unattended mode." })}</p>}
        {busy && reviewing && <RuntimeActivity id={id} onOpen={dismiss} />}
        <p>{busy ? t({
          zh: "更新会重启远程服务，连接会短暂中断。新后端会尝试接回任务，但部分任务可能中断。若要避免影响，请等任务结束。",
          en: "The service will restart and briefly disconnect. It will try to reconnect to tasks, but some may be interrupted. Wait for them to finish to avoid this risk.",
        }) : surface !== "project"
          ? t({ zh: "更新会重启远程服务，连接将短暂中断。建议等正在运行的任务结束后再更新。", en: "The service will restart and briefly disconnect. Wait for active tasks to finish before updating." })
          : t({ zh: "更新会重启远程服务，连接将短暂中断。已填写的项目信息会保留。", en: "The service will restart and briefly disconnect. Your project details will stay in the form." })}</p>
        {surface === "session" && <p>{t({ zh: "更新完成后会自动刷新当前会话。", en: "This session will refresh automatically after the update." })}</p>}
      </div>
      <div className="project-create-actions">
        <Button type="button" size="sm" onClick={dismiss}>
          {busy && !deferred.has(offer.key) ? t({ zh: "等空闲再更新", en: "Wait until idle" }) : t({ zh: "稍后再说", en: "Later" })}
        </Button>
        <Button type="button" size="sm" variant={busy ? "danger" : "primary"} loading={update.isPending}
          onClick={() => { dismiss(); mutate(busy ? "confirm_busy" : "manual"); }}>
          {busy ? t({ zh: "仍要重启并更新", en: "Restart and update anyway" }) : t({ zh: "立即更新", en: "Update now" })}
        </Button>
      </div>
    </dialog>
  </>;
}
