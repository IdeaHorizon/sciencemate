"use client";

import { skipToken, useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useAuth } from "@/features/auth";
import { createProjectSession } from "@/features/sessions/api/session-repository";
import { api, type Project } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { useT } from "@/shared/i18n";
import { pushError } from "@/stores/notification";
import { createProjectWithSession, NEW_SESSION_TITLE } from "../lib/project-entry";

/**
 * 我的项目 —— 自己建的、是成员的（服务器的 `GET /projects/` 只答这些，管理员也一样）。
 *
 * 组里别的项目在「组织 → 项目」里（RFC_ORGANISATION_PAGE §3.3：看得见 ≠ 在你的列表里 —— 从前
 * 管理员的侧栏被同事的项目填满）。`mine === false` 的这里再筛一道：一行不是我的却出现在清单里，
 * 只可能是清单的口径被人改宽了，那时侧栏不跟着被填满。旧服务器不发 `mine` = 当都是我的。
 */
export function useProjects() {
  return useQuery({
    queryKey: qk.projects(),
    queryFn: () => api.listProjects(),
    select: (projects) => projects.filter((project) => project.mine !== false),
  });
}

export function useProject(id: string | undefined) {
  return useQuery({
    queryKey: id ? qk.project(id) : ["project", "none"],
    queryFn: id ? () => api.getProject(id) : skipToken,
  });
}

export function useCreateProject() {
  const qc = useQueryClient();
  const t = useT();
  const { user } = useAuth();
  return useMutation({
    mutationFn: (data: Parameters<typeof api.createProject>[0]) => createProjectWithSession({
      user,
      mode: process.env.NEXT_PUBLIC_SESSION_MODE === "demo" ? "fixture" : "api",
      createProject: () => api.createProject(data),
      createSession: (projectId) => createProjectSession(projectId, t(NEW_SESSION_TITLE)),
    }),
    onSuccess: (result) => {
      const { project } = result;
      qc.setQueryData<Project[]>(qk.projects(), (current = []) => [
        project, ...current.filter((item) => item.id !== project.id),
      ]);
      if ("sessionError" in result) {
        pushError(
          result.sessionError instanceof Error ? result.sessionError.message : t({ zh: "请重试。", en: "Please try again." }),
          t({ zh: "项目已创建，未能打开第一个会话", en: "Project created, but the first session could not be opened" }),
        );
      }
    },
    onError: (err) => pushError(err instanceof Error ? err.message : t({ zh: "创建项目失败", en: "Project creation failed" })),
  });
}

export function useDeleteProject() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: (id: string) => api.deleteProject(id),
    onSuccess: (_, id) => {
      qc.setQueryData(qk.projects(), (prev: unknown) => {
        if (!Array.isArray(prev)) return prev;
        return prev.filter((p: { id: string }) => p.id !== id);
      });
    },
    onError: (err) =>
      pushError(err instanceof Error ? err.message : t({ zh: "删除失败", en: "Delete failed" })),
  });
}

export function useRenameProject() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: ({ id, name }: { id: string; name: string }) => api.updateProject(id, { name }),
    onSuccess: (updated) => {
      void qc.invalidateQueries({ queryKey: qk.projects() });
      void qc.invalidateQueries({ queryKey: qk.project(updated.id) });
    },
    onError: (err) =>
      pushError(err instanceof Error ? err.message : t({ zh: "重命名项目失败", en: "Could not rename project" })),
  });
}

export function useArchiveProject() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: (id: string) => api.archiveProject(id),
    onSuccess: (updated) => {
      void qc.invalidateQueries({ queryKey: qk.projects() });
      void qc.invalidateQueries({ queryKey: qk.project(updated.id) });
    },
    onError: (err) =>
      pushError(err instanceof Error ? err.message : t({ zh: "归档项目失败", en: "Could not archive project" })),
  });
}

export function useRestoreProject() {
  const qc = useQueryClient();
  const t = useT();
  return useMutation({
    mutationFn: (id: string) => api.restoreProject(id),
    onSuccess: (updated) => {
      void qc.invalidateQueries({ queryKey: qk.projects() });
      void qc.invalidateQueries({ queryKey: qk.project(updated.id) });
    },
    onError: (err) =>
      pushError(err instanceof Error ? err.message : t({ zh: "恢复项目失败", en: "Could not restore project" })),
  });
}

export function useProjectArtifacts(projectId: string | undefined) {
  return useQuery({
    queryKey: projectId ? qk.artifacts(projectId) : ["artifacts", "none"],
    queryFn: projectId ? () => api.listArtifacts(projectId) : skipToken,
  });
}
