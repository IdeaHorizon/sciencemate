import { say, type Language, type Phrase } from "../../../shared/i18n/language.ts";
import type {
  RunActivityNarration,
  RunActivityStep,
  RunActivityTool,
  RunActivityWorkspaceChange,
} from "./run-activity-detail.ts";
import { belongsToChildDispatch } from "./run-activity-timeline.ts";

export type ChildStepMilestone = {
  id: string;
  sequence: number;
  turn: number;
  snippet: string;
};

export type ChildStepFileSummary = {
  path: string;
  basename: string;
  status?: string;
};

export type ChildStepSummary = {
  /** Primary human-readable line: while running = latest intent/status; when finished = conclusion takeaway. */
  headline?: string;
  /** Secondary live action cue while running (distinct from headline), e.g. active tool. */
  liveAction?: string;
  /** Turn of the latest narrated update, independent of later tool activity. */
  lastNarrationTurn: number;
  /** Total tool actions recorded on this child dispatch. */
  actionCount: number;
  /** Distinct non-internal files touched during this child dispatch. */
  changedFileCount: number;
  /** Meaningful research deliverables/files (bookkeeping JSON filtered out unless nothing else exists). */
  meaningfulFiles: ChildStepFileSummary[];
  /** Recent concise human milestones (latest 2-3 narrations) for at-a-glance live progress. */
  recentMilestones: ChildStepMilestone[];
  /** Total child narrations belonging to this dispatch. */
  narrationCount: number;
};

/** 「N 个操作」：英文按单复数，中文用量词。 */
export function actionCount(count: number, lang: Language) {
  return say({ zh: "{count} 个操作", en: "{count} action{s}" }, lang, { count, s: count === 1 ? "" : "s" });
}

export function childProgressMeta(summary: ChildStepSummary, lang: Language) {
  const parts: string[] = [];
  if (summary.lastNarrationTurn > 0) {
    parts.push(say(
      { zh: "上次说明在第 {turn} 步", en: "Last update at step {turn}" },
      lang, { turn: summary.lastNarrationTurn },
    ));
  }
  if (summary.actionCount > 0) parts.push(actionCount(summary.actionCount, lang));
  return parts;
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
 * card summary when human narrations or real deliverables exist.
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
 * Turn raw agent narration markdown into a clean, compact single-snippet summary
 * suitable for a 1–2 line node status preview (strips paired AND stray markdown
 * fences, headings, table borders, and artifact byte-count preambles while
 * preserving the core research conclusion).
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

function activeToolLabel(tools: readonly RunActivityTool[]): string | undefined {
  const running = tools.findLast((tool) => tool.status === "running" || tool.status === "retrying");
  return running?.title;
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
 * Distills a child node's raw event trail (`narration`, `tools`, `workspaceChanges`)
 * into a human-centric progress / conclusion summary for the conversation stream:
 *
 * - While **running**: shows what the child node is actually working on (its latest
 *   human narration + active tool pulse + step/action counts + recent milestones)
 *   instead of generic `"Analyzing tool results"`.
 * - When **finished**: surfaces the child's actual conclusion/verdict from its final
 *   narration or explicit `step.summary`, instead of internal bookkeeping JSON filenames.
 */
export function summarizeChildStep(
  step: RunActivityStep | undefined,
  narration: readonly RunActivityNarration[],
  workspaceChanges: readonly RunActivityWorkspaceChange[],
  lang: Language,
): ChildStepSummary {
  if (!step) {
    return {
      lastNarrationTurn: 0,
      actionCount: 0,
      changedFileCount: 0,
      meaningfulFiles: [],
      recentMilestones: [],
      narrationCount: 0,
    };
  }

  const childNarrations = narration
    .filter((item) => belongsToChildDispatch(step, item))
    .sort((a, b) => a.sequence - b.sequence);

  const lastNarrationTurn = childNarrations.at(-1)?.turn ?? 0;
  const { total: changedFileCount, meaningful: meaningfulFiles } = collectChildFiles(step, workspaceChanges);

  const milestones: ChildStepMilestone[] = [];
  for (const item of childNarrations) {
    const snippet = cleanNarrationSnippet(item.text, 120);
    if (!snippet) continue;
    // Skip consecutive identical snippets (e.g. retries saying the same sentence).
    if (milestones.at(-1)?.snippet === snippet) continue;
    milestones.push({ id: item.id, sequence: item.sequence, turn: item.turn, snippet });
  }

  const latestNarration = childNarrations.at(-1);
  const latestSnippet = latestNarration ? cleanNarrationSnippet(latestNarration.text, 155) : undefined;
  const activeTool = activeToolLabel(step.tools);
  const lastCompletedAction = step.tools.findLast((tool) => tool.status === "completed");
  const fileSummary = formatFileSummary(meaningfulFiles, changedFileCount, lang);

  if (step.status === "running") {
    const fallbackStatus = step.currentStatus ?? say({ zh: "正在准备工作", en: "Getting started" }, lang);
    const headline = latestSnippet ?? activeTool ?? fallbackStatus;
    const candidateLive = step.currentStatus ?? activeTool;
    const liveAction = candidateLive && candidateLive !== headline ? candidateLive : undefined;
    return {
      headline,
      liveAction,
      lastNarrationTurn,
      actionCount: step.tools.length,
      changedFileCount,
      meaningfulFiles,
      recentMilestones: milestones.slice(-3),
      narrationCount: childNarrations.length,
    };
  }

  // A workspace diff can include environment files and older outputs. It cannot
  // establish what an unfinished dispatch delivered.
  let headline = step.summary && cleanNarrationSnippet(step.summary, 155);
  if (!headline && latestSnippet) {
    headline = step.issue
      ? say({ zh: "最后进展 · {note}", en: "Last update · {note}" }, lang, { note: latestSnippet })
      : latestSnippet;
  }
  if (!headline && step.status === "completed") headline = fileSummary;
  if (!headline && lastCompletedAction) {
    headline = say({ zh: "最近完成 · {action}", en: "Last completed · {action}" }, lang, { action: lastCompletedAction.title });
  }

  return {
    headline,
    lastNarrationTurn,
    actionCount: step.tools.length,
    changedFileCount,
    meaningfulFiles,
    recentMilestones: milestones.slice(-3),
    narrationCount: childNarrations.length,
  };
}
