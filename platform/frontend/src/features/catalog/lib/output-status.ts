import type { CatalogEntry } from "../../../lib/api.ts";
import type { Phrase } from "../../../shared/i18n";

export const OUTPUT_STATUS_LABEL = {
  ready: { zh: "就绪（作者标记）", en: "Ready (author assessment)" },
  draft: { zh: "草稿", en: "Draft" },
  needs_research: { zh: "待补研究", en: "Further research needed" },
  submitted: { zh: "已提交", en: "Submitted" },
  changed: { zh: "提交后有变更", en: "Changed after submission" },
  finalized: { zh: "已保存版本", en: "Saved version" },
  saved_revision: { zh: "已保存稿件（工作稿已更新）", en: "Saved draft (working copy updated)" },
  working: { zh: "未定稿", en: "Not finalized" },
} satisfies Record<string, Phrase>;

export function outputStatus(entry: CatalogEntry): keyof typeof OUTPUT_STATUS_LABEL {
  if (entry.deliveryBasis === "stale_submission") return "changed";
  if (entry.deliveryBasis === "registered") {
    if (entry.workingCopyMatches === false) return "saved_revision";
    if (entry.qualityStatus === "ready") return "ready";
    if (entry.qualityStatus === "draft" || entry.qualityStatus === "needs_research") return entry.qualityStatus;
    return "submitted";
  }
  return entry.frozen && entry.deliveryBasis !== "excluded" ? "finalized" : "working";
}
