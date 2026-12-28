import test from "node:test";
import assert from "node:assert/strict";
import { projectRunActivity } from "../../execution/lib/run-activity-detail.ts";
import { unrecoveredFailedTools } from "../../execution/lib/failure-surface.ts";
import { buildChildTimeline } from "../../execution/lib/run-activity-timeline.ts";
import { summarizeChildStep } from "../../execution/lib/child-step-summary.ts";
import { projectSessionLiveBanner } from "../lib/session-live-banner.ts";
import { sessionInputPlan } from "../lib/answer-affordance.ts";
import {
  SHOWCASE_HITL_DECISION_ID,
  SHOWCASE_HITL_PERMISSION_ID,
  SHOWCASE_LIVE_CHILD_ID,
  showcaseMessageFixtures,
  showcaseRunBundle,
  showcaseSessionFixtures,
} from "./showcase-runs.ts";

test("live child showcase projects completed + running children, quiet prep batch, and top live banner", () => {
  for (const lang of ["zh", "en"] as const) {
    const session = showcaseSessionFixtures("demo", lang).find((s) => s.id === SHOWCASE_LIVE_CHILD_ID);
    assert.ok(session);
    const runId = session.execution.runId;
    assert.ok(runId);
    const bundle = showcaseRunBundle("demo", SHOWCASE_LIVE_CHILD_ID, runId, lang);
    assert.ok(bundle);
    const activity = projectRunActivity(bundle.events, false, lang);

    const childSteps = activity.steps.filter((step) => step.kind === "child");
    assert.equal(childSteps.length, 2);
    assert.equal(childSteps[0].status, "completed");
    assert.equal(childSteps[1].status, "running");

    // Self-healed transient failure inside the completed child must not leak as unrecovered error
    assert.deepEqual(unrecoveredFailedTools([childSteps[0]]), []);

    const activeSummary = summarizeChildStep(
      childSteps[1],
      activity.narration.filter((n) => n.runId === childSteps[1].runId),
      activity.workspaceChanges.filter((c) => c.runId === childSteps[1].runId),
      lang,
    );
    assert.ok(activeSummary.headline);
    assert.equal(activeSummary.headline, childSteps[1].currentStatus);
    assert.ok(activeSummary.hasDetails);
    const notes = buildChildTimeline(childSteps[1], activity.narration).filter(item => item.kind === "narration");
    assert.ok(notes.length >= 2);

    const banner = projectSessionLiveBanner({
      turnRunning: true,
      waitingPause: null,
      events: bundle.events,
      lang,
    });
    assert.equal(banner?.kind, "running");
    assert.ok(banner && banner.kind === "running" && banner.headline.length > 0);
  }
});

test("HITL decision and permission showcases anchor cleanly into sessionInputPlan and top waiting strip", () => {
  for (const lang of ["zh", "en"] as const) {
    const sessions = showcaseSessionFixtures("demo", lang);

    const decision = sessions.find((s) => s.id === SHOWCASE_HITL_DECISION_ID);
    assert.ok(decision);
    const decisionMessages = showcaseMessageFixtures(SHOWCASE_HITL_DECISION_ID, lang);
    assert.ok(decisionMessages);
    const decisionPlan = sessionInputPlan({
      session: decision,
      messages: decisionMessages.map((m) => ({
        id: m.id,
        role: m.role,
        text: m.content,
        createdAt: m.createdAt,
        runId: m.runId ?? undefined,
        offerId: m.offerId ?? undefined,
        sequence: m.sequence,
      })),
      sending: false,
      lang,
    });
    assert.equal(decisionPlan.kind, "prompt");
    assert.equal(decisionPlan.pause.options?.length, 5);
    assert.equal(decisionPlan.pause.options?.[0]?.recommended, true);
    assert.ok(decisionPlan.anchorMessageId);

    const decisionBanner = projectSessionLiveBanner({
      turnRunning: false,
      waitingPause: decisionPlan.pause,
      events: undefined,
      lang,
    });
    assert.equal(decisionBanner?.kind, "waiting");
    assert.equal(decisionBanner && decisionBanner.kind === "waiting" && decisionBanner.isPermission, false);

    const permission = sessions.find((s) => s.id === SHOWCASE_HITL_PERMISSION_ID);
    assert.ok(permission);
    const permissionMessages = showcaseMessageFixtures(SHOWCASE_HITL_PERMISSION_ID, lang);
    assert.ok(permissionMessages);
    const permPlan = sessionInputPlan({
      session: permission,
      messages: permissionMessages.map((m) => ({
        id: m.id,
        role: m.role,
        text: m.content,
        createdAt: m.createdAt,
        runId: m.runId ?? undefined,
        offerId: m.offerId ?? undefined,
        sequence: m.sequence,
      })),
      sending: false,
      lang,
    });
    assert.equal(permPlan.kind, "prompt");
    assert.equal(permPlan.pause.kind, "permission");
    assert.equal(permPlan.pause.options?.length, 3);
    assert.equal(permPlan.pause.options?.[0]?.recommended, true);

    const permBanner = projectSessionLiveBanner({
      turnRunning: false,
      waitingPause: permPlan.pause,
      events: undefined,
      lang,
    });
    assert.equal(permBanner?.kind, "waiting");
    assert.equal(permBanner && permBanner.kind === "waiting" && permBanner.isPermission, true);
  }
});
