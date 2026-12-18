"use client";

import { FeedbackButton } from "@/features/feedback/FeedbackButton";
import { outputTarget } from "@/features/feedback/report";

import { useMemo } from "react";
import { FileText, FlaskConical, Image as ImageIcon, Package, Snowflake } from "lucide-react";

import { WorkspacePanelHost } from "@/features/file-preview/components/WorkspacePanelHost";
import { useProjectTruthSession } from "@/features/research-state/hooks/useProjectTruthSession";
import type { CatalogEntry, CatalogTier } from "@/lib/api";
import { useWorkspacePanel } from "@/stores/workspace-panel";

import { useProjectCatalog } from "../hooks/useCatalog";
import { artifactKindLabel } from "../lib/kind-label";
import { TIER_ORDER, groupByTier } from "../lib/group-by-tier";
import { OUTPUT_STATUS_LABEL, outputStatus } from "../lib/output-status";
import { nodeDisplayName } from "@/features/execution/lib/display-names";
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

const TIER_HINT: Record<CatalogTier, Phrase> = {
  deliverable: { zh: "已交付的论文、图、预注册和结果数据；草稿与待补研究状态单独标明。", en: "Delivered papers, figures, pre-registrations and result data; draft and research gaps are labeled." },
  output: { zh: "还没定稿的成果，以及作为证据使用的材料。", en: "Outputs not yet finalized, and material used as evidence." },
  working: { zh: "研究过程中自动生成的记录、快照和日志，一般不需要查看。", en: "Records, snapshots and logs generated automatically during research. You usually don't need to open these." },
};

function iconFor(entry: CatalogEntry) {
  if (entry.kind === "figure") return ImageIcon;
  if (entry.kind.includes("results") || entry.kind.includes("experiment")) return FlaskConical;
  if (entry.files.some((path) => /\.(zip|tar|gz)$/i.test(path))) return Package;
  return FileText;
}

export function ProjectOutputsView({ projectId, sessionId: requestedId }: { projectId: string; sessionId?: string }) {
  const t = useT();
  const workspace = useProjectTruthSession(projectId, requestedId);
  const sessionId = workspace.sessionId ?? "";
  const catalog = useProjectCatalog(projectId, sessionId, !workspace.isLoading);
  const openFile = useWorkspacePanel((state) => state.openFile);

  const grouped = useMemo(
    () => groupByTier(catalog.data?.entries ?? []),
    [catalog.data],
  );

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
          {TIER_ORDER.map((tier) => (
            <TierSection
              projectId={projectId} sessionId={sessionId}
              key={tier}
              tier={tier}
              entries={grouped[tier]}
              onOpenFile={(path) => openFile({ projectId, sessionId, path })}
            />
          ))}
        </div>
      )}
    </WorkspacePanelHost>
  );
}

function TierSection({
  tier,
  entries,
  onOpenFile,
  projectId, sessionId,
}: {
  projectId: string; sessionId: string;
  tier: CatalogTier;
  entries: CatalogEntry[];
  onOpenFile: (path: string) => void;
}) {
  const t = useT();
  if (entries.length === 0 && tier === "working") return null;
  // 交付物默认展开：那是用户来这一页要看的东西。过程文件默认收起。
  const open = tier !== "working";
  return (
    <details className={`project-outputs-tier is-${tier}`} open={open}>
      <summary>
        <span>{t(TIER_LABEL[tier])}</span>
        <small>{entries.length}</small>
      </summary>
      <p className="project-outputs-hint">{t(TIER_HINT[tier])}</p>
      {entries.length === 0 ? (
        <p className="muted">{t({ zh: "这一组还没有内容。", en: "Nothing here yet." })}</p>
      ) : (
        <ul className="project-outputs-list">
          {entries.map((entry) => (
            <OutputRow projectId={projectId} sessionId={sessionId} key={entry.recordPath} entry={entry} onOpenFile={onOpenFile} />
          ))}
        </ul>
      )}
    </details>
  );
}

function OutputRow({
  entry,
  onOpenFile,
  projectId, sessionId,
}: {
  projectId: string; sessionId: string;
  entry: CatalogEntry;
  onOpenFile: (path: string) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const Icon = iconFor(entry);
  const kind = artifactKindLabel(entry.kind, lang);
  const status = outputStatus(entry);
  return (
    <li className="project-outputs-row">
      <Icon size={14} />
      <div className="project-outputs-identity">
        <strong>{entry.name}</strong>
        <small>
          {kind} · v{entry.version}
          {entry.ownerNode ? ` · ${nodeDisplayName(entry.ownerNode, lang)}` : ""}
          {status !== "working" ? ` · ${t(OUTPUT_STATUS_LABEL[status])}` : ""}
        </small>
      </div>
      {status === "finalized" && <Snowflake size={12} className="project-outputs-frozen" />}
      <div className="project-outputs-files">
        {/* 点得开的东西排在前面（后端已按可呈现性排过序）。记录本身放最后 ——
            用户要的是论文，不是那份 JSON 信封。 */}
        {entry.files.map((path) => (
          <button key={path} type="button" onClick={() => onOpenFile(path)} title={path}>
            {path.split("/").pop()}
          </button>
        ))}
        <button
          type="button"
          className="is-record"
          onClick={() => onOpenFile(entry.recordPath)}
          title={entry.recordPath}
        >{t({ zh: "记录", en: "Record" })}</button>
        <FeedbackButton target={outputTarget(projectId, sessionId, entry)} />
      </div>
    </li>
  );
}
