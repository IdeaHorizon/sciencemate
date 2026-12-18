"use client";

import Link from "next/link";
import { ArrowUpRight } from "lucide-react";
import { projectToolHref } from "@/features/research-state/lib/research-session";
import { ProjectMemoryView } from "@/features/memory/components/ProjectMemoryView";
import { useT } from "@/shared/i18n";

export function SessionMemoryPanel({ projectId, sessionId }: { projectId: string; sessionId: string }) {
  const t = useT();
  return (
    <section className="workspace-drawer-pane" aria-label={t({ zh: "项目记忆", en: "Project memory" })}>
      <header className="workspace-drawer-head">
        <div>
          <h2>{t({ zh: "项目记忆", en: "Project memory" })}</h2>
          <p>{t({ zh: "项目中沉淀的决策与发现（MEMORY.md）。", en: "Decisions and findings gathered in MEMORY.md." })}</p>
        </div>
        <Link
          href={projectToolHref(projectId, "memory", sessionId)}
          className="workspace-drawer-popout"
          title={t({ zh: "打开完整记忆页", en: "Open full memory view" })}
          aria-label={t({ zh: "打开完整记忆页", en: "Open full memory view" })}
        >
          <ArrowUpRight size={14} />
        </Link>
      </header>
      <div className="workspace-drawer-scroll">
        <ProjectMemoryView projectId={projectId} sessionId={sessionId} />
      </div>
    </section>
  );
}
