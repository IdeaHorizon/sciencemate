import type { ProjectFileTree } from "../types.ts";

// Keep the URL within ordinary proxy limits even for long, non-ASCII paths.
export function levelBatches(paths: readonly string[]) {
  const batches: string[][] = [[]];
  let length = 0;
  for (const path of paths) {
    const size = new URLSearchParams({ expanded: path }).toString().length + 1;
    const last = batches[batches.length - 1];
    if (last.length && (last.length >= 64 || length + size > 6000)) {
      batches.push([]);
      length = 0;
    }
    batches[batches.length - 1].push(path);
    length += size;
  }
  return batches;
}

export async function readTreeLevels(
  paths: readonly string[],
  read: (path: string, expanded: string[]) => Promise<ProjectFileTree & { levels?: ProjectFileTree[] }>,
  signal: AbortSignal,
) {
  const result: ProjectFileTree[] = [];
  for (const batch of levelBatches(paths)) {
    signal.throwIfAborted();
    const { levels, ...root } = await read("", batch);
    if (!result.length) result.push(root);
    if (levels) {
      result.push(...levels);
    } else {
      // Older servers only support one level. Never queue an entire subtree.
      for (const path of batch) {
        signal.throwIfAborted();
        result.push(await read(path, []));
      }
    }
  }
  return result;
}

// A directory summarizes all descendants, including ones we have not loaded.
export function hasUncommittedFiles(entry: ProjectFileTree["entries"][number]) {
  if (entry.kind === "directory" && entry.changedCount != null) return entry.changedCount > 0;
  return entry.status !== "committed";
}
