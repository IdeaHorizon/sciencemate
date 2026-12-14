"use client";

import { useEffect, useRef } from "react";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { runtimeUpdateOffer, type RuntimeVersion } from "@/lib/remote-runtime";
import { useT } from "@/shared/i18n";
import { Button } from "@/shared/ui";
import { pushError, pushSuccess } from "@/stores/notification";

// "Later" lasts for this window and this pair of versions. The inline action stays available.
const deferred = new Set<string>();

export function useProjectRuntime(home: string) {
  const id = home.startsWith("remote:") ? home : "";
  const updating = useIsMutating({ mutationKey: qk.remoteUpdate(id) }) > 0;
  const version = useQuery({
    queryKey: qk.remoteVersion(id),
    queryFn: ({ signal }) => api.remoteRuntimeVersion(id, signal),
    enabled: !!id && !updating,
    staleTime: 0,
    retry: false,
  });
  const checking = !!id && version.isFetching;
  const data = !checking && !version.isError ? version.data : undefined;
  return {
    id, data, updating, checking, error: version.error, retry: version.refetch,
    unsupported: data?.supports_unattended === false,
  };
}

export function RemoteRuntimeUpdate({ runtime }: { runtime: ReturnType<typeof useProjectRuntime> }) {
  const t = useT();
  const { id, data, updating, checking, error, retry } = runtime;
  if (!id) return null;
  if (updating || checking) return <small className="runtime-version-note" role="status">
    {updating
      ? t({ zh: "正在更新远程后端，完成后可继续创建项目…", en: "Updating the server. You can create the project when it finishes…" })
      : t({ zh: "正在检查远程后端版本…", en: "Checking the server version…" })}
  </small>;
  if (error) return <div className="runtime-version-note" role="alert">
    <span>{t({ zh: "无法检查远程版本。{reason}", en: "Could not check the server version. {reason}" }, { reason: error.message })}</span>
    <Button type="button" size="sm" onClick={() => void retry()}>{t({ zh: "重试", en: "Retry" })}</Button>
  </div>;
  const offer = runtimeUpdateOffer(id, data);
  return data && offer
    ? <UpdatePrompt key={offer.key} id={id} version={data} offer={offer} />
    : null;
}

function UpdatePrompt({ id, version, offer }: {
  id: string; version: RuntimeVersion; offer: NonNullable<ReturnType<typeof runtimeUpdateOffer>>;
}) {
  const t = useT();
  const cache = useQueryClient();
  const dialog = useRef<HTMLDialogElement>(null);
  const { name } = version;
  const { remote_version: remote, desktop_version: desktop } = offer.versions;
  const update = useMutation({
    mutationKey: qk.remoteUpdate(id),
    retry: false,
    mutationFn: async () => {
      const { operation_id } = await api.updateRemoteRuntime(id, offer.versions);
      // Installation continues on the desktop even if this form closes. Only poll reads.
      for (;;) {
        const result = await cache.fetchQuery({
          queryKey: qk.remoteOperation(operation_id), staleTime: 0, retry: 2,
          queryFn: () => api.remoteConnectionOperation(operation_id),
        });
        if (result.done) {
          if (result.phase === "ready") return;
          throw new Error(result.error || t({ zh: "更新失败，请检查服务器连接。", en: "Update failed. Check the server connection." }));
        }
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
    },
    onSuccess: () => {
      void cache.invalidateQueries({ queryKey: qk.remoteServers() });
      void cache.invalidateQueries({ queryKey: qk.projectFoldersPrefix(id) });
      pushSuccess(t({ zh: "{name} 已更新至 {desktop}", en: "{name} updated to {desktop}" }, { name, desktop }));
    },
    onError: error => pushError(error.message, t({ zh: "未能确认 {name} 的更新结果", en: "Could not confirm the update on {name}" }, { name })),
    onSettled: () => { void cache.invalidateQueries({ queryKey: qk.remoteVersion(id) }); },
  });
  useEffect(() => {
    const panel = dialog.current!;
    if (!deferred.has(offer.key)) panel.showModal();
    return () => panel.close();
  }, [offer.key]);

  const dismiss = () => {
    deferred.add(offer.key);
    dialog.current?.close();
  };
  return <>
    <div className="runtime-version-note">
      <span>{t({ zh: "远程后端 {remote}，可更新至 {desktop}", en: "Server {remote} · {desktop} available" }, { remote, desktop })}</span>
      <Button type="button" size="sm" onClick={() => dialog.current?.showModal()}>
        {t({ zh: "更新后端", en: "Update server" })}
      </Button>
    </div>
    <dialog className="runtime-update-dialog" ref={dialog} aria-labelledby="runtime-update-title"
      aria-describedby="runtime-update-description" onCancel={dismiss}>
      <h2 id="runtime-update-title">{t({ zh: "要更新 {name} 的后端吗？", en: "Update the server on {name}?" }, { name })}</h2>
      <div id="runtime-update-description">
        <p>{t({ zh: "远程后端为 {remote}，低于桌面端的 {desktop}。", en: "The server runs {remote}. Your desktop runs {desktop}." }, { remote, desktop })}</p>
        {version.supports_unattended === false && <p>{t({ zh: "要使用「无人值守」，请先更新远程后端。", en: "Update the server to use Unattended mode." })}</p>}
        <p>{t({ zh: "更新会重启远程服务，连接将短暂中断。已填写的项目信息会保留。", en: "The service will restart and briefly disconnect. Your project details will stay in the form." })}</p>
      </div>
      <div className="project-create-actions">
        <Button type="button" size="sm" onClick={dismiss}>{t({ zh: "稍后再说", en: "Later" })}</Button>
        <Button type="button" size="sm" variant="primary" loading={update.isPending}
          onClick={() => { dismiss(); update.mutate(); }}>{t({ zh: "立即更新", en: "Update now" })}</Button>
      </div>
    </dialog>
  </>;
}
