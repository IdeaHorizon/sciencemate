import assert from "node:assert/strict";
import test from "node:test";
import { API_BASE_URL, ApiClient } from "./api.ts";
import { DEFAULT_OPERATION_MODE, OPERATION_MODES, projectApproval } from "./operation-mode.ts";

test("new projects default to autonomous while existing projects keep their policy", () => {
  assert.equal(DEFAULT_OPERATION_MODE, "autonomous");
  for (const mode of OPERATION_MODES) {
    assert.deepEqual(projectApproval({ operation_mode: mode }), { mode, wildcard: false });
  }
  assert.equal(projectApproval(null).mode, null);
  assert.equal(projectApproval({ operation_mode: "newer-mode" }).mode, null);
});

test("creation and mode changes send only the selected mode, never cached grants", async () => {
  const calls: unknown[] = [];
  const client = new ApiClient((async (url, init) => {
    calls.push([init?.method, String(url), JSON.parse(String(init?.body))]);
    return new Response("{}", { status: 200 });
  }) as typeof fetch);
  for (const operation_mode of OPERATION_MODES) {
    await client.createProject({ name: "Research", operation_mode });
    await client.updateProjectConfig("project", { operation_mode });
    assert.deepEqual(calls.splice(0), [
      ["POST", API_BASE_URL + "/projects/", { name: "Research", operation_mode }],
      ["PATCH", API_BASE_URL + "/projects/project/config", { operation_mode }],
    ]);
  }
});

test("the wildcard badge reflects the latest server config, including same-mode revocation", () => {
  for (const operation_mode of ["autonomous", "unattended"]) {
    const config = { operation_mode, autonomous_authorized_risk_classes: [" * ", "job", "*"] };
    assert.deepEqual(projectApproval(config), { mode: "unattended", wildcard: true });
  }
  for (const mode of OPERATION_MODES) {
    const refreshed = { operation_mode: mode, autonomous_authorized_risk_classes: ["job"] };
    assert.deepEqual(projectApproval(refreshed), { mode, wildcard: false });
  }
});

test("continuous research stays distinct from legacy blanket approval", () => {
  assert.ok(OPERATION_MODES.includes("continuous_research"));
  assert.deepEqual(projectApproval({
    operation_mode: "continuous_research", autonomous_authorized_risk_classes: ["*"],
  }), { mode: "continuous_research", wildcard: true });
});
