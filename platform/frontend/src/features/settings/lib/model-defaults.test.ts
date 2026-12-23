import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

test("设置页说明目标窗口和未知模型的兜底窗口", () => {
  const core = readFileSync(new URL("../../../../../../core/harness.py", import.meta.url), "utf8");
  const page = readFileSync(new URL("../components/ModelConnections.tsx", import.meta.url), "utf8");
  for (const name of ["DEFAULT_MAX_CONTEXT_TOKENS", "UNKNOWN_MODEL_CONTEXT_TOKENS"]) {
    const match = core.match(new RegExp(`^${name} = ([0-9_]+)`, "m"));
    assert.ok(match);
    assert.ok(page.includes(match[1].replaceAll("_", "")), name);
  }
});
