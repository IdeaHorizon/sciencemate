import test from "node:test";
import assert from "node:assert/strict";
import type { CatalogEntry } from "../../../lib/api.ts";
import { outputStatus } from "./output-status.ts";

const entry = (patch: Partial<CatalogEntry> = {}): CatalogEntry => ({
  artifactId: "paper", kind: "manuscript", name: "Paper", ownerNode: "writing", version: 1,
  frozen: false, permanent: true, tier: "deliverable", isDeliverable: true,
  recordPath: "paper/record.json", files: ["paper/manuscript.pdf", "paper/manuscript-source.zip"],
  createdAt: "", frozenAt: "", producedByRunId: "author", deliveryBasis: "registered", ...patch,
});

test("author readiness and saved bytes do not assert independent scientific approval", () => {
  assert.equal(outputStatus(entry({ qualityStatus: "ready" })), "ready");
  assert.equal(outputStatus(entry({ qualityStatus: "draft" })), "draft");
  assert.equal(outputStatus(entry({ qualityStatus: "needs_research" })), "needs_research");
  assert.equal(outputStatus(entry({ qualityStatus: "future-stage" })), "submitted");
  assert.equal(outputStatus(entry({ qualityStatus: "ready", workingCopyMatches: false })), "saved_revision");
});

test("an invalidated submission cannot keep a legacy finalized badge", () => {
  assert.equal(outputStatus(entry({ frozen: true, deliveryBasis: "stale_submission", qualityStatus: "ready", isDeliverable: false })), "changed");
  assert.equal(outputStatus(entry({ frozen: true, deliveryBasis: "excluded", isDeliverable: false })), "working");
  assert.equal(outputStatus(entry({ frozen: true, deliveryBasis: undefined, qualityStatus: undefined })), "finalized");
});
