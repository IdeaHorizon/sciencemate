"use client";

import { Suspense } from "react";
import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { projectToolHref, projectToolSession } from "@/features/research-state/lib/research-session";
import { useSessionId } from "@/shared/routing/route-params";
import { Archive, BookMarked, FlaskConical, FolderTree, Target } from "lucide-react";
import { useProject } from "../hooks/useProjects";
import { projectIdentity } from "../lib/project-identity";
import { useProjectHeaderSlot } from "./ProjectHeaderContext";
import {
  FILES_TAB_ID,
  MEMORY_TAB_ID,
  OUTPUTS_TAB_ID,
  PROGRESS_TAB_ID,
  useWorkspacePanel,
} from "@/stores/workspace-panel";
import { useLanguage, useT } from "@/shared/i18n";
import { cn } from "@/shared/ui";

const DRAWER_TAB_FOR_ROUTE: Record<string, string | undefined> = {
  files: FILES_TAB_ID,
  outputs: OUTPUTS_TAB_ID,
  "research-state": PROGRESS_TAB_ID,
  memory: MEMORY_TAB_ID,
};

export function ProjectToolbar({ projectId }: { projectId: string }) {
  return <Suspense fallback={null}><ToolbarContent projectId={projectId} /></Suspense>;
}

function ToolbarContent({ projectId }: { projectId: string }) {
  const t = useT();
  const language = useLanguage();
  const pathname = usePathname() ?? "";
  const query = useSearchParams();
  const sessionId = useSessionId() || projectToolSession(query);
  const project = useProject(projectId);
  const slot = useProjectHeaderSlot();
  const panelOpen = useWorkspacePanel((state) => state.open);
  const activePanelTab = useWorkspacePanel((state) => state.activeTabId);
  const returnPanelTab = useWorkspacePanel((state) => state.returnTabId);
  const togglePanelTab = useWorkspacePanel((state) => state.toggleTab);
  const closePanel = useWorkspacePanel((state) => state.close);
  const identity = projectIdentity(project.data, { loading: project.isLoading, error: project.isError }, language);
  const root = `/projects/${encodeURIComponent(projectId)}`;
  const hasSessionHeader = Boolean(slot?.hasSessionHeader);
  const drawerEnabled = Boolean(slot?.drawerEnabled);
  const effectivePanelSection = activePanelTab.startsWith("file:") ? returnPanelTab : activePanelTab;
  const drawerShowsProjectTool = drawerEnabled && panelOpen && (
    effectivePanelSection === FILES_TAB_ID
    || effectivePanelSection === OUTPUTS_TAB_ID
    || effectivePanelSection === PROGRESS_TAB_ID
    || effectivePanelSection === MEMORY_TAB_ID
  );
  const tabs = [
    { id: "chat", label: { zh: "对话", en: "Chat" }, icon: FlaskConical, active: drawerEnabled ? !drawerShowsProjectTool : /\/(sessions\/[^/]+|chat|research)$/.test(pathname) },
    { id: "files", label: { zh: "文件", en: "Files" }, icon: FolderTree, active: drawerEnabled ? (panelOpen && effectivePanelSection === FILES_TAB_ID) : pathname.startsWith(`${root}/files`) },
    { id: "outputs", label: { zh: "成果", en: "Outputs" }, icon: Archive, active: drawerEnabled ? (panelOpen && effectivePanelSection === OUTPUTS_TAB_ID) : pathname.startsWith(`${root}/outputs`) },
    { id: "research-state", label: { zh: "进展", en: "Progress" }, icon: Target, active: drawerEnabled ? (panelOpen && effectivePanelSection === PROGRESS_TAB_ID) : pathname.startsWith(`${root}/research-state`) },
    { id: "memory", label: { zh: "记忆", en: "Memory" }, icon: BookMarked, active: drawerEnabled ? (panelOpen && effectivePanelSection === MEMORY_TAB_ID) : pathname.startsWith(`${root}/memory`) },
  ];
  return (
    <header
      ref={slot?.setHost}
      className={cn("project-workspace-toolbar", hasSessionHeader && "has-session-header")}
    >
      {!hasSessionHeader && (
        <div className="project-workspace-identity" title={`${identity.name} · ${identity.meta}`}>
          <strong>{identity.name}</strong>
        </div>
      )}
      <nav className="project-workspace-nav" aria-label={t({ zh: "项目工具", en: "Project tools" })}>
        {tabs.map(({ id, label, icon: Icon, active }) => (
          <Link
            key={id}
            href={projectToolHref(projectId, id, sessionId)}
            data-tour={id}
            className={cn("project-workspace-tool", active && "is-active")}
            aria-current={active ? "page" : undefined}
            onClick={(event) => {
              if (!drawerEnabled || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
              event.preventDefault();
              if (id === "chat") {
                closePanel();
                return;
              }
              const drawerTab = DRAWER_TAB_FOR_ROUTE[id];
              if (drawerTab) togglePanelTab(drawerTab);
            }}
          >
            <Icon size={13} /><span>{t(label)}</span>
          </Link>
        ))}
      </nav>
    </header>
  );
}
