"use client";

import Link from "next/link";
import { projectToolHref } from "@/features/research-state/lib/research-session";
import { ArrowUpRight } from "lucide-react";
import { ProjectFileTree } from "./ProjectFileTree";
import { useT } from "@/shared/i18n";

export function SessionFilesPanel({
  projectId,
  sessionId,
  onOpenFile,
}: {
  projectId: string;
  sessionId: string;
  onOpenFile: (path: string) => void;
}) {
  const t = useT();
  return (
    <section className="workspace-drawer-pane" aria-label={t({ zh: "项目文件", en: "Project files" })}>
      <header className="workspace-drawer-head">
        <div>
          <h2>{t({ zh: "项目文件", en: "Project files" })}</h2>
          <p>{t({ zh: "点击任意文件即可在右侧直接预览。", en: "Click any file to preview it directly in this panel." })}</p>
        </div>
        <Link
          href={projectToolHref(projectId, "files", sessionId)}
          className="workspace-drawer-popout"
          title={t({ zh: "打开完整文件页", en: "Open full files view" })}
          aria-label={t({ zh: "打开完整文件页", en: "Open full files view" })}
        >
          <ArrowUpRight size={14} />
        </Link>
      </header>
      <div className="workspace-drawer-scroll">
        <ProjectFileTree projectId={projectId} sessionId={sessionId} onOpenFile={onOpenFile} />
      </div>
    </section>
  );
}
