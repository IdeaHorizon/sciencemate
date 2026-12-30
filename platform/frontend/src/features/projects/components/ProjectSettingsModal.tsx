"use client";

import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, type ProjectDetail, type UpdateProjectRequest } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { Button, Skeleton } from "@/shared/ui";
import { ProjectDreamingPanel, ProjectMembersPanel, useProjects } from "@/features/projects";
import { useHasCapability } from "@/features/capabilities";
import { ProjectInstructionsEditor } from "@/features/instructions";
import { ProjectSkillsPanel } from "@/features/skills/components/ProjectSkillsPanel";
import {
  canManageProjectSettings,
  projectProfileChanged,
  projectProfileDraft,
  projectProfilePatch,
  type ProjectProfileDraft,
} from "@/features/projects/lib/project-profile";
import { ProjectJobBudget } from "./ProjectJobBudget";
import { ProjectSSHResources } from "@/features/resources/components/ProjectSSHResources";
import { pushError } from "@/stores/notification";
import { useSettingsModal } from "@/stores/settings-modal";
import { useT } from "@/shared/i18n";

function ProjectSettingsModalBody({ projectId }: { projectId: string }) {
  const t = useT();
  const queryClient = useQueryClient();
  const [edits, setDraft] = useState<ProjectProfileDraft | null>(null);
  const [askingArchive, setAskingArchive] = useState(false);

  const projectQuery = useQuery({
    queryKey: qk.project(projectId),
    queryFn: () => api.getProject(projectId),
  });
  const project = projectQuery.data;
  const canManageSettings = canManageProjectSettings(project);
  const servedByAnOrganisation = useHasCapability("governance");
  const listed = useProjects().data?.find((item) => item.id === projectId);
  const inAnOrganisation = servedByAnOrganisation || listed?.home?.kind === "organisation";

  // Refreshing another setting must not discard unsaved profile edits.
  const draft = edits ?? (project ? projectProfileDraft(project) : null);

  const update = useMutation({
    mutationFn: (data: UpdateProjectRequest) => api.updateProject(projectId, data),
    onSuccess: async (updated) => {
      queryClient.setQueryData<ProjectDetail>(qk.project(projectId), (current) =>
        current ? { ...current, ...updated } : current,
      );
      await queryClient.invalidateQueries({ queryKey: qk.projects() });
      setDraft(null);
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "保存失败", en: "Save failed" })),
  });

  const archive = useMutation({
    mutationFn: () => api.archiveProject(projectId),
    onSuccess: () => {
      setAskingArchive(false);
      void queryClient.invalidateQueries({ queryKey: qk.project(projectId) });
      void queryClient.invalidateQueries({ queryKey: qk.projects() });
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "归档失败", en: "Archive failed" })),
  });

  if (projectQuery.isLoading && !project) {
    return (
      <div className="project-settings-page project-settings-loading">
        <Skeleton height={64} rounded="sm" />
        <Skeleton height={220} rounded="sm" />
        <Skeleton height={160} rounded="sm" />
      </div>
    );
  }

  if (projectQuery.isError || !project || !draft) {
    return (
      <div className="project-settings-page">
        <header className="settings-page-header"><h1>{t({ zh: "项目设置", en: "Project settings" })}</h1></header>
        <p className="settings-load-error" role="alert">
          {t({ zh: "无法加载项目设置，请稍后重试。", en: "Could not load project settings. Please try again later." })}
        </p>
      </div>
    );
  }

  const dirty = projectProfileChanged(project, draft);
  const saveDisabled = !canManageSettings || !dirty || !draft.name.trim() || update.isPending;

  return (
    <div className="project-settings-page">
      <header className="settings-page-header">
        <h1>{project.name}</h1>
        <p>{t({ zh: "项目设置、指令、技能与算力连接。", en: "Project settings, instructions, skills and compute connections." })}</p>
      </header>

      <section className="settings-compact-section">
        <div className="settings-compact-heading">
          <div>
            <h2>{t({ zh: "项目资料", en: "Project profile" })}</h2>
            <p>{t({ zh: "能打开这个项目的人都能看到这些信息。", en: "Visible to everyone with access to this Project." })}</p>
          </div>
          <button
            type="button"
            className="settings-primary-action"
            disabled={saveDisabled}
            onClick={() => update.mutate(projectProfilePatch(draft))}
          >
            {update.isPending ? t({ zh: "正在保存…", en: "Saving…" }) : t({ zh: "保存", en: "Save" })}
          </button>
        </div>
        <div className="settings-row-group project-profile-group">
          <label className="settings-row">
            <span><strong>{t({ zh: "名称", en: "Name" })}</strong></span>
            <input
              required
              maxLength={300}
              value={draft.name}
              disabled={!canManageSettings || update.isPending}
              onChange={(event) => setDraft({ ...draft, name: event.target.value })}
            />
          </label>
          <label className="settings-row">
            <span><strong>{t({ zh: "研究方向", en: "Research domain" })}</strong></span>
            <input
              value={draft.researchDomain}
              disabled={!canManageSettings || update.isPending}
              onChange={(event) => setDraft({ ...draft, researchDomain: event.target.value })}
              placeholder={t({ zh: "未填写", en: "Not specified" })}
            />
          </label>
          <label className="settings-row settings-row-textarea">
            <span>
              <strong>{t({ zh: "说明", en: "Description" })}</strong>
              <small>{t({ zh: "项目的背景和目标。", en: "Background and goals of the project." })}</small>
            </span>
            <textarea
              rows={3}
              value={draft.description}
              disabled={!canManageSettings || update.isPending}
              onChange={(event) => setDraft({ ...draft, description: event.target.value })}
              placeholder={t({ zh: "未填写", en: "Not specified" })}
            />
          </label>
          {inAnOrganisation && (
            <div className="settings-row settings-permission-row">
              <span>
                <strong>{t({ zh: "编辑权限", en: "Editing access" })}</strong>
                <small>
                  {canManageSettings
                    ? t({ zh: "你可以修改这个项目的资料。", en: "You can update this project's profile." })
                    : t({ zh: "只有项目负责人或管理员可以修改这些设置。", en: "Only a project lead or administrator can change these settings." })}
                </small>
              </span>
              <span className={canManageSettings ? "settings-access-value" : "settings-access-value is-readonly"}>
                {canManageSettings ? t({ zh: "可编辑", en: "Editable" }) : t({ zh: "只读", en: "Read only" })}
              </span>
            </div>
          )}
        </div>
      </section>

      {project.root_folder && !inAnOrganisation && (
        <section className="settings-compact-section">
          <div className="settings-compact-heading">
            <div>
              <h2>{t({ zh: "根文件夹", en: "Root folder" })}</h2>
              <p>{t({ zh: "创建项目时确定的文件存储位置。", en: "The file location chosen when this project was created." })}</p>
            </div>
          </div>
          <code className="project-folder-path">{project.root_folder}</code>
        </section>
      )}

      <ProjectSSHResources projectId={projectId} canManage={Boolean(project.capabilities?.includes("manage_resources"))} />

      {inAnOrganisation && (
        <section className="settings-compact-section">
          <div className="settings-compact-heading">
            <div>
              <h2>{t({ zh: "可见范围", en: "Visibility" })}</h2>
              <p>{t({ zh: "「组内可见」：组织成员可以只读打开。「仅成员」：只有项目成员和组织管理员可见。", en: "Open: organisation members can open read-only. Members only: restricted to project members and admins." })}</p>
            </div>
          </div>
          <div className="settings-row-group" role="radiogroup" aria-label={t({ zh: "可见范围", en: "Visibility" })}>
            {(["organisation", "members"] as const).map((choice) => (
              <label key={choice} className="settings-row">
                <span><strong>{choice === "organisation" ? t({ zh: "组内可见", en: "Open to the organisation" }) : t({ zh: "仅成员", en: "Members only" })}</strong></span>
                <input
                  type="radio"
                  name="modal-project-visibility"
                  value={choice}
                  checked={(project.visibility ?? "organisation") === choice}
                  disabled={!canManageSettings || update.isPending}
                  onChange={() => update.mutate({ visibility: choice })}
                />
              </label>
            ))}
          </div>
        </section>
      )}

      {project.can_archive && project.status === "active" && (
        <section className="settings-compact-section">
          <div className="settings-compact-heading">
            <div>
              <h2>{t({ zh: "归档", en: "Archive" })}</h2>
              <p>{t({ zh: "归档后项目变为只读，所有内容保留且随时可恢复。", en: "Archived projects become read-only while keeping all content recoverable." })}</p>
            </div>
          </div>
          <div className="settings-form-actions">
            {askingArchive ? (
              <>
                <Button size="sm" onClick={() => setAskingArchive(false)}>{t({ zh: "取消", en: "Cancel" })}</Button>
                <Button size="sm" variant="primary" disabled={archive.isPending} onClick={() => archive.mutate()}>
                  {t({ zh: "归档", en: "Archive" })}
                </Button>
              </>
            ) : (
              <Button size="sm" onClick={() => setAskingArchive(true)}>{t({ zh: "归档项目…", en: "Archive project…" })}</Button>
            )}
          </div>
        </section>
      )}

      {project.config && (
        <ProjectJobBudget projectId={projectId} value={project.config.resource_budget} editable={canManageSettings} />
      )}
      <ProjectInstructionsEditor projectId={projectId} editable={canManageSettings} />
      <ProjectSkillsPanel key={projectId} projectId={projectId} editable={canManageSettings} />
      <ProjectDreamingPanel projectId={projectId} canManage={canManageSettings} />
      {inAnOrganisation && <ProjectMembersPanel project={project} />}
    </div>
  );
}

export function ProjectSettingsModal() {
  const t = useT();
  const projectId = useSettingsModal((s) => s.projectSettingsId);
  const close = useSettingsModal((s) => s.closeProjectSettings);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    if (!projectId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      const nestedDialogs = document.querySelectorAll(".settings-dialog-backdrop");
      if (nestedDialogs.length > 0) return;
      event.preventDefault();
      close();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [projectId, close]);

  if (!mounted || !projectId) return null;

  return createPortal(
    <div
      className="settings-modal-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) close();
      }}
    >
      <div
        className="settings-modal-dialog is-project"
        role="dialog"
        aria-modal="true"
        aria-label={t({ zh: "项目设置", en: "Project settings" })}
      >
        <button
          type="button"
          className="settings-modal-close"
          onClick={close}
          aria-label={t({ zh: "关闭项目设置", en: "Close project settings" })}
          title={t({ zh: "关闭（Esc）", en: "Close (Esc)" })}
        >
          <X size={16} />
        </button>
        <div className="settings-modal-body">
          <ProjectSettingsModalBody key={projectId} projectId={projectId} />
        </div>
      </div>
    </div>,
    document.body,
  );
}
