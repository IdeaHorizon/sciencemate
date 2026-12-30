"use client";

import { FeedbackButton } from "@/features/feedback/FeedbackButton";
import { outputTarget } from "@/features/feedback/report";

import { useMemo, useState } from "react";
import { ChevronDown } from "lucide-react";
import { WorkspaceFileIcon } from "@/shared/icons/WorkspaceFileIcon";

import { WorkspacePanelHost } from "@/features/file-preview/components/WorkspacePanelHost";
import { useProjectTruthSession } from "@/features/research-state/hooks/useProjectTruthSession";
import type { CatalogEntry, CatalogTier } from "@/lib/api";
import { useWorkspacePanel } from "@/stores/workspace-panel";

import { useProjectCatalog } from "../hooks/useCatalog";
import { artifactKindLabel } from "../lib/kind-label";
import { TIER_ORDER, groupByTier } from "../lib/group-by-tier";
import { matchesOutput } from "../lib/session-outputs";
import { OutputDetails, OutputSearch, type OutputProps } from "./OutputDetails";
import { useT, type Phrase, useLanguage } from "@/shared/i18n";

/**
 * 「研究成果」—— 这个项目做出了什么，一页答完。
 *
 * ## 为什么需要它（wangd 2026-09-09）
 *
 * 「这个文件管理系统很混乱，比如每个节点一大堆没用的 log。」
 *
 * 在此之前，"这个项目产出了什么"有六个地方各自回答，同一篇论文可能出现在
 * 三处、各有各的名字，也可能一处都没有。而用户要找的东西——那篇论文——被
 * 埋在几百件框架内务中间：一个真项目上量过，264 件产物里 206 件是
 * `compression_log` / `latex_build_receipt` / `visual_*` 这类收据和快照。
 *
 * ## 单位是**对象**，不是文件
 *
 * 一篇论文 = 一行：有版本、冻没冻、它编出来的 PDF 就挂在那一行上，点开就看。
 * 让用户去目录树里翻、还得知道它叫 `paper/latex_build/…/main_clean.pdf`，
 * 正是这次要修的毛病。文件树仍在（「Project files」），那是调试视图。
 *
 * ## 分层是排序，不是过滤
 *
 * 「过程文件」默认收起但**照样列出来** —— 少列一条，用户就会以为那件东西
 * 不存在。看不见的东西没法被审计。
 */

const TIER_LABEL: Record<CatalogTier, Phrase> = {
  deliverable: { zh: "交付物", en: "Deliverables" },
  output: { zh: "其他成果", en: "Other outputs" },
  working: { zh: "过程文件", en: "Working files" },
};

export function ProjectOutputsView({ projectId, sessionId: requestedId }: { projectId: string; sessionId?: string }) {
  const t = useT();
  const workspace = useProjectTruthSession(projectId, requestedId);
  const sessionId = workspace.sessionId ?? "";
  const catalog = useProjectCatalog(projectId, sessionId, !workspace.isLoading);
  const openFile = useWorkspacePanel((state) => state.openFile);

  const [query, setQuery] = useState("");
  const grouped = useMemo(
    () => groupByTier(catalog.data?.entries ?? []),
    [catalog.data],
  );

  const searching = Boolean(query.trim());
  const results = TIER_ORDER.map(tier => ({
    tier, entries: searching ? grouped[tier].filter(entry => matchesOutput(entry, query)) : grouped[tier],
  }));
  const count = results.reduce((sum, group) => sum + group.entries.length, 0);
  return (
    <WorkspacePanelHost projectId={projectId} mainClassName="project-outputs-main">
      {workspace.isLoading || (catalog.isLoading && !catalog.data) ? (
        <p className="muted">{t({ zh: "正在加载研究成果…", en: "Loading research outputs…" })}</p>
      ) : catalog.error ? (
        <p className="muted">{t({ zh: "无法加载研究成果：{detail}", en: "Couldn't load research outputs: {detail}" }, { detail: String((catalog.error as Error).message) })}</p>
      ) : (catalog.data?.entries.length ?? 0) === 0 ? (
        <p className="muted">{t({ zh: "还没有研究成果。助手在会话中生成成果后，会显示在这里。", en: "No research outputs yet. Outputs the assistant creates in a session will appear here." })}</p>
      ) : (
        <div className="project-outputs">
          <div className="project-outputs-tools">
            <OutputSearch query={query} onChange={setQuery} />
            <span role="status">{t({ zh: "共 {n} 项", en: "Items: {n}" }, { n: count })}</span>
          </div>
          {!count && <p className="session-outputs-empty">
            {t({ zh: "没有匹配的成果。", en: "No matching outputs." })}
            <button type="button" onClick={() => setQuery("")}>{t({ zh: "清除搜索", en: "Clear search" })}</button>
          </p>}
          {results.map(({ tier, entries }) => (
            <TierSection
              projectId={projectId} sessionId={sessionId}
              key={tier}
              tier={tier}
              entries={entries} searching={searching}
              onOpenFile={(path) => openFile({ projectId, sessionId, path })}
            />
          ))}
        </div>
      )}
    </WorkspacePanelHost>
  );
}

function TierSection({
  tier, entries, searching, onOpenFile, projectId, sessionId,
}: Omit<OutputProps, "entry"> & {
  tier: CatalogTier;
  entries: CatalogEntry[];
  searching: boolean;
}) {
  const t = useT();
  if (!entries.length) return null;
  const open = tier !== "working" || searching;
  return (
    <details className={`project-outputs-tier is-${tier}`} open={open}>
      <summary><ChevronDown size={16} aria-hidden />{t(TIER_LABEL[tier])}<small>{entries.length}</small></summary>
      <ul className="project-outputs-list">
        {entries.map((entry) => (
          <OutputRow projectId={projectId} sessionId={sessionId} key={entry.recordPath} entry={entry} onOpenFile={onOpenFile} />
        ))}
      </ul>
    </details>
  );
}

function OutputRow(props: OutputProps) {
  const { entry, onOpenFile, projectId, sessionId } = props;
  const t = useT();
  const lang = useLanguage();
  return (
    <li className="project-outputs-row">
      <OutputDetails {...props} kind={artifactKindLabel(entry.kind, lang)} />
      <div className="output-actions">
        {entry.files.map((path) => (
          <button className="output-file" key={path} type="button" onClick={() => onOpenFile(path)} title={path}>
            <WorkspaceFileIcon path={path} /><span>{path.split("/").pop()}</span>
          </button>
        ))}
        {entry.recordPath && <button type="button" className="output-record"
          onClick={() => onOpenFile(entry.recordPath)} title={entry.recordPath}>
          {t({ zh: "记录", en: "Record" })}
        </button>}
        <FeedbackButton compact target={outputTarget(projectId, sessionId, entry)} />
      </div>
    </li>
  );
}
