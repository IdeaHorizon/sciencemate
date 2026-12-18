import assert from "node:assert/strict";
import test from "node:test";
import type { Method } from "../types.ts";
import { methodActions, needsReason } from "./methods.ts";

const record: Method = {
  id: "trial", revision: "r2", expected_head: "r1", head: "r1", can_rollback: false, name: "trial",
  description: "", reasoning: "", status: "pending", guard: {}, nodes: [], dependencies: [],
  reasons: [], proof: null, diff: "", truncated: false,
};

test("project proposal approval and activation are separate capabilities", () => {
  assert.deepEqual(methodActions(record, false, true), []);
  assert.deepEqual(methodActions(record, true, false), ["accept", "reject"]);
  assert.deepEqual(methodActions({ ...record, truncated: true }, true, true), ["reject"]);
  assert.deepEqual(methodActions({ ...record, status: "unverified" }, true, true), []);
  const candidate = { ...record, status: "verified" as const };
  assert.deepEqual(methodActions(candidate, true, false), []);
  assert.deepEqual(methodActions(candidate, false, true), ["activate"]);
  assert.deepEqual(methodActions({ ...candidate, head: "r3" }, true, true), []);
  assert.deepEqual(methodActions({ ...candidate, can_rollback: true }, true, true), ["rollback"]);
});

test("a confirmed failure requires a reason to withdraw, restricted versions stay off", () => {
  assert.deepEqual(methodActions({ ...record, status: "active" }, true, true), ["withdraw"]);
  assert.equal(needsReason("withdraw"), true);
  assert.deepEqual(methodActions({ ...record, status: "restricted" }, true, true), []);
});
