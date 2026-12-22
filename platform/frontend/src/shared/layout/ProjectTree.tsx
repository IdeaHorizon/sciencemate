"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { qk } from "@/lib/query/keys";
import { reviewsChanged } from "./sidebar-index";
import { useRouter } from "next/navigation";
import {
  Archive,
  ChevronRight,
  Eye,
  EyeOff,
  FileArchive,
  GitFork,
  Link2,
  Loader2,
  MoreHorizontal,
  Pencil,
  Plus,
  RotateCcw,
  Search,
  SlidersHorizontal,
  Trash2,
  X,
} from "lucide-react";
import { type Project } from "@/lib/api";
import { useAuth } from "@/features/auth";
import { canStartSession, NEW_SESSION_TITLE } from "@/features/projects/lib/project-entry";
import {
  useArchiveProject,
  useDeleteProject,
  useProject,
  useProjects,
  useRenameProject,
  useRestoreProject,
} from "@/features/projects/hooks/useProjects";
import { useProjectSessions, useSessionMutations, type SessionNavigationItem } from "@/features/sessions";
import { useSessionDiagnostics } from "@/features/sessions/hooks/useSessionDiagnostics";
import { useProjectId, useSessionId } from "@/shared/routing/route-params";
import { ContextMenu, useContextMenu, type ContextMenuItem } from "@/shared/ui/ContextMenu";
import { cn } from "@/shared/ui";
import { useInterfaceSettings } from "@/features/settings/InterfaceSettingsProvider";
import { useT } from "@/shared/i18n";
import { useNotificationSettings } from "@/features/settings/useNotificationSettings";
import { pushError, pushSuccess, useNotifications } from "@/stores/notification";
import { useSettingsModal } from "@/stores/settings-modal";
import { pendingReview, reviewPresentation, reviewSessionHref } from "@/features/sessions/lib/pending-review";
import { observeProjectCard } from "@/features/projects/hooks/useProjectCardVisibility";
import { useSidebarIndex } from "./useSidebarIndex";
import { visibleSessions } from "./project-navigation";

