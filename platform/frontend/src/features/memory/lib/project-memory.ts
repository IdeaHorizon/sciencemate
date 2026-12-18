const TEMPLATE_GOALS = new Set([
  ...Object.values({ zh: "确定这个项目可以衡量的研究目标。", en: "Set the project's measurable research goals." }),
  ...Object.values({ zh: "确定这个项目可以衡量的研究目标。", en: "Establish the Project's measurable research goals." }),
]);

export function entryId(entry: string): string | null {
  return /^(?:-\s+)?\[([A-Z]-\d+)\]/.exec(entry.trim())?.[1] ?? null;
}

/** The harness resolves section markers, metadata, revisions and validity. */
export function groupMemory<T extends { source: Record<string, unknown>; status: string; content: string }>(
  entries: readonly T[],
): Map<string, T[]> {
  const groups = new Map<string, T[]>();
  for (const entry of entries) {
    const name = String(entry.source.kind ?? entry.source.harness_category ?? "legacy");
    if (name === "goal" && TEMPLATE_GOALS.has(entry.content.trim().replace(/^-\s+/, ""))) continue;
    const key = entry.status === "active" ? name : "history";
    const section = groups.get(key) ?? [];
    section.push(entry);
    groups.set(key, section);
  }
  return groups;
}
