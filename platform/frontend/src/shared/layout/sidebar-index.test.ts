import test from "node:test";
import assert from "node:assert/strict";
import { adaptSessionNavigation } from "../../features/sessions/lib/session-adapter.ts";
import { matchingProjects, readLimited, reviewsChanged, sidebarGroups } from "./sidebar-index.ts";

test("a sidebar request never sends ids across homes", () => {
  const remote = { kind: "remote", connection_id: "a", name: "A", url: "", reachable: true, needs_sign_in: false } as const;
  const projects = [{ id: "1" }, { id: "2", home: remote }, { id: "3", home: { ...remote, kind: "organisation" as const } },
    { id: "4", home: remote }, { id: "5", home: { ...remote, connection_id: "b" } }];
  assert.deepEqual(sidebarGroups(projects), [["1"], ["3"], ["2", "4"], ["5"]]);
  assert.deepEqual(sidebarGroups(projects.reverse()), [["1"], ["3"], ["2", "4"], ["5"]]);
  assert.deepEqual(sidebarGroups(Array.from({ length: 501 }, (_, i) => ({ id: String(i) }))).map(g => g.length), [500, 1]);
});

test("title matching keeps archived and untitled results searchable", () => {
  const titles = [{ projectId: "a", title: "A Session" }, { projectId: "b", title: "已归档" }, { projectId: "c", title: "" }];
  assert.deepEqual([...matchingProjects(titles, " sEss ", "未命名")], ["a"]);
  assert.deepEqual([...matchingProjects(titles, "归档", "未命名")], ["b"]);
  assert.deepEqual([...matchingProjects(titles, "未命名", "未命名")], ["c"]);
  assert.equal(matchingProjects(titles, "no matches", "未命名").size, 0);
});

test("legacy search only starts three reads and skips the rest on abort", async () => {
  const cancel = new AbortController();
  const calls: number[] = [];
  await assert.rejects(readLimited([1, 2, 3, 4, 5, 6], cancel.signal, async n => {
    calls.push(n);
    await Promise.resolve();
    cancel.abort();
  }), { name: "AbortError" });
  assert.deepEqual(calls, [1, 2, 3]);
});

test("collapsed reviews invalidate only stale offers, including a replacement on the same session", () => {
  const row = (id: string, offer: string) => adaptSessionNavigation({
    id, title: id, projectId: "p", updatedAt: "", lifecycleStatus: "active",
    executionView: {
      phase: "alive", label: "Waiting", waitingOn: { kind: "human" },
      answer: { via: "pause", pause: { runId: "r", kind: "human_input", offer: { offer_id: offer } } },
    },
  }, "en");
  const a = row("a", "first");
  const b = row("b", "next");
  assert.equal(reviewsChanged([a, b], [b, a]), false);
  assert.equal(reviewsChanged([], [a]), true);
  assert.equal(reviewsChanged([a], []), true);
  assert.equal(reviewsChanged([a], [row("a", "replaced")]), true);
  assert.equal(reviewsChanged([{ ...a, lifecycleStatus: "archived" }], []), false);
});

test("legacy search keeps successful projects and settles all workers before returning a partial error", async () => {
  const calls: number[] = [];
  const { output, failed } = await readLimited([1, 2, 3, 4, 5], new AbortController().signal, async n => {
    calls.push(n);
    if (n === 2) throw new Error("unreachable");
    await Promise.resolve();
    return [n];
  });
  assert.deepEqual(output.flat(), [1, 3, 4, 5]);
  assert.deepEqual(failed, [2]);
  assert.equal(calls.length, 5);
});
