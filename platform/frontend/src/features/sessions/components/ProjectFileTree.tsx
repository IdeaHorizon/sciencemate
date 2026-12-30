"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Check, ChevronRight, CopyMinus, History, ListFilter } from "lucide-react";

import { WorkspaceFileIcon } from "@/shared/icons/WorkspaceFileIcon";
import { hasUncommittedFiles } from "../lib/tree-levels";

import { useSessionProjectTree } from "../hooks/useSessions";
import type { ProjectFileEntry, ProjectFileTree as ProjectFileTreeData } from "../types";
import { nodeDisplayName } from "@/features/execution/lib/display-names";
import { useLanguage, useT, type Phrase } from "@/shared/i18n";

const FILE_STATUS_LABELS: Record<ProjectFileEntry["status"], Phrase> = {
  committed: { zh: "已提交", en: "committed" },
  modified: { zh: "已修改", en: "modified" },
  // 「未跟踪」是 Git 的说法；对读者来说它就是还没提交过的新文件。
  untracked: { zh: "新文件", en: "untracked" },
};

/**
 * Project 仓库里有哪些文件 —— **展开一层，取一层**。
 *
 * ## 为什么不再一次拿整棵树（2026-09-09 实测）
 *
 * 原来这里拿的是一个平坦列表，后端按路径字母序切前 5000 条。qinp 的 Podsys
 * 论文项目有 9171 个文件（`.research/` 4542 + `observation/extracted/` 4520），
 * 那两个目录就把配额吃光 —— 字母序排在 `o` 后面的每一个顶层目录整个消失，
 * 包括用户当时正在找的那篇论文所在的 `paper/`。而界面显示的是
 * "5000 Project files"：**"我只拿到这么多"被显示成了"一共就这么多"**。
 *
 * 一层一层取之后，"整个目录凭空消失"在构造上不可能发生：每一层的目录行都在，
 * 展开才要钱。单层仍可能到顶（一个目录直接塞了几千个文件），那时后端会给
 * `truncated` / `totalEntries`，界面**必须**把它说出来 —— 见 `LevelNotice`。
 *
 * ## 为什么数据取在这里而不是由外面传进来
 *
 * 懒加载的单位是"一层"，而"哪一层展开着"是这棵树自己的状态。外面传 `tree`
 * 就等于要求调用方替每一层各建一个 query，那份状态会分裂成两处。
 */

/**
 * 平台自己的记账，不是研究产出。
 *
 * 实测（2026-08-12，真实项目）：73 个文件里 **23 个**是 `.history/`（每次改写
 * 存一份带时间戳的副本）和冻结登记表。它们和 `survey_report__*.md`
 * 平铺在一起，真正的产出被淹掉（2026-09-12 起事实进 `.research/ledger/`，
 * 节点目录里只剩原生文件）。
 *
 * 判决**由后端给**（`_is_bookkeeping`），这里不再拿路径形状猜。原来那条
 * "路径里有点开头的段就是记账"只错了一个地方，而那个地方恰好是用户
 * 2026-09-09 找不到的那篇论文：调度器的工作区当时是 `.research/orchestration`，
 * 它产出的每一样东西整片被折了起来（2026-09-12 起它写 `notes/`）。"哪些目录是
 * 节点工作区"在后端已经有真相源，界面自己再判一次就是第二份会分叉的判据。
 * 根这一层的顺序同理由后端给（`_PIPELINE_ORDER`）—— 这里曾有一份 ROOT_ORDER
 * 名单，漏了后加的两个节点，2026-09-12 删除。
 *
 * 注意这里是**分区**不是**隐藏**：它们照样列出来，只是默认收起。看不见的
 * 东西没法被审计。
 */
function isPlatformBookkeeping(entry: ProjectFileEntry) {
  return entry.bookkeeping;
}

