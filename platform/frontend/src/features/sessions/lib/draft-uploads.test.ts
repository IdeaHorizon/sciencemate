import test from "node:test";
import assert from "node:assert/strict";
import { addUpload, submissionFiles, uploadGroups, uploadIssue } from "./draft-uploads.ts";

test("local choices stay distinct from server inventory and other tabs", () => {
  const [a, b] = uploadGroups([
    { name: "station.csv", staged: true, uploadId: "a", sha256: "first", sizeBytes: 2048 },
    { name: "station.csv", staged: true, uploadId: "b", sha256: "second" },
    { name: "old.csv" },
    { name: "busy.csv", staged: true },
  ]);
  assert.deepEqual(a.labels, ["station.csv · 2.0 KB · first"]);
  const firstTab = addUpload([], a);
  assert.equal(uploadIssue(firstTab), undefined);
  assert.equal(uploadIssue([a, b]), "duplicate");
  assert.equal(uploadIssue(Array.from({ length: 33 }, (_, i) => ({ ...a, names: [String(i)] }))), "limit");
  assert.deepEqual(submissionFiles(firstTab).uploadIds, ["a"]);
  assert.deepEqual(submissionFiles(addUpload([], b)).uploadIds, ["b"]);
  assert.deepEqual(submissionFiles([]).uploadIds, []);
  assert.deepEqual(submissionFiles(addUpload(firstTab, a)).uploadIds, ["a"]);
});

test("an explicit retry includes its entire batch and can be replaced or removed", () => {
  const groups = uploadGroups([
    { name: "station.csv", staged: true, retryOf: "old" },
    { name: "spec.md", staged: true, retryOf: "old" },
    { name: "another.txt", staged: true, retryOf: "another" },
    { name: "new.txt", staged: true, uploadId: "new" },
    { name: "pending", staged: true },
  ]);
  assert.equal(groups.length, 3);
  assert.deepEqual(groups[0].labels, ["station.csv", "spec.md"]);
  const picked = addUpload([groups[2]], groups[0]);
  assert.deepEqual(submissionFiles(picked), { uploadIds: ["new"], retryOf: "old" });
  assert.deepEqual(submissionFiles(addUpload(picked, groups[1])), { uploadIds: ["new"], retryOf: "another" });
  assert.equal(submissionFiles(picked.filter(row => !row.retryOf)).retryOf, undefined);
});

test("previewed uploads require an explicit click and never select a newer namesake", () => {
  const [saved, newer] = uploadGroups([
    { staged: true, name: "station.csv", sha256: "original", retryOf: "preview" },
    { staged: true, name: "station.csv", sha256: "replaced", uploadId: "second" },
  ]);
  assert.equal(submissionFiles([]).retryOf, undefined);
  const selected = addUpload([], saved);
  assert.deepEqual(submissionFiles(selected), { uploadIds: [], retryOf: "preview" });
  assert.equal(uploadIssue(addUpload(selected, newer)), "duplicate");
  assert.deepEqual(saved.labels, ["station.csv · original"]);
});
