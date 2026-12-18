"use client";

import Link from "next/link";
import { ArrowUpRight } from "lucide-react";
import { projectToolHref } from "@/features/research-state/lib/research-session";
import { ResearchStateView } from "@/features/research-state/components/ResearchStateView";
import { useT } from "@/shared/i18n";

export function SessionProgressPanel({ projectId, sessionId }: { projectId: string; sessionId: string }) {
  const t = useT();
  return (
    <section className="workspace-drawer-pane" aria-label={t({ zh: "研究进展", en: "Research progress" })}>
      <header className="workspace-drawer-head">
        <div>
          <h2>{t({ zh: "研究进展", en: "Research progress" })}</h2>
          <p>{t({ zh: "假说状态、判定依据与下一步计划。", en: "Hypothesis status, evidence and next steps." })}</p>
        </div>
        <Link
          href={projectToolHref(projectId, "research-state", sessionId)}
          className="workspace-drawer-popout"
          title={t({ zh: "打开完整进展页", en: "Open full progress view" })}
          aria-label={t({ zh: "打开完整进展页", en: "Open full progress view" })}
        >
          <ArrowUpRight size={14} />
        </Link>
      </header>
      <div className="workspace-drawer-scroll">
        <ResearchStateView projectId={projectId} sessionId={sessionId} />
      </div>
    </section>
  );
}
