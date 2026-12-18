import assert from "node:assert/strict";
import test from "node:test";
import { stopConfirmationDelay } from "./stop-confirmation.ts";

test("a stop resumes its original deadline even after reopening the session", () => {
  const since = "2026-12-18T02:00:00Z";
  const start = Date.parse(since);
  assert.equal(stopConfirmationDelay(since, start + 18 * 60_000), 0);
  assert.equal(stopConfirmationDelay(since, start + 15_000), 45_000);
  assert.equal(stopConfirmationDelay(since, start - 5_000), 60_000);
  assert.equal(stopConfirmationDelay(null, start), 60_000);
  assert.equal(stopConfirmationDelay("bad", start), 60_000);
});
