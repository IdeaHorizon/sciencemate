import assert from "node:assert/strict";
import test from "node:test";
import type { ModelBackend } from "@/lib/api";
import { deduplicateModelBackends, modelBackendDisplayName, modelBackendModelLabel, modelConcurrencyGroups } from "./model-backend-presentation.ts";

function backend(overrides: Partial<ModelBackend>): ModelBackend {
  return {
    id: "id",
    provider: "demo",
    display_name: "Legacy product demo",
    model: "atrium-demo-v1",
    base_url: null,
    status: "ready",
    is_default: false,
    scope: "platform",
    has_api_key: false,
    editable: false,
    ...overrides,
  };
}

test("demo aliases with the same model collapse to one stable connection", () => {
  const items = deduplicateModelBackends([
    backend({ id: "legacy", provider: "demo", base_url: null }),
    backend({ id: "local", provider: "local_demo", base_url: "local://demo", is_default: true }),
  ]);
  assert.equal(items.length, 1);
  assert.equal(items[0].id, "local");
  assert.equal(modelBackendDisplayName(items[0], "en"), "Local demonstration model");
  assert.equal(modelBackendModelLabel(items[0], "en"), "Deterministic local runtime");
  assert.equal(modelBackendDisplayName(items[0], "zh"), "本机演示模型");
  assert.equal(`${modelBackendDisplayName(items[0], "en")} ${modelBackendModelLabel(items[0], "en")}`.toLowerCase().includes("atrium"), false);
});

test("real endpoints remain distinct when provider and model match", () => {
  const items = deduplicateModelBackends([
    backend({ id: "one", provider: "openai", model: "model-a", base_url: "https://one.example/v1" }),
    backend({ id: "two", provider: "openai", model: "model-a", base_url: "https://two.example/v1" }),
  ]);
  assert.equal(items.length, 2);
});

test("one limit per service across models, excluding older and read-only connections", () => {
  const limit = { endpoint: "https://one.example", source: "runtime" as const, capacity: 3, fallback: 3 };
  const groups = modelConcurrencyGroups([
    backend({ id: "older", editable: true }),
    backend({ id: "shared", editable: false, concurrency: limit }),
    backend({ id: "a", display_name: "Chat", editable: true, concurrency: limit }),
    backend({ id: "b", display_name: "Vision", editable: true, concurrency: limit }),
    backend({ id: "c", display_name: "Other", editable: true, concurrency: { ...limit, endpoint: "https://two.example" } }),
  ]);
  assert.deepEqual(groups.map(({ id, names }) => [id, names]), [["a", ["Chat", "Vision"]], ["c", ["Other"]]]);
  assert.equal(groups[0].limit.capacity, 3);
});
