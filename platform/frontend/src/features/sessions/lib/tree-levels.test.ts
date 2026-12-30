import test from "node:test";
import assert from "node:assert/strict";
import { hasUncommittedFiles, levelBatches, readTreeLevels } from "./tree-levels.ts";
import type { ProjectFileTree } from "../types.ts";

const level = (path: string): ProjectFileTree => ({
  schemaVersion: 3, sessionId: "s", path, entries: [], truncated: false, totalFiles: 1, totalEntries: 0,
});

test("a refresh reads the root and precisely the open folders in one snapshot", async () => {
  for (const paths of [[], ["paper"], ["paper", "paper/figures"]]) {
    const calls: string[][] = [];
    const output = await readTreeLevels(paths, async (path, expanded) => {
      calls.push([path, ...expanded]);
      return { ...level(path), levels: expanded.map(level) };
    }, new AbortController().signal);
    assert.deepEqual(calls, [["", ...paths]]);
    assert.deepEqual(output.map(r => r.path), ["", ...paths]);
  }
});

test("older servers load only open folders and cancellation stops the next folder", async () => {
  const calls: string[] = [];
  const control = new AbortController();
  await assert.rejects(readTreeLevels(["a", "b"], async path => {
    calls.push(path);
    if (path === "a") control.abort();
    return level(path);
  }, control.signal), { name: "AbortError" });
  assert.deepEqual(calls, ["", "a"]);
});

test("large folder sets are split without dropping a path", () => {
  const paths = Array.from({ length: 180 }, (_, i) => "文献".repeat(i % 16 + 1) + i);
  const batches = levelBatches(paths);
  assert.deepEqual(batches.flat(), paths);
  assert.ok(batches.every(group => group.length <= 64));
  assert.ok(batches.every(group => new URLSearchParams(group.map(p => ["expanded", p])).toString().length <= 6000));
});

test("filter uncommitted files using folder totals, including unopened platform records", () => {
  const file = {
    path: "notes/x.md", name: "x.md", sizeBytes: 18, owner: "orchestrator",
    kind: "file", status: "committed", bookkeeping: false, tracked: true,
  } as const;
  const folder = { ...file, kind: "directory", path: "notes", name: "notes", fileCount: 3 } as const;
  assert.equal(hasUncommittedFiles(file), false);
  assert.equal(hasUncommittedFiles({ ...file, status: "untracked", tracked: false }), true);
  assert.equal(hasUncommittedFiles({ ...file, status: "modified" }), true);
  assert.equal(hasUncommittedFiles({ ...folder, changedCount: 2, bookkeeping: true }), true);
  assert.equal(hasUncommittedFiles({ ...folder, changedCount: 0 }), false);
  assert.equal(hasUncommittedFiles({ ...folder, status: "modified" }), true);
});
