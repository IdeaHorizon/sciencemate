import assert from "node:assert/strict";
import test from "node:test";
import { nextMaterialName } from "./material-name.ts";

test("save a conflicting upload under a distinct version without renaming the original", () => {
  assert.equal(nextMaterialName("pairs.csv", ["pairs.csv", "Pairs-v2.csv"]), "pairs-v3.csv");
  assert.equal(nextMaterialName("观测-v2.tar.gz", []), "观测-v3.tar.gz");
  assert.equal(nextMaterialName("dataset", []), "dataset-v2");
  assert.equal(nextMaterialName("foo.bar.csv", []), "foo.bar-v2.csv");
  assert.ok(Buffer.byteLength(nextMaterialName("站".repeat(80) + ".csv", [])) <= 251);
});