function SessionItem({ session, selected, canManage, mode }: {
  session: SessionNavigationItem; selected: boolean; canManage: boolean; mode: "api" | "fixture";
}) {
  const t = useT();
  const router = useRouter();
  const menu = useContextMenu();
  const mutations = useSessionMutations(session.projectId);
  const [renaming, setRenaming] = useState(false);
  const [title, setTitle] = useState(session.title);
  const diagnostics = useSessionDiagnostics(session.projectId, session.id);
  const { settings: interfaceSettings } = useInterfaceSettings();
  const isArchived = session.lifecycleStatus === "archived";
  const review = mode === "api" && !isArchived ? pendingReview(session) : undefined;
  const usage = interfaceSettings.show_run_usage && session.usage.totalTokens > 0
    ? ` · ${session.usage.totalTokens.toLocaleString()} tokens` : "";
  const sessionHref = `/projects/${encodeURIComponent(session.projectId)}/sessions/${encodeURIComponent(session.id)}${mode === "fixture" ? "?mode=demo" : ""}`;

  const copyLink = async () => {
    try {
      const fullUrl = typeof window !== "undefined" ? `${window.location.origin}${sessionHref}` : sessionHref;
      await navigator.clipboard.writeText(fullUrl);
      pushSuccess(t({ zh: "已复制会话链接", en: "Session link copied" }));
    } catch {
      pushError(t({ zh: "无法复制链接", en: "Could not copy link" }));
    }
  };

  const menuItems: ContextMenuItem[] = [];
  if (mode === "api" && canManage) {
    if (isArchived) {
      menuItems.push({
        label: t({ zh: "恢复会话", en: "Restore session" }),
        icon: <RotateCcw size={14} />,
        disabled: mutations.restore.isPending,
        onSelect: () => mutations.restore.mutate(session.id),
      });
    }
    menuItems.push({
      label: t({ zh: "重命名", en: "Rename" }),
      icon: <Pencil size={14} />,
      disabled: mutations.rename.isPending,
      onSelect: () => {
        setTitle(session.title);
        setRenaming(true);
      },
    });
    menuItems.push({
      label: t({ zh: "分叉研究 (Fork)", en: "Fork session" }),
      icon: <GitFork size={14} />,
      disabled: mutations.fork.isPending,
      onSelect: () => {
        mutations.fork.mutate(
          { sessionId: session.id },
          {
            onSuccess: (forked) => {
              router.push(`/projects/${encodeURIComponent(session.projectId)}/sessions/${encodeURIComponent(forked.id)}`);
            },
          },
        );
      },
    });
    menuItems.push({
      label: t({ zh: "复制链接", en: "Copy link" }),
      icon: <Link2 size={14} />,
      onSelect: () => void copyLink(),
    });
    if (session.source === "canonical" && session.capabilities.includes("drive")) {
      for (const { label, disabled, onSelect } of diagnostics) {
        menuItems.push({ label, icon: <FileArchive size={14} />, disabled, onSelect });
      }
    }
    if (!isArchived) {
      menuItems.push({
        label: t({ zh: "归档会话", en: "Archive session" }),
        icon: <Archive size={14} />,
        separatorBefore: true,
        disabled: mutations.archive.isPending,
        confirm: t({ zh: "归档「{name}」？有内容的会话会收进归档并可随时恢复，空会话会被直接移除。", en: "Archive '{name}'? Sessions with content are archived and can be restored; empty ones are removed." }, { name: session.title }),
        onSelect: () => mutations.archive.mutate(session.id, {
          onSuccess: () => {
            if (selected) router.replace(`/projects/${encodeURIComponent(session.projectId)}/chat`);
          },
        }),
      });
    }
    menuItems.push({
      label: t({ zh: "永久删除会话", en: "Delete session permanently" }),
      icon: <Trash2 size={14} />,
      separatorBefore: isArchived,
      danger: true,
      disabled: mutations.remove.isPending,
      confirm: t({ zh: "永久删除会话「{name}」及其所有对话和运行记录？此操作不可撤销。", en: "Permanently delete '{name}' and all its messages and runs? This cannot be undone." }, { name: session.title }),
      onSelect: () => mutations.remove.mutate(session.id, {
        onSuccess: () => {
          if (selected) router.replace(`/projects/${encodeURIComponent(session.projectId)}/chat`);
        },
      }),
    });
  } else {
    menuItems.push({
      label: t({ zh: "复制链接", en: "Copy link" }),
      icon: <Link2 size={14} />,
      onSelect: () => void copyLink(),
    });
  }

  return (
    <div className={cn("project-tree-session-row", selected && "is-selected")} data-menu-open={menu.at ? "true" : undefined}
      onContextMenu={menu.onContextMenu}>
      {renaming ? <form className="project-tree-session-rename" onSubmit={(event) => {
        event.preventDefault();
        const next = title.trim();
        if (!next) return;
        if (next === session.title) { setRenaming(false); return; }
        mutations.rename.mutate({ sessionId: session.id, title: next }, { onSuccess: () => setRenaming(false) });
      }}>
        <input autoFocus value={title} onChange={(event) => setTitle(event.target.value)}
          aria-label={t({ zh: "会话名称", en: "Session name" })}
          title={t({ zh: "Enter 保存，Esc 取消", en: "Enter to save, Esc to cancel" })}
          disabled={mutations.rename.isPending} onFocus={(event) => event.currentTarget.select()}
          onBlur={() => setRenaming(false)} onKeyDown={(event) => {
            if (event.key === "Escape") { event.preventDefault(); setRenaming(false); }
          }} />
      </form> : <Link
        href={review ? reviewSessionHref(session, review) : sessionHref}
        className="project-tree-session"
        aria-current={selected ? "page" : undefined}
        title={`${session.title} · ${session.execution.label}${usage}`}
      >
        {!review && session.execution.phase === "alive" && <i className="session-state-dot state-alive" data-waiting={session.execution.waitingOn?.kind} aria-hidden="true" />}
        <span>{session.title}</span>
        {review && <small className="project-tree-review-label">
          {t(review.kind === "permission" ? { zh: "待授权", en: "Approval needed" } : { zh: "待回复", en: "Needs reply" })}
        </small>}
      </Link>}
      {!renaming && <button type="button" className="project-tree-session-menu" aria-haspopup="menu" aria-expanded={Boolean(menu.at)}
        aria-label={t({ zh: "{name} 的会话菜单", en: "Session menu for {name}" }, { name: session.title })}
        onClick={(event) => { const rect = event.currentTarget.getBoundingClientRect(); menu.openAt(rect.left, rect.bottom); }}>
        <MoreHorizontal size={14} />
      </button>}
      <ContextMenu at={menu.at} onClose={menu.close} items={menuItems} />
    </div>
  );
}

