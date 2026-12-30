"use client";

import { useState } from "react";
import Link from "next/link";
import { ArrowUpRight, ChevronDown, Package, RefreshCw } from "lucide-react";
import { FeedbackButton } from "@/features/feedback/FeedbackButton";
import { outputTarget } from "@/features/feedback/report";
import { projectToolHref } from "@/features/research-state/lib/research-session";
import { useLanguage, useT } from "@/shared/i18n";
import { WorkspaceFileIcon } from "@/shared/icons/WorkspaceFileIcon";
import { useProjectCatalog } from "../hooks/useCatalog";
import { artifactKindLabel } from "../lib/kind-label";
import { outputPaths, sessionOutputs } from "../lib/session-outputs";
import { OutputDetails, OutputSearch, type OutputProps } from "./OutputDetails";

export function SessionOutputsPanel({ projectId, sessionId, onOpenFile, active = true }: {
  projectId: string; sessionId: string; onOpenFile: (path: string) => void; active?: boolean;
}) {
  const t = useT();
  const catalog = useProjectCatalog(projectId, sessionId, active);
  const [query, setQuery] = useState("");
  const [deliveredOnly, setDeliveredOnly] = useState(false);
  const entries = catalog.data?.entries ?? [];
  const { primary, figures, data, other } = sessionOutputs(deliveredOnly ? entries.filter((entry) => entry.isDeliverable) : entries, query);
  const filtered = Boolean(query.trim()) || deliveredOnly;
  const groups = [
    { id: "primary", label: t({ zh: "主要成果", en: "Main outputs" }), entries: primary },
    { id: "figures", label: t({ zh: "图表", en: "Figures" }), entries: figures },
    { id: "data", label: t({ zh: "结果数据", en: "Result data" }), entries: data },
    { id: "other", label: t({ zh: "其他成果", en: "Other outputs" }), entries: other },
  ].filter(group => group.entries.length);
  const count = groups.reduce((sum, group) => sum + group.entries.length, 0);
  return (
    <section className="session-outputs-panel" aria-label={t({ zh: "会话成果", en: "Session outputs" })}>
      <header className="session-outputs-heading">
        <div>
          <h2>{t({ zh: "研究成果", en: "Research outputs" })}{catalog.data && <small>{count}</small>}</h2>
          <p>{t({ zh: "包含本会话生成和从项目继承的成果。", en: "From this session and its parent project." })}</p>
        </div>
        <button type="button" onClick={() => void catalog.refetch()} disabled={catalog.isFetching}
          aria-label={t({ zh: "刷新成果", en: "Refresh outputs" })}>
          <RefreshCw size={15} className={catalog.isFetching ? "spin" : ""} />
        </button>
      </header>
      <div className="session-outputs-tools">
        <OutputSearch query={query} onChange={setQuery} />
        <label className="session-outputs-filter"><input type="checkbox" checked={deliveredOnly}
          onChange={(event) => setDeliveredOnly(event.target.checked)} />
          {t({ zh: "仅已交付", en: "Delivered only" })}</label>
      </div>
      <div className="session-outputs-list">
        {catalog.isLoading && <p role="status" className="session-outputs-empty">{t({ zh: "正在加载成果…", en: "Loading outputs…" })}</p>}
        {catalog.isError && <div role="alert" className="session-outputs-error">
          <p>{t({ zh: "无法加载成果", en: "Could not load outputs" })}</p>
          <button type="button" onClick={() => void catalog.refetch()}>{t({ zh: "重试", en: "Retry" })}</button>
        </div>}
        {catalog.data && !count && <div className="session-outputs-empty" role="status">
          <Package size={24} />
          <p>{filtered ? t({ zh: "没有匹配的成果。", en: "No matching outputs." })
            : t({ zh: "尚无成果。报告、图表和数据生成后会显示在这里。", en: "Reports, figures and data will appear here when created." })}</p>
          {filtered && <button type="button" onClick={() => { setQuery(""); setDeliveredOnly(false); }}>
            {t({ zh: "清除筛选", en: "Clear filters" })}</button>}
        </div>}
        {groups.map(group => (
          <details key={group.id} className="session-outputs-group" open={filtered || group.id !== "other"}>
            <summary><ChevronDown size={14} aria-hidden />{group.label}<small>{group.entries.length}</small></summary>
            <ul>{group.entries.map(entry => <OutputCard projectId={projectId} sessionId={sessionId}
              key={entry.artifactId || entry.recordPath} entry={entry} onOpenFile={onOpenFile} />)}</ul>
          </details>
        ))}
      </div>
      <footer><Link href={projectToolHref(projectId, "outputs", sessionId)}>
        {t({ zh: "查看完整成果列表", en: "View all workspace outputs" })}<ArrowUpRight size={14} /></Link>
        <small>{t({ zh: "含日志、快照等过程文件", en: "Includes logs, snapshots and working files" })}</small>
      </footer>
    </section>
  );
}

function OutputCard(props: OutputProps) {
  const { projectId, sessionId, entry, onOpenFile } = props;
  const t = useT();
  const lang = useLanguage();
  const [primary, ...rest] = outputPaths(entry);
  const file = (path: string) => (
    <button key={path} type="button" className="output-file" title={path} onClick={() => onOpenFile(path)}>
      <WorkspaceFileIcon path={path} />
      <span>{path === entry.recordPath ? t({ zh: "成果记录", en: "Output record" }) : path.split("/").pop()}</span>
    </button>
  );
  return (
    <li className="session-output-card">
      <OutputDetails {...props} kind={artifactKindLabel(entry.kind, lang)} />
      <div className="output-actions">
        {primary ? file(primary) : <small>{t({ zh: "暂无可打开的文件", en: "No file available to open" })}</small>}
        {rest.length === 1 && file(rest[0])}
        <FeedbackButton compact target={outputTarget(projectId, sessionId, entry)} />
      </div>
      {rest.length > 1 && <details className="session-output-files">
        <summary>{t({ zh: "更多文件（{count}）", en: "More files ({count})" }, { count: rest.length })}</summary>
        <div className="output-actions">{rest.map(file)}</div>
      </details>}
    </li>
  );
}
