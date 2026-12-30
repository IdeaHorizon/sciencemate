"use client";

import Link from "next/link";
import { projectToolHref } from "@/features/research-state/lib/research-session";
import { ArrowUpRight } from "lucide-react";
import { ProjectFileTree } from "./ProjectFileTree";
import { useT } from "@/shared/i18n";
import { useWorkspacePanel } from "@/stores/workspace-panel";

export function SessionFilesPanel({
  projectId,
  sessionId,
  active,
  onOpenFile,
}: {
  projectId: string;
  sessionId: string;
  active: boolean;
  onOpenFile: (path: string) => void;
}) {
  const t = useT();
  const closePanel = useWorkspacePanel(state => state.close);
  const popout = t({ zh: "打开完整文件页", en: "Open full files view" });
  return (
    <ProjectFileTree
      projectId={projectId}
      sessionId={sessionId}
      active={active}
      onOpenFile={onOpenFile}
      action={
        <Link
          href={projectToolHref(projectId, "files", sessionId)}
          onNavigate={closePanel}
          className="workspace-drawer-popout"
          title={popout}
          aria-label={popout}
        >
          <ArrowUpRight size={16} aria-hidden="true" />
        </Link>
      }
    />
  );
}