function usePendingReviewAlerts(projectName: string, sessions: SessionNavigationItem[] | undefined,
                                selectedId: string, enabled: boolean) {
  const t = useT();
  const router = useRouter();
  const announced = useRef(new Map<string, { toastId?: string; system?: Notification }>());
  const initialized = useRef(false);
  useEffect(() => {
    if (!sessions) return;
    // The sidebar already shows outstanding requests on arrival. Alert only for
    // newly arriving ones, including a fresh question in the same session.
    const initial = !initialized.current;
    initialized.current = enabled;
    const alerts = useNotifications.getState();
    const active = new Set<string>();
    for (const session of sessions) {
      const pause = pendingReview(session);
      if (!pause) continue;
      const key = JSON.stringify([session.id, reviewPresentation(pause)]);
      if (!enabled) continue;
      active.add(key);
      const notice = announced.current.get(key);
      if (!document.hidden && (initial || session.id === selectedId)) {
        if (notice?.toastId) alerts.dismiss(notice.toastId);
        notice?.system?.close();
        announced.current.set(key, {});
        continue;
      }
      if (notice) continue;
      const href = reviewSessionHref(session, pause);
      const openReview = () => router.push(href);
      const title = t({ zh: "有事项需要你处理", en: "A decision needs your attention" });
      const text = t({ zh: "{project} / {session}", en: "{project} / {session}" }, { project: projectName, session: session.title });
      const toastId = alerts.push({
        kind: "info", title, text, ttl: 10000,
        action: { label: t({ zh: "查看待办", en: "Review" }), onClick: openReview },
      });
      let system: Notification | undefined;
      if (document.hidden && typeof Notification !== "undefined" && Notification.permission === "granted") {
        try {
          system = new Notification(title, { body: text, tag: key });
          system.onclick = () => { window.focus(); openReview(); system?.close(); };
        } catch {
          // The persistent label and in-app notice remain available in webviews
          // that expose the API but cannot deliver system notifications.
        }
      }
      announced.current.set(key, { toastId, system });
    }
    for (const [key, notice] of announced.current) {
      if (active.has(key)) continue;
      if (notice.toastId) alerts.dismiss(notice.toastId);
      notice.system?.close();
      announced.current.delete(key);
    }
  }, [enabled, projectName, router, selectedId, sessions, t]);
}

