import test from "node:test";
import assert from "node:assert/strict";
import { budgetEndTime, confirmedDeadline, parseTimeBudget } from "./research-time-budget.ts";
import { buildChatRequest, composeText } from "../../chat/lib/answer.ts";

test("the composer sends an explicit duration or an absolute instant and leaves ordinary text alone", () => {
  const now = Date.parse("2026-12-04T10:00:00Z");
  const answer = composeText("The previous simulation ran for 45 minutes.")!;
  const context = { history: [], conversationId: "session" };
  const duration = parseTimeBudget("duration", "30", now);
  assert.deepEqual(duration, { duration_minutes: 30 });
  assert.equal(budgetEndTime(duration!, now), now + 30 * 60_000);
  const end = parseTimeBudget("deadline", "2026-12-04T18:20:00+08:00", now);
  assert.deepEqual(end, { deadline_at: "2026-12-04T10:20:00.000Z" });
  assert.equal(budgetEndTime(end!, now), now + 20 * 60_000);
  for (const explicit of [duration, end]) {
    assert.deepEqual(buildChatRequest(answer, { ...context, timeBudget: explicit }).time_budget, explicit);
  }
  assert.equal("time_budget" in buildChatRequest(answer, context), false);
  assert.equal(parseTimeBudget("deadline", "2026-12-04T10:00:00Z", now), null);
  assert.equal(parseTimeBudget("deadline", "", now), null);
  for (const invalid of ["", "-1", "0", "0.5", "1e1000"]) {
    assert.equal(parseTimeBudget("duration", invalid, now), null);
  }
});

test("show the server's recorded deadline from a live event or recovered run", () => {
  const recorded = { deadline_at: "2026-12-04T10:19:50+00:00" };
  assert.equal(confirmedDeadline(recorded), recorded.deadline_at);
  assert.equal(confirmedDeadline({ duration_minutes: 30 }), null);
  assert.equal(confirmedDeadline({ deadline_at: "tomorrow" }), null);
});
