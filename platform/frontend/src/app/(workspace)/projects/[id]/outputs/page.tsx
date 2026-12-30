"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { ProjectOutputsView } from "@/features/catalog/components/ProjectOutputsView";
import { useProjectId } from "@/shared/routing/route-params";
import { useT } from "@/shared/i18n";

export default function ProjectOutputsPage() {
  return <Suspense fallback={null}><ProjectOutputsContent /></Suspense>;
}

function ProjectOutputsContent() {
  const sessionId = useSearchParams().get("sessionId") || undefined;
  const t = useT();
  // 从地址栏读，不从服务端 params 读：静态导出下后者永远是占位段 `_`。
  const projectId = useProjectId();
  return (
    // page-fills-height：右栏要能撑满窗口高度，否则一份 11 页的 PDF 只露一条。
    <div className="page page-fills-height project-outputs-page">
      <header className="page-header">
        <div>
          <h1 className="page-title">{t({ zh: "研究成果", en: "Research outputs" })}</h1>
          <p className="page-subtitle">
            {t({
              zh: "点击成果名称或文件预览内容。日志和快照收在「过程文件」中。",
              en: "Open an output or file to preview it. Find logs and snapshots under Working files.",
            })}
          </p>
        </div>
      </header>
      <ProjectOutputsView projectId={projectId} sessionId={sessionId} />
    </div>
  );
}
