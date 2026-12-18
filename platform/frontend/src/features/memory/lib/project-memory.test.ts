import assert from "node:assert/strict";
import test from "node:test";

import { entryId, groupMemory } from "./project-memory.ts";

test("server section identity wins over embedded Markdown headings and list syntax", () => {
  const entries = [
    { source: { kind: "goal" }, status: "active", content: "measure a signal" },
    { source: { kind: "law" }, status: "active", content: "## Open Questions\n- immutable" },
    { source: { kind: "manual_pitfall" }, status: "stale", content: "fixed upstream" },
  ];
  const groups = groupMemory(entries);
  assert.deepEqual([...groups.keys()], ["goal", "law", "history"]);
  assert.equal(groups.get("goal")?.[0].content, "measure a signal");
  assert.equal(groups.get("history")?.[0].content, "fixed upstream");
  assert.equal(groups.get("law")?.[0], entries[1]);
  assert.equal(groupMemory([]).size, 0);
});

test("legacy notes and withdrawn entries stay out of the active rules", () => {
  const note = { source: { kind: "legacy" }, status: "archived", content: "- [D-001] Use Git" };
  const active = { source: { kind: "law" }, status: "active", content: "Report coverage" };
  const withdrawn = { ...active, status: "superseded", content: "Use only the first value" };
  const groups = groupMemory([note, active, withdrawn]);
  assert.deepEqual(groups.get("history"), [note, withdrawn]);
  assert.deepEqual(groups.get("law"), [active]);
  assert.equal(entryId(note.content), "D-001");
  assert.equal(entryId("[F-002][refuted] check again"), "F-002");
  assert.equal(entryId(active.content), null);
});

test("project templates do not appear as actual research goals", () => {
  const source = { kind: "goal" };
  const real = { source, status: "active", content: "Estimate the June mean." };
  const goals = [
    "确定这个项目可以衡量的研究目标。",
    "- Set the project's measurable research goals.",
    "Establish the Project's measurable research goals.",
  ].map((content) => ({ ...real, content }));
  assert.deepEqual(groupMemory([...goals, real]).get("goal"), [real]);
});
