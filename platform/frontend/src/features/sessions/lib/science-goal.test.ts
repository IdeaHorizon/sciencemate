import assert from "node:assert/strict";
import test from "node:test";
import { canManageScienceGoal, hasSavedMandate, toggleScienceGoal, type ScienceGoal } from "./science-goal.ts";
import { adaptCanonicalSession } from "./session-adapter.ts";
import { scienceGoalPath } from "./session-paths.ts";

const goal: ScienceGoal = { revision: 7, enabled: true, goal: "Compare baselines", status: "running" };

test("ordinary sessions never offer an optional research mode", () => {
  assert.equal(hasSavedMandate(null), false);
  assert.equal(hasSavedMandate({ ...goal, status: "ready", goal: "" }), false);
  assert.equal(hasSavedMandate({ ...goal, status: "ended" }), false);
  assert.equal(hasSavedMandate({ ...goal, status: "completed" }), false);
  assert.equal(hasSavedMandate({ ...goal, status: "paused", enabled: false }), true);
  assert.equal(hasSavedMandate(goal), true);
});

test("controls for saved mandates are scoped by session and revision", () => {
  assert.equal(scienceGoalPath("p /a", "s+b"), "/projects/p%20%2Fa/sessions/s%2Bb/science-goal");
  assert.deepEqual(toggleScienceGoal(goal), { action: "disable", expectedRevision: 7 });
  assert.deepEqual(toggleScienceGoal({ ...goal, enabled: false }), { action: "enable", expectedRevision: 7 });
});

test("project approval and session driving permissions are independent", () => {
  const session = { source: "canonical" as const, lifecycleStatus: "active" as const };
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["view", "drive"] }), true);
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["view", "manage_settings"] }), false);
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["drive"], lifecycleStatus: "archived" }), false);
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["drive"], source: "fixture" }), false);
});

test("reading one session never seeds another with its goal, drafts or progress", () => {
  const payload = {
    projectId: "p", title: "Trial", lifecycleStatus: "active" as const,
    createdAt: "", updatedAt: "", executionView: {
      phase: "ended", outcome: "ok", waitingOn: null, canStop: false, label: "Done", answer: { via: "composer" },
    },
  };
  const first = adaptCanonicalSession({ ...payload, id: "a", scienceGoal: goal }, "en");
  const second = adaptCanonicalSession({ ...payload, id: "b" }, "en");
  assert.deepEqual(first.scienceGoal, goal);
  assert.equal(second.scienceGoal, undefined);
});
