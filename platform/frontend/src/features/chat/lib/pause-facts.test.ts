import test from "node:test";
import assert from "node:assert/strict";
import { extractPauseBrief, summarizePauseFacts } from "./pause-facts.ts";

test("extractPauseBrief strips ASCII banners and machine headers while keeping substantive summary", () => {
  const context = [
    "══════════════════════════════════════════════════════════════════",
    "NODE COMPLETED: writing  (run_id: 1794540653-5785e3)",
    "══════════════════════════════════════════════════════════════════",
    "",
    "📦 Produced",
    "  • manuscript__Iterated-Scaffold-Self-Modification-Under-Dev-Set-Selection",
    "    21-page PDF, all hard lines pass, 0 overfull, 59/59 references resolved. One critical left: table 3 caption mismatch.",
  ].join("\n");

  const brief = extractPauseBrief(context, "decision");
  assert.equal(
    brief,
    "21-page PDF, all hard lines pass, 0 overfull, 59/59 references resolved. One critical left: table 3 caption mismatch.",
  );
});

test("extractPauseBrief surfaces failure alerts cleanly when an earlier authorized action failed", () => {
  const context = [
    "⚠️ 运行时尝试执行你选的 'revise'（目标 'writing'）但失败了：run_node 返回 status=error",
    "",
    "══════════════════════════════════════════════════════════════════",
    "NODE COMPLETED: writing  (run_id: 1794540653-5785e3)",
    "══════════════════════════════════════════════════════════════════",
  ].join("\n");

  const brief = extractPauseBrief(context, "human_input");
  assert.equal(
    brief,
    "运行时尝试执行你选的 'revise'（目标 'writing'）但失败了：run_node 返回 status=error",
  );
});

test("extractPauseBrief returns null for permission pauses (already shown open in full)", () => {
  assert.equal(extractPauseBrief("Tool: submit_job\nCommand: sbatch run.sh", "permission"), null);
});

test("summarizePauseFacts separates known human facts from unknown technical keys", () => {
  const result = summarizePauseFacts({ reviewFailed: true, reviewFailedReason: "C1 mismatch", customKey: 42 }, "zh");
  assert.equal(result.forPeople.length, 2);
  assert.deepEqual(result.technical, ["customKey: 42"]);
});