function formatBytes(value: number) {
  if (!Number.isFinite(value) || value < 0) return "";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${Math.round(value / 1024)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)} MB`;
  return `${(value / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

type ProjectFileTreeProps = {
  projectId: string;
  sessionId: string;
  active?: boolean;
  action?: ReactNode;
  onOpenFile?: (path: string) => void;
};

export function ProjectFileTree(props: ProjectFileTreeProps) {
  return <WorkspaceTree key={JSON.stringify([props.projectId, props.sessionId])} {...props} />;
}

type TreeProps = {
  levels: ReadonlyMap<string, ProjectFileTreeData>;
  subscribe: (path: string) => () => void;
  onOpenFile?: (path: string) => void;
  changedOnly: boolean;
  depth: number;
};

function WorkspaceTree({ projectId, sessionId, active, action, onOpenFile }: ProjectFileTreeProps) {
  const t = useT();
  const list = useRef<HTMLDivElement>(null);
  const [changedOnly, setChangedOnly] = useState<boolean>(false);
  const [paths, setPaths] = useState<string[]>([]);
  const subscribe = useCallback((path: string) => {
    setPaths(current => [...current, path].sort());
    return () => setPaths(current => current.filter(item => item !== path));
  }, []);
  const query = useSessionProjectTree(projectId, sessionId, paths, active);
  const levels = useMemo(() => new Map(query.data?.map(item => [item.path ?? "", item])), [query.data]);
  const root = levels.get("");
  const collapse = t({ zh: "全部收起", en: "Collapse all" });
  const filter = t({ zh: "只看未提交", en: "Uncommitted only" });

  return (
    <section className="project-files-panel" aria-label={t({ zh: "项目文件", en: "Project files" })}>
      <header className="project-files-toolbar">
        <div className="project-files-count">
          {root && t({ zh: "共 {count} 个文件", en: "{count} files" }, { count: root.totalFiles })}
        </div>
        {root && root.entries.length > 0 && (
          <>
            <button type="button" aria-label={collapse} title={collapse} className="project-files-collapse"
              onClick={() => {
                list.current?.querySelectorAll<HTMLDetailsElement>("details[open]").forEach(el => { el.open = false; });
              }}>
              <CopyMinus size={16} aria-hidden="true" />
            </button>
            <button type="button" aria-pressed={changedOnly} aria-label={filter} title={filter}
              onClick={() => {
                setChangedOnly(value => !value);
                list.current?.scrollTo(0, 0);
              }}>
              {changedOnly ? <Check size={15} aria-hidden="true" /> : <ListFilter size={15} aria-hidden="true" />}
              <span>{t({ zh: "只看未提交", en: "Uncommitted" })}</span>
            </button>
          </>
        )}
        {action}
      </header>
      {query.isError && (
        <button type="button" className="project-files-retry" onClick={() => void query.refetch()}>
          {t({ zh: "加载失败，点击重试", en: "Could not load. Retry" })}
        </button>
      )}
      {!root && !query.isError && <p className="project-files-notice">{t({ zh: "正在加载文件…", en: "Loading files…" })}</p>}
      {root && (root.entries.length === 0 ? (
        <p className="project-files-notice">
          {t({ zh: "还没有文件。助手生成的文件会显示在这里。", en: "No files yet. Files the assistant creates will appear here." })}
        </p>
      ) : (
        <div ref={list} className="project-files-tree">
          <div className="project-files-row project-files-columns" aria-hidden="true">
            <span>{t({ zh: "名称", en: "Name" })}</span>
            <span className="project-files-source">{t({ zh: "来源与状态", en: "Source and status" })}</span>
            <span className="project-files-quantity">{t({ zh: "文件数", en: "Files" })}</span>
            <span className="project-files-size">{t({ zh: "大小", en: "Size" })}</span>
          </div>
          <Level path="" depth={0} changedOnly={changedOnly} levels={levels} subscribe={subscribe} onOpenFile={onOpenFile} />
        </div>
      ))}
    </section>
  );
}

// A closed native details still mounts its children. Only subscribe to a level
// while the user can see it, including folders in the bookkeeping section.
function LazyFolder({ summary, children, className }: {
  summary: ReactNode; children: ReactNode; className?: string;
}) {
  const [open, setOpen] = useState<boolean>(false);
  return <details className={className} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="project-files-row">
      <ChevronRight className="project-files-chevron" size={14} aria-hidden="true" />
      {summary}
    </summary>
    {open && children}
  </details>;
}

function Level({ path, ...tree }: TreeProps & { path: string }) {
  const t = useT();
  const { levels, subscribe } = tree;
  useEffect(() => path ? subscribe(path) : undefined, [path, subscribe]);
  const listing = levels.get(path);

  const [outputs, bookkeeping] = useMemo(() => {
    const entries = listing?.entries ?? [];
    const all = tree.changedOnly ? entries.filter(hasUncommittedFiles) : entries;
    return [
      all.filter((entry) => !isPlatformBookkeeping(entry)),
      all.filter((entry) => isPlatformBookkeeping(entry)),
    ];
  }, [listing, tree.changedOnly]);

  if (!listing) {
    return <p className="project-files-notice">{t({ zh: "正在加载…", en: "Loading…" })}</p>;
  }

  // 顺序由后端给（跟着节点表走）—— 前端再排一次就是第二份会分叉的名单，
  // 而那份名单漏了 derivation / observation 两个后加的节点（真机看出来的）。
  return (
    <div className="project-files-level" style={{ "--depth": tree.depth } as CSSProperties}>
      {tree.changedOnly && !outputs.length && !bookkeeping.length && !listing.truncated && (
        <p className="project-files-notice" role="status">{t({ zh: "没有未提交的文件", en: "No uncommitted files" })}</p>
      )}
      <EntryList entries={outputs} {...tree} />
      {bookkeeping.length > 0 && (
        <LazyFolder className="project-files-bookkeeping" summary={<>
          <History size={16} aria-hidden="true" />
          <span className="project-files-name">
            {t({ zh: "平台记录", en: "Platform records" })} ({bookkeeping.length})
          </span>
        </>}>
          <div className="project-files-level" style={{ "--depth": tree.depth + 1 } as CSSProperties}>
            <p className="project-files-notice">
              {t({ zh: "平台维护的记录，不计入研究成果。", en: "Platform records are excluded from research outputs." })}
            </p>
            <EntryList entries={bookkeeping} {...tree} depth={tree.depth + 1} />
          </div>
        </LazyFolder>
      )}
      <LevelNotice listing={listing} />
    </div>
  );
}

/**
 * 这一层到顶了就说出来。
 *
 * 这条**不是**装饰：静默截断正是 2026-09-09 那个 bug 的本体 —— 少给了而不说，
 * 用户和 agent 都只能猜界面是不是折叠了。
 */
function LevelNotice({ listing }: { listing: ProjectFileTreeData }) {
  const t = useT();
  if (!listing.truncated) return null;
  return (
    <p className="project-files-truncated">
      {t({ zh: "此文件夹共 {total} 项，仅显示前 {shown} 项。", en: "This folder has {total} items; only the first {shown} are shown." }, { total: listing.totalEntries, shown: listing.entries.length })}
    </p>
  );
}

function EntryList({ entries, ...tree }: TreeProps & { entries: ProjectFileEntry[] }) {
  const { onOpenFile } = tree;
  const t = useT();
  const lang = useLanguage();
  if (!entries.length) return null;

  return (
    <ul>
      {entries.map((entry) => {
        const name = <span className="project-files-name" dir="auto">{entry.name}</span>;
        const size = <span className="project-files-size">{formatBytes(entry.sizeBytes)}</span>;
        if (entry.kind === "directory") {
          const count = entry.fileCount ?? 0;
          return (
            <li key={entry.path} title={entry.path}>
              <LazyFolder summary={<>
                <FolderIcon />
                {name}
                {!!entry.changedCount && (
                  <span className="project-files-info is-changed">
                    {t({ zh: "{count} 个未提交", en: "{count} uncommitted" }, { count: entry.changedCount })}
                  </span>
                )}
                <span className="project-files-quantity" aria-label={t({ zh: "{count} 个文件", en: "{count} files" }, { count })}>
                  {count}
                </span>
                {size}
              </>}>
                <Level path={entry.path} {...tree} depth={tree.depth + 1} />
              </LazyFolder>
            </li>
          );
        }

        const content = <>
          <WorkspaceFileIcon path={entry.path} size={17} />
          {name}
          <span className="project-files-info">
            {nodeDisplayName(entry.owner, lang)} · <span className={hasUncommittedFiles(entry) ? "is-changed" : undefined}>
              {t(FILE_STATUS_LABELS[entry.status])}
            </span>
            {entry.missing && <span className="is-missing">{t({ zh: " · 文件内容不在此工作区", en: " · file content is not in this workspace" })}</span>}
          </span>
          {size}
        </>;
        return (
          <li key={entry.path}>
            {onOpenFile ? (
              <button
                type="button"
                className="project-files-row project-files-open"
                onClick={() => onOpenFile(entry.path)}
                title={t({ zh: `在右栏打开 ${entry.path}`, en: `Open ${entry.path} in the side panel` })}
              >
                {content}
              </button>
            ) : (
              <div className="project-files-row project-files-open" title={entry.path}>{content}</div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function FolderIcon() {
  return (
    <svg className="project-files-folder" width="18" height="18" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
      <path d="M1.5 5a2 2 0 0 1 2-2h4l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2Z" />
      <path className="folder-face" d="M1.5 7.5h17V15a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2Z" />
    </svg>
  );
}
