import { say, type Language, type Phrase } from "../../../shared/i18n/language.ts";
import type {
  RunActivityNarration,
  RunActivityStep,
  RunActivityWorkspaceChange,
} from "./run-activity-detail.ts";
import { belongsToChildDispatch } from "./run-activity-timeline.ts";

export type ChildStepFileSummary = {
  path: string;
  basename: string;
  status?: string;
};

export type ChildStepSummary = {
  /** The card can disclose more details without quoting any of them in chat. */
  hasDetails: boolean;
  headline?: string;
  /** Total tool actions recorded on this child dispatch. */
  actionCount: number;
  /** Distinct non-internal files touched during this child dispatch. */
  changedFileCount: number;
  /** Files other than internal bookkeeping. */
  meaningfulFiles: ChildStepFileSummary[];
};

/** 「N 个操作」：英文按单复数，中文用量词。 */
export function actionCount(count: number, lang: Language) {
  return say({ zh: "{count} 个操作", en: "{count} action{s}" }, lang, { count, s: count === 1 ? "" : "s" });
}

const CHANGE_VERBS: Record<string, Phrase> = {
  added: { zh: "新建", en: "Created" },
  deleted: { zh: "删除", en: "Deleted" },
  renamed: { zh: "重命名", en: "Renamed" },
};
const EDITED: Phrase = { zh: "修改", en: "Edited" };

/**
 * Internal review/bookkeeping JSON filenames (`review_critique__review_...json`,
 * `partial_critique_...json`, `.research/...`) carry zero research meaning in a
 * card summary.
 */
function isBookkeepingFile(path: string): boolean {
  const lower = path.toLowerCase();
  const base = lower.split("/").at(-1) ?? lower;
  if (lower.startsWith(".research/") || lower.includes("/.research/")) return true;
  if (base.startsWith("review_critique__") && base.endsWith(".json")) return true;
  if (base.startsWith("partial_critique_") && base.endsWith(".json")) return true;
  if (base === "manifest.json" || base === "run_manifest.json" || base === "records.jsonl") return true;
  return false;
}

function filePriority(file: ChildStepFileSummary): number {
  if (/\.(pdf|docx)$/i.test(file.basename)) return 0;
  if (/\.zip$/i.test(file.basename)) return 1;
  return /\.(tex|md|png|svg|jpg|jpeg|ipynb|py|r|csv|tsv|xlsx)$/i.test(file.basename) ? 2 : 3;
}

/** The collapsed card only labels files by basename. Keep every path in the drawer. */
export function childQuickFiles(
  files: readonly ChildStepFileSummary[],
  isOpenable: (status?: string) => boolean,
): ChildStepFileSummary[] {
  const links: ChildStepFileSummary[] = [];
  for (const file of files) {
    if (!isOpenable(file.status) || links.some((link) => link.basename === file.basename)) continue;
    if (/(?:^|\/)(?:latex_build|review_snapshots|deliveries\/[^/]+\/inputs)\//.test(file.path)) continue;
    links.push(file);
    if (links.length === 2) break;
  }
  return links;
}

/**
 * Pure artifact-metadata / byte-count opening lines emitted by nodes before their
 * real summary (e.g. `（40,205 bytes，artifact survey_report__... version 2）`).
 */
function isMetadataPreambleLine(line: string): boolean {
  if (/^[（(]\s*[\d,]+\s*bytes\b/i.test(line)) return true;
  if (/^artifact\s+`?[a-z0-9_-]+__[a-z0-9_-]+`?/i.test(line)) return true;
  return false;
}

/**
 * Compact a coordinator update for the read-only progress popup.
 */
export function cleanNarrationSnippet(raw: string, maxChars = 150): string | undefined {
  if (!raw) return undefined;
  // Strip paired fenced code blocks first, then any stray unmatched triple-backtick
  // fence tokens (observed in real trajectories like 52faf45d seq=192).
  const withoutCode = raw
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/```[a-zA-Z0-9_-]*/g, "");
  const allLines = withoutCode
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => {
      if (!line) return false;
      // Drop pure horizontal rules, ASCII dividers, and markdown table separators.
      if (/^[-=*─═|_:\s`]+$/.test(line)) return false;
      if (/^\|.*\|$/.test(line)) return false;
      return true;
    });
  if (allLines.length === 0) return undefined;

  const substantive = allLines.filter((line) => !isMetadataPreambleLine(line));
  const lines = substantive.length > 0 ? substantive : allLines;

  // Prefer the first substantive line; if it's just a short heading like "结论" or "Summary",
  // join it with the following line so the snippet actually carries content.
  const normalizeLine = (line: string) =>
    line
      .replace(/^#{1,6}\s+/, "")
      .replace(/^[-*+]\s+/, "")
      .replace(/^\d+\.\s+/, "")
      .replace(/\*\*([^*]+)\*\*/g, "$1")
      .replace(/__([^_]+)__/g, "$1")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
      .replace(/\s+/g, " ")
      .trim();

  const first = normalizeLine(lines[0]);
  let combined = first;
  if (combined.length < 36 && lines.length > 1) {
    const second = normalizeLine(lines[1]);
    if (second) {
      combined = combined ? `${combined} — ${second}` : second;
    }
  }
  if (!combined) return undefined;
  if (combined.length <= maxChars) return combined;
  return `${combined.slice(0, maxChars).trimEnd()}…`;
}

