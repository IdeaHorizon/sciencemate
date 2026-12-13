import assert from "node:assert/strict";
import test from "node:test";
import { canManageScienceGoal, dragDestination, hasOpenGoal, toggleScienceGoal, type ScienceGoal } from "./science-goal.ts";
import { adaptCanonicalSession } from "./session-adapter.ts";
import { scienceGoalPath } from "./session-paths.ts";

const goal: ScienceGoal = {
  goalId: "g1", revision: 7, enabled: true, status: "running", goal: "Test the ranking reversal",
  manuscriptId: "", resourceUsage: null, round: 1, proposalVersion: 1, planVersion: 2, proposal: "Compare metrics",
  plan: "Add a control", gaps: ["Confirm data"], history: [], amendments: [],
  reason: "New evidence", nextStep: "Repeat baseline", remainingSeconds: 123, updatedAt: null,
};

test("the switch uses a session endpoint and an explicit revision with no project permissions", () => {
  assert.equal(scienceGoalPath("p /a", "s+b"), "/projects/p%20%2Fa/sessions/s%2Bb/science-goal");
  assert.deepEqual(toggleScienceGoal(goal, false), { action: "pause", expectedRevision: 7 });
  assert.deepEqual(toggleScienceGoal({ ...goal, enabled: false, status: "paused" }, true),
    { action: "enable", expectedRevision: 7 });
  assert.equal(toggleScienceGoal(goal, true), null);
});

test("drag direction sets the destination, a tap is left to native button activation", () => {
  assert.equal(dragDestination(0), null);
  assert.equal(dragDestination(-2), null);
  assert.equal(dragDestination(12), true);
  assert.equal(dragDestination(-12), false);
  assert.equal(toggleScienceGoal(goal, dragDestination(12)!), null);
});

test("project approval and session driving permissions are independent", () => {
  const session = { source: "canonical" as const, lifecycleStatus: "active" as const };
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["view", "drive"] }), true);
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["view", "manage_settings"] }), false);
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["drive"], lifecycleStatus: "archived" }), false);
  assert.equal(canManageScienceGoal({ ...session, capabilities: ["drive"], source: "fixture" }), false);
});

test("amendment and resume actions require an unfinished explicit goal", () => {
  for (const status of ["running", "paused", "blocked"] as const) {
    assert.equal(hasOpenGoal({ ...goal, status }), true);
  }
  for (const status of ["off", "ready", "completed", "ended"] as const) {
    assert.equal(hasOpenGoal({ ...goal, status }), false);
  }
  assert.equal(hasOpenGoal({ ...goal, goal: "", status: "blocked" }), false);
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
