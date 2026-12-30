"use client";

import { CheckCircle2, Search } from "lucide-react";
import { nodeDisplayName } from "@/features/execution/lib/display-names";
import { InlineWorkspaceImage } from "@/features/file-preview/components/InlineWorkspaceImage";
import { looksLikeImagePath, workspaceTargetOf } from "@/features/file-preview/lib/workspace-target";
import { useProjectCardVisibility } from "@/features/projects/hooks/useProjectCardVisibility";
import type { CatalogEntry } from "@/lib/api";
import { useLanguage, useT } from "@/shared/i18n";
import { WorkspaceFileIcon } from "@/shared/icons/WorkspaceFileIcon";
import { OUTPUT_STATUS_LABEL, outputStatus } from "../lib/output-status";
import { outputPaths } from "../lib/session-outputs";

export type OutputProps = {
  projectId: string;
  sessionId: string;
  entry: CatalogEntry;
  onOpenFile: (path: string) => void;
};

export function OutputSearch({ query, onChange }: { query: string; onChange: (query: string) => void }) {
  const t = useT();
  return (
    <label className="output-search">
      <Search size={15} aria-hidden />
      <input type="search" value={query} onChange={(event) => onChange(event.target.value)}
        aria-label={t({ zh: "搜索成果", en: "Search outputs" })}
        placeholder={t({ zh: "搜索名称或文件…", en: "Search names or files…" })} />
    </label>
  );
}

// Subscribe only while the figure is visible. A closed group can hold hundreds of files.
function FigurePreview({ projectId, sessionId, entry, path, onOpenFile }: OutputProps & { path: string }) {
  const { rowRef, visible } = useProjectCardVisibility<HTMLDivElement>();
  return (
    <div className="output-figure" ref={rowRef}>
      {visible && <InlineWorkspaceImage projectId={projectId} sessionId={sessionId}
        path={path} alt={entry.name || path} onOpen={onOpenFile} />}
    </div>
  );
}

export function OutputDetails({ kind, ...props }: OutputProps & { kind: string }) {
  const { entry, onOpenFile } = props;
  const lang = useLanguage();
  const t = useT();
  const status = outputStatus(entry);
  const saved = status === "finalized";
  const date = new Date(saved ? entry.frozenAt : entry.createdAt);
  const primary = outputPaths(entry)[0];
  const image = entry.tier !== "working" && entry.files.find(path =>
    workspaceTargetOf(path) === path && looksLikeImagePath(path));
  const label = entry.name || kind;

  return (
    <div className="output-details">
      <WorkspaceFileIcon path={primary || ""} size={22} />
      {image && <FigurePreview {...props} path={image} />}
      <div className="output-identity">
        <h4>{primary
          ? <button type="button" title={primary} onClick={() => onOpenFile(primary)}>{label}</button>
          : label}</h4>
        <p className="output-provenance">
          {kind} · v{entry.version}
          {entry.ownerNode && <> · {nodeDisplayName(entry.ownerNode, lang)}</>}
        </p>
        <div className="output-meta">
          <span className={saved ? "is-saved" : undefined}>
            {saved && <CheckCircle2 size={13} aria-hidden />}
            {t(OUTPUT_STATUS_LABEL[status])}
          </span>
          {Number.isFinite(date.getTime()) && (
            <time dateTime={date.toISOString()} title={saved
              ? t({ zh: "版本保存时间", en: "Version saved" }) : t({ zh: "创建时间", en: "Created" })}>
              {date.toLocaleDateString(lang === "zh" ? "zh-CN" : "en-US")}
            </time>
          )}
        </div>
      </div>
    </div>
  );
}
