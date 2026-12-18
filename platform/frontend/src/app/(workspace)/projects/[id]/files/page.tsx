"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { ProjectFilesView } from "@/features/sessions/components/ProjectFilesView";
import { useProjectId } from "@/shared/routing/route-params";
import { useT } from "@/shared/i18n";

export default function ProjectFilesPage() {
  return <Suspense fallback={null}><ProjectFilesContent /></Suspense>;
}

function ProjectFilesContent() {
  const sessionId = useSearchParams().get("sessionId") || undefined;
  const t = useT();
  const projectId = useProjectId();
  // 从地址栏读，不从服务端 params 读：静态导出下后者永远是占位段 `_`。
  return (
    // page-fills-height：右栏要能撑满窗口高度。`.page` 默认是块级、高度跟着
    // 内容走，于是右栏塌成内容高 —— 一份 11 页的 PDF 只露出 420px 的一条。
    // 会话页没这个问题（那条路由自己是 grid + height:100%），所以这条只加在
    // 需要它的页面上，不去动所有 `.page`。
    <div className="page page-fills-height">
      <header className="page-header">
        <div>
          <h1 className="page-title">{t({ zh: "项目文件", en: "Project files" })}</h1>
          <p className="page-subtitle">
            {t({
              zh: "这里列出当前工作区的文件。回到会话可以查看本轮改动或添加文件。",
              en: "Files in this workspace. Return to the session to review changes or add files.",
            })}
          </p>
        </div>
      </header>
      <ProjectFilesView projectId={projectId} sessionId={sessionId} />
    </div>
  );
}