function ProjectBranch({ project, activeProjectId, selectedId, query, alertsEnabled,
  titleMatchAt, reviews, watchCollapsed }: {
  titleMatchAt: number; reviews?: SessionNavigationItem[];
  watchCollapsed: (id: string) => () => void;
  project: Project; activeProjectId: string; selectedId: string; query: string; alertsEnabled: boolean;
}) {
  const t = useT();
  const router = useRouter();
  const { user } = useAuth();
  const childrenId = useId();
  const [expanded, setExpanded] = useState(project.id === activeProjectId);
  const [watched, setWatched] = useState(project.id === activeProjectId);
  const [limit, setLimit] = useState(6);
  const [showArchived, setShowArchived] = useState(false);
  const [renamingProject, setRenamingProject] = useState(false);
  const [projectNameDraft, setProjectNameDraft] = useState(project.name);
  const menu = useContextMenu();
  const openProjectSettings = useSettingsModal((s) => s.openProjectSettings);
  const renameProject = useRenameProject();
  const archiveProject = useArchiveProject();
  const restoreProject = useRestoreProject();
  const deleteProject = useDeleteProject();
  const active = project.id === activeProjectId;
  const searching = !!query.trim();
  const open = expanded || searching;
  const mode = process.env.NEXT_PUBLIC_SESSION_MODE === "demo" ? "fixture" : "api";
  const projectMatches = project.name.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase());
  const watchesReviews = mode === "api" && (active || watched);
  const collapsedWatch = watchesReviews && !expanded && !active;
  useEffect(() => collapsedWatch ? watchCollapsed(project.id) : undefined,
    [collapsedWatch, project.id, watchCollapsed]);

  // Searching only expands the presentation. Hydrate actual matches as they
  // enter the sidebar viewport without creating new recurring subscriptions.
  const [inView, setInView] = useState(false);
  const observe = useCallback((row: HTMLElement | null) => {
    if (!row) return;
    const release = observeProjectCard(row, setInView);
    return () => { release?.(); setInView(false); };
  }, []);
  const candidate = projectMatches || titleMatchAt > 0 || mode === "fixture";
  const regular = active || expanded;
  const searchOnly = searching && candidate && !regular;
  const sessions = useProjectSessions(regular || searchOnly || collapsedWatch ? project.id : undefined, mode, {
    enabled: regular || (searchOnly && (inView || mode === "fixture")),
    refetchInterval: mode === "api" && regular ? 15000 : false,
    refetchInBackground: watchesReviews && alertsEnabled && regular,
  });
  const client = useQueryClient();
  const staleOffers = collapsedWatch && reviews && sessions.data && reviewsChanged(sessions.data, reviews);
  useEffect(() => {
    if (staleOffers) void client.invalidateQueries({
      queryKey: qk.sessions(project.id, mode), exact: true, refetchType: "none",
    });
  }, [client, project.id, mode, staleOffers]);
  // A changed aggregate key (another project collapsed) is briefly pending.
  // Never fall back to a superseded list and re-announce the same decision.
  const reviewRows = collapsedWatch ? reviews : sessions.isFetching ? undefined : sessions.data;
  usePendingReviewAlerts(project.name, reviewRows, selectedId, watchesReviews && alertsEnabled);
  const mutations = useSessionMutations(project.id);
  const canCreate = canStartSession(user, project, mode);
  const canArchive = canCreate;
  const canManageSettings = mode === "api" && Boolean(project.capabilities?.includes("manage_settings"));
  const canArchiveProject = mode === "api" && Boolean(project.can_archive);
  const root = `/projects/${encodeURIComponent(project.id)}`;
  const needle = projectMatches ? "" : query;
  const live = (sessions.data ?? []).filter((session) => session.lifecycleStatus !== "archived");
  const [pendingCount, setPendingCount] = useState(0);
  const count = mode === "api" ? reviewRows?.filter(pendingReview).length : 0;
  if (count !== undefined && count !== pendingCount) setPendingCount(count);
  const archived = (sessions.data ?? []).filter((session) => session.lifecycleStatus === "archived");
  const selectedArchived = archived.some((session) => session.id === selectedId);
  const rows = visibleSessions(live, selectedId, limit, needle);
  const archivedRows = visibleSessions(archived, selectedId, archived.length, needle);

  useEffect(() => {
    if (active) {
      setExpanded(true);
      setWatched(true);
    }
  }, [active]);

  const createSession = async () => {
    try {
      const created = await mutations.create.mutateAsync(t(NEW_SESSION_TITLE));
      setExpanded(true);
      router.push(`${root}/sessions/${encodeURIComponent(created.id)}`);
    } catch { /* The mutation presents its error and leaves the current session open. */ }
  };

  // Keep a new title match observable even when an older cached list has no
  // such row. Only the visible matches should request a replacement.
  const missingMatch = searching && !projectMatches && !(rows.length || archivedRows.length);
  const newerTitle = missingMatch && titleMatchAt > sessions.dataUpdatedAt;
  const { isFetching, isError, refetch } = sessions;
  useEffect(() => {
    if (newerTitle && (regular || inView) && !isFetching && !isError) void refetch();
  }, [newerTitle, regular, inView, isFetching, isError, refetch]);
  if (missingMatch && !newerTitle && (!candidate || sessions.data)) return null;

  const projectMenuItems: ContextMenuItem[] = [];
  if (canCreate) {
    projectMenuItems.push({
      label: t({ zh: "新建会话", en: "New session" }),
      icon: <Plus size={14} />,
      disabled: mutations.create.isPending,
      onSelect: () => void createSession(),
    });
  }
  if (canManageSettings && project.status !== "archived") {
    projectMenuItems.push({
      label: t({ zh: "重命名项目", en: "Rename project" }),
      icon: <Pencil size={14} />,
      disabled: renameProject.isPending,
      onSelect: () => {
        setProjectNameDraft(project.name);
        setRenamingProject(true);
      },
    });
  }
  projectMenuItems.push({
    label: t({ zh: "项目设置", en: "Project settings" }),
    icon: <SlidersHorizontal size={14} />,
    onSelect: () => openProjectSettings(project.id),
  });
  projectMenuItems.push({
    label: t(showArchived ? { zh: "隐藏已归档会话", en: "Hide archived sessions" } : { zh: "显示已归档会话", en: "Show archived sessions" }),
    icon: showArchived ? <EyeOff size={14} /> : <Eye size={14} />,
    separatorBefore: true,
    onSelect: () => { setExpanded(true); setShowArchived(!showArchived); },
  });
  if (canArchiveProject) {
    if (project.status === "archived") {
      projectMenuItems.push({
        label: t({ zh: "恢复项目", en: "Restore project" }),
        icon: <RotateCcw size={14} />,
        separatorBefore: true,
        disabled: restoreProject.isPending,
        onSelect: () => restoreProject.mutate(project.id),
      });
    } else {
      projectMenuItems.push({
        label: t({ zh: "归档项目", en: "Archive project" }),
        icon: <Archive size={14} />,
        separatorBefore: true,
        disabled: archiveProject.isPending,
        confirm: t({ zh: "归档项目「{name}」？归档后变为只读并停止后台任务，随时可恢复。", en: "Archive project '{name}'? It becomes read-only and can be restored anytime." }, { name: project.name }),
        onSelect: () => archiveProject.mutate(project.id),
      });
    }
  }
  if (canManageSettings) {
    projectMenuItems.push({
      label: t({ zh: "删除项目", en: "Delete project" }),
      icon: <Trash2 size={14} />,
      separatorBefore: !canArchiveProject,
      danger: true,
      disabled: deleteProject.isPending,
      confirm: t({ zh: "永久删除项目「{name}」及其所有会话、文件和产物？此操作不可撤销。", en: "Permanently delete project '{name}' and all its sessions, files and outputs? This cannot be undone." }, { name: project.name }),
      onSelect: () => deleteProject.mutate(project.id, {
        onSuccess: () => {
          if (active) router.push("/projects");
        },
      }),
    });
  }

  return (
    <section ref={searchOnly ? observe : undefined} className={cn("project-tree-branch", active && "is-active")}>
      <div className="project-tree-heading" data-menu-open={menu.at ? "true" : undefined} onContextMenu={menu.onContextMenu}>
        <button type="button" className="project-tree-disclosure" aria-expanded={open} aria-controls={childrenId}
          aria-label={t({ zh: "展开或收起 {name}", en: "Expand or collapse {name}" }, { name: project.name })}
          onClick={() => setExpanded(!open)}><ChevronRight size={13} className={open ? "is-open" : ""} /></button>
        {renamingProject ? (
          <form
            className="project-tree-project-rename"
            onSubmit={(event) => {
              event.preventDefault();
              const next = projectNameDraft.trim();
              if (!next) return;
              if (next === project.name) { setRenamingProject(false); return; }
              renameProject.mutate({ id: project.id, name: next }, { onSuccess: () => setRenamingProject(false) });
            }}
          >
            <input
              autoFocus
              value={projectNameDraft}
              onChange={(event) => setProjectNameDraft(event.target.value)}
              aria-label={t({ zh: "项目名称", en: "Project name" })}
              title={t({ zh: "Enter 保存，Esc 取消", en: "Enter to save, Esc to cancel" })}
              disabled={renameProject.isPending}
              onFocus={(event) => event.currentTarget.select()}
              onBlur={() => setRenamingProject(false)}
              onKeyDown={(event) => {
                if (event.key === "Escape") { event.preventDefault(); setRenamingProject(false); }
              }}
            />
          </form>
        ) : (
          <Link href={`${root}/chat`} className="project-tree-name" title={project.name} onClick={() => setExpanded(true)}>{project.name}</Link>
        )}
        {!open && !renamingProject && pendingCount > 0 && (
          <small className="project-tree-review-label">
            {t({ zh: "{count} 项待处理", en: "{count} pending" }, { count: pendingCount })}
          </small>
        )}
        {!renamingProject && (
          <div className="project-tree-actions">
            {canCreate && <button type="button" onClick={() => void createSession()} disabled={mutations.create.isPending}
              aria-label={t({ zh: "在 {name} 新建会话", en: "New session in {name}" }, { name: project.name })}>
              {mutations.create.isPending ? <Loader2 size={13} className="spin" /> : <Plus size={13} />}
            </button>}
            <button type="button" aria-haspopup="menu" aria-expanded={Boolean(menu.at)} aria-label={t({ zh: "{name} 的项目菜单", en: "Project menu for {name}" }, { name: project.name })}
              onClick={(event) => { const rect = event.currentTarget.getBoundingClientRect(); menu.openAt(rect.left, rect.bottom); }}>
              <MoreHorizontal size={14} />
            </button>
          </div>
        )}
      </div>
      <ContextMenu at={menu.at} onClose={menu.close} items={projectMenuItems} />
      {open && <div className="project-tree-sessions" id={childrenId}>
        {sessions.isLoading && !sessions.data && <p className="project-tree-message">{t({ zh: "加载会话…", en: "Loading sessions…" })}</p>}
        {sessions.isError && <button type="button" className="project-tree-more" onClick={() => void sessions.refetch()}>{t({ zh: "加载失败，点击重试", en: "Could not load. Retry" })}</button>}
        {rows.map((session) => <SessionItem key={session.id} session={session} selected={active && session.id === selectedId} canManage={canArchive} mode={mode} />)}
        {!query.trim() && live.length > rows.length && <button type="button" className="project-tree-more" onClick={() => setLimit(limit + 12)}>{t({ zh: "显示更多会话", en: "Show more sessions" })}</button>}
        {(showArchived || selectedArchived || Boolean(query.trim())) && archivedRows.length > 0 && <>
          <span className="project-tree-archived-label">{t({ zh: "已归档", en: "Archived" })}</span>
          {archivedRows.map((session) => <SessionItem key={session.id} session={session} selected={active && session.id === selectedId} canManage={canArchive} mode={mode} />)}
        </>}
        {canCreate && sessions.data && live.length === 0 && !(showArchived || selectedArchived || query.trim()) && (
          <button type="button" className="project-tree-more" onClick={() => void createSession()} disabled={mutations.create.isPending}>
            {t({ zh: "新建会话", en: "New session" })}
          </button>
        )}
      </div>}
    </section>
  );
}