function collectChildFiles(
  step: RunActivityStep,
  workspaceChanges: readonly RunActivityWorkspaceChange[],
): { total: number; meaningful: ChildStepFileSummary[] } {
  const byPath = new Map<string, ChildStepFileSummary>();
  for (const change of workspaceChanges) {
    if (!belongsToChildDispatch(step, change)) continue;
    for (const file of change.files) {
      if (!file.path) continue;
      byPath.set(file.path, {
        path: file.path,
        basename: file.path.split("/").at(-1) ?? file.path,
        status: file.status,
      });
    }
  }
  const all = [...byPath.values()];
  const nonBookkeeping = all.filter((f) => !isBookkeepingFile(f.path));
  // Prefer working exports over their deeper, versioned copies.
  nonBookkeeping.sort((a, b) => filePriority(a) - filePriority(b)
    || a.path.split("/").length - b.path.split("/").length);
  return { total: nonBookkeeping.length, meaningful: nonBookkeeping };
}

function formatFileSummary(
  files: readonly ChildStepFileSummary[],
  totalCount: number,
  lang: Language,
): string | undefined {
  if (files.length === 1 && totalCount <= 1) {
    const file = files[0];
    return `${say(CHANGE_VERBS[file.status ?? ""] ?? EDITED, lang)} ${file.basename}`;
  }
  if (files.length > 0 && totalCount > 1) {
    return say(
      { zh: "{first} 等 {count} 个文件有变更", en: "Updated {first} and {rest} more" },
      lang,
      { first: files[0].basename, count: totalCount, rest: totalCount - 1 },
    );
  }
  return undefined;
}

/**
 * Shared by the collapsed chat card, live banner and progress query. The
 * dispatch owns the original prose. Only its presence enables the drawer.
 */
export function summarizeChildStep(
  step: RunActivityStep | undefined,
  narration: readonly Pick<RunActivityNarration, "runId" | "sequence" | "detailOnly">[],
  workspaceChanges: readonly RunActivityWorkspaceChange[],
  lang: Language,
): ChildStepSummary {
  if (!step) return { hasDetails: false, actionCount: 0, changedFileCount: 0, meaningfulFiles: [] };

  const { total: changedFileCount, meaningful: meaningfulFiles } = collectChildFiles(step, workspaceChanges);
  const hasDetails = Boolean(step.summary || step.tools.length
    || narration.some(item => belongsToChildDispatch(step, item))
    || workspaceChanges.some(change => belongsToChildDispatch(step, change)));

  // A diff cannot establish what an unfinished dispatch delivered.
  const headline = step.status === "running"
    ? step.currentStatus ?? say({ zh: "正在准备工作", en: "Getting started" }, lang)
    : step.status === "completed" ? formatFileSummary(meaningfulFiles, changedFileCount, lang) : undefined;

  return { headline, hasDetails, actionCount: step.tools.length, changedFileCount, meaningfulFiles };
}
