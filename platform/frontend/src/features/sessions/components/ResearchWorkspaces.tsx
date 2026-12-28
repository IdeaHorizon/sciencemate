"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { pushError } from "@/stores/notification";
import { useT } from "@/shared/i18n";
import {
  activateResearchWorkspace, createProjectSession, createResearchWorkspace,
  listResearchWorkspaces, resolveResearchMigration,
} from "../api/session-repository";

export function ResearchWorkspaces({ projectId, canWrite, workspaceId }: {
  projectId: string; canWrite: boolean; workspaceId?: string;
}) {
  const t = useT();
  const router = useRouter();
  const client = useQueryClient();
  const key = ["research-workspaces", projectId];
  const query = useQuery({ queryKey: key, queryFn: () => listResearchWorkspaces(projectId) });
  const [busy, setBusy] = useState(false);
  const [sourceId, setSourceId] = useState<string | null>(null);
  const data = query.data;
  const source = sourceId ?? workspaceId ?? data?.activeWorkspaceId ?? "primary";
  async function perform(action: () => Promise<unknown>) {
    setBusy(true);
    try {
      await action();
      await client.invalidateQueries({ queryKey: key });
    } catch (error) {
      pushError(error instanceof Error ? error.message : t({ zh: "无法更新研究工作区", en: "Could not update research workspace" }));
    } finally { setBusy(false); }
  }
  async function continueResearch(workspaceId: string) {
    const session = await createProjectSession(projectId, t({ zh: "继续研究", en: "Continue research" }), workspaceId);
    router.push(`/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(session.id)}`);
  }
  if (query.error) return <p role="alert">{t({ zh: "研究工作区暂不可用", en: "Research workspace unavailable" })}: {query.error.message}</p>;
  if (!data) return <p>{t({ zh: "正在读取研究状态…", en: "Loading current research…" })}</p>;
  const workspaces = data.workspaces.length ? data.workspaces : [{ id: "primary", title: t({ zh: "当前研究", en: "Current research" }) }];
  const available = workspaces.some((workspace) => workspace.id === source);
  return (
    <section className="session-index-group" aria-label={t({ zh: "研究工作区", en: "Research workspace" })}>
      <p>{t({ zh: "直接描述任务即可。新课题会单独开始，继续已有研究会沿用它的草稿和实验。也可以在这里指定要继续的研究。", en: "Describe the task in chat. New studies start separately. Continuing a study reuses its drafts and experiments. You can also choose a study here." })}</p>
      <label>{t({ zh: "研究工作区", en: "Research workspace" })}{" "}
        <select value={source} disabled={busy} onChange={(event) => setSourceId(event.target.value)}>
          {!available && <option value={source} disabled>{t({ zh: "所选工作区暂不可用", en: "Selected workspace unavailable" })}</option>}
          {workspaces.map((workspace) => (
            <option key={workspace.id} value={workspace.id}>
              {workspace.title}
              {workspace.id === workspaceId ? t({ zh: " · 本会话", en: " · this session" }) : ""}
              {workspace.id === data.activeWorkspaceId ? t({ zh: " · 默认", en: " · default" }) : ""}
            </option>
          ))}
        </select>
      </label>{" "}
      {canWrite && <>
        <button disabled={busy || !available} onClick={() => void perform(() => continueResearch(source))}>{t({ zh: "新开会话继续", en: "Continue in a new session" })}</button>{" "}
        <button disabled={busy || !available} onClick={() => void perform(async () => {
          const workspace = await createResearchWorkspace(projectId, source);
          setSourceId(workspace.id);
          await continueResearch(workspace.id);
        })}>{t({ zh: "创建独立研究分支", en: "Create independent research branch" })}</button>{" "}
        {available && source !== data.activeWorkspaceId && <button disabled={busy} onClick={() => void perform(() => activateResearchWorkspace(projectId, source))}>{t({ zh: "设为项目默认工作区", en: "Set as project default" })}</button>}
      </>}
      {(data.migration.conflicts?.length ?? 0) > 0 && <details open>
        <summary>{t({ zh: "保留的研究版本需要核对", en: "Preserved research needs review" })} ({data.migration.conflicts!.length})</summary>
        <p>{t({ zh: "原工作区和证据均已保留。请核对差异，再选择要继续的版本。", en: "Original workspaces and evidence are preserved. Inspect the differences before choosing a version." })}</p>
        {data.migration.conflicts!.map((conflict) => <div key={conflict.path}>
          <p><code>{conflict.path}</code> · {conflict.reason}</p>
          {conflict.candidates.map((candidate) => {
            const bundle = conflict.path.startsWith("record:") || conflict.path.includes("/artifacts/") || conflict.path.startsWith(".research/knowledge/");
            return <button key={candidate.workspace_id} disabled={busy || !canWrite}
              onClick={() => void perform(async () => {
                if (bundle) {
                  const workspace = await createResearchWorkspace(projectId, candidate.workspace_id);
                  await continueResearch(workspace.id);
                } else await resolveResearchMigration(projectId, conflict.path, candidate.workspace_id);
              })}>
              {bundle ? t({ zh: "从此证据版本继续", en: "Continue from this evidence" }) : t({ zh: "采用此版本", en: "Adopt this version" })} · {candidate.workspace_id}
            </button>;
          })}
        </div>)}
      </details>}
    </section>
  );
}