export function ProjectTree() {
  const t = useT();
  const notificationSettings = useNotificationSettings().data;
  const alertsEnabled = Boolean(notificationSettings?.decision_required
    && notificationSettings.delivery_capabilities.includes("in_app"));
  const projects = useProjects();
  const activeProjectId = useProjectId();
  const selectedId = useSessionId();
  const missingActive = Boolean(activeProjectId && projects.data && !projects.data.some((project) => project.id === activeProjectId));
  const activeProject = useProject(missingActive ? activeProjectId : undefined);
  const [searching, setSearching] = useState(false);
  const [query, setQuery] = useState("");
  const all = [...(projects.data ?? []), ...(activeProject.data ? [activeProject.data] : [])];
  const visible = all.filter((project) => project.status !== "archived" || project.id === activeProjectId);
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());
  const watchCollapsed = useCallback((id: string) => {
    setCollapsed(prev => new Set(prev).add(id));
    return () => setCollapsed(prev => {
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
  }, []);
  const index = useSidebarIndex(visible, collapsed, query, alertsEnabled);
  return (
    <nav className="project-tree" aria-label={t({ zh: "项目和会话", en: "Projects and sessions" })} data-tour="research">
      <div className="project-tree-section-heading">
        <Link href="/projects" data-tour="projects">{t({ zh: "项目", en: "Projects" })}</Link>
        <span>
          <button type="button" aria-label={t({ zh: "搜索项目和会话", en: "Search projects and sessions" })} aria-expanded={searching}
            onClick={() => { setSearching(!searching); setQuery(""); }}>{searching ? <X size={13} /> : <Search size={13} />}</button>
          <Link href="/projects?create=1" aria-label={t({ zh: "新建项目", en: "New project" })}><Plus size={14} /></Link>
        </span>
      </div>
      {searching && <input className="project-tree-search" autoFocus type="search" value={query} onChange={(event) => setQuery(event.target.value)}
        placeholder={t({ zh: "搜索项目和会话…", en: "Search projects and sessions…" })} aria-label={t({ zh: "搜索项目和会话", en: "Search projects and sessions" })} />}
      {projects.isLoading && <p className="project-tree-message">{t({ zh: "加载项目…", en: "Loading projects…" })}</p>}
      {projects.isError && <button type="button" className="project-tree-more" onClick={() => void projects.refetch()}>{t({ zh: "项目加载失败，重试", en: "Could not load projects. Retry" })}</button>}
      {projects.data && visible.length === 0 && <Link href="/projects?create=1" className="project-tree-more">{t({ zh: "创建第一个项目", en: "Create your first project" })}</Link>}
      <div className="project-tree-results">
      {visible.map((project) => <ProjectBranch key={project.id} project={project} activeProjectId={activeProjectId} selectedId={selectedId} query={query} alertsEnabled={alertsEnabled}
        titleMatchAt={index.matches.get(project.id) ?? 0} watchCollapsed={watchCollapsed}
        reviews={index.pending.get(project.id)} />)}
      {index.loading && <p className="project-tree-message">{t({ zh: "正在搜索会话…", en: "Searching sessions…" })}</p>}
      {index.failed && <button type="button" className="project-tree-more" onClick={() => void index.retry()}>
        {t({ zh: "搜索失败，点击重试", en: "Search failed. Retry" })}</button>}
      {query.trim() && !index.loading && !index.failed && <p className="project-tree-no-results">{t({ zh: "没有匹配的项目或会话", en: "No matching projects or sessions" })}</p>}
      </div>
      {all.some((project) => project.status === "archived" && project.id !== activeProjectId) && <Link href="/projects" className="project-tree-more">{t({ zh: "查看已归档项目", en: "View archived projects" })}</Link>}
    </nav>
  );
}
