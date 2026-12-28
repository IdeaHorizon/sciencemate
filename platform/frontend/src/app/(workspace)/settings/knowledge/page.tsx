"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { useProjectId } from "@/shared/routing/route-params";
import { useT } from "@/shared/i18n";
import { Button, Empty, Skeleton } from "@/shared/ui";
import { pushError } from "@/stores/notification";

export default function KnowledgeSettingsPage() {
  const t = useT();
  const queryClient = useQueryClient();
  const queryKey = qk.backgroundCuration(useProjectId());
  const settings = useQuery({
    queryKey,
    queryFn: async () => (await api.getResearchSettings()).background_curation ?? null,
    // Other projects on the same server share this preference.
    gcTime: 0,
    staleTime: 0,
  });
  const save = useMutation({
    mutationFn: (enabled: boolean) => api.setBackgroundCuration(enabled),
    onSuccess: async (saved) => {
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData(queryKey, saved.background_curation ?? null);
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({
      zh: "无法保存知识库设置", en: "Could not save knowledge base settings",
    })),
  });

  return (
    <div className="settings-page">
      <header className="settings-page-header">
        <h1>{t({ zh: "知识库", en: "Knowledge base" })}</h1>
        <p>{t({
          zh: "更改会自动保存，下次发送消息时生效。",
          en: "Changes save automatically and take effect with your next message.",
        })}</p>
      </header>
      <div className="settings-layout">
        {settings.isLoading && <Skeleton height={90} />}
        {settings.isError && (
          <Empty
            title={t({ zh: "无法加载知识库设置", en: "Could not load knowledge base settings" })}
            action={<Button onClick={() => void settings.refetch()}>{t({ zh: "重试", en: "Retry" })}</Button>}
          />
        )}
        {settings.isSuccess && settings.data === null && (
          <Empty title={t({
            zh: "当前版本不支持后台整理，请更新后端。",
            en: "Update the backend to use background curation.",
          })} />
        )}
        {typeof settings.data === "boolean" && (
          <div className="settings-row-group">
            <label className="settings-row settings-toggle-row">
              <span>
                <strong>{t({ zh: "后台整理项目知识库", en: "Curate project knowledge in the background" })}</strong>
                <small>{t({
                  zh: "Curator 会按需为选中的证据建立索引，标出可能的分歧。结果只写入来源项目，不改动研究结论。",
                  en: "Curator indexes selected evidence and flags possible disagreements as needed. It saves results only in the source project and leaves research conclusions unchanged.",
                })}</small>
              </span>
              <input
                type="checkbox"
                checked={save.isPending ? save.variables : settings.data}
                disabled={save.isPending || settings.isError}
                onChange={(event) => save.mutate(event.target.checked)}
              />
            </label>
          </div>
        )}
        <p className="settings-readonly-note">{t({
          zh: "本机和各台远程服务器分别保存此设置。要调整某台服务器上的所有项目，请在该服务器的任一项目中打开设置。",
          en: "Each computer or server stores its own setting. To change it for all projects on a server, open Settings from any project on that server.",
        })}</p>
      </div>
    </div>
  );
}
