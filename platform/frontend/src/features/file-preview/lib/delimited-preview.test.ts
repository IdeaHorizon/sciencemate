import assert from "node:assert/strict";
import test from "node:test";
import { delimitedPreview, likelyHeader } from "./delimited-preview.ts";

test("preserves quoted separators, escaped quotes, line endings, empty fields and numeric precision", () => {
  assert.deepEqual(delimitedPreview("text/csv", '\uFEFFname,raw,n\r\n"x,""y""",01.000,\r\n"a\nb",=A1,4'), [
    ["name", "raw", "n"], ['x,"y"', "01.000", ""], ["a\nb", "=A1", "4"],
  ]);
  assert.deepEqual(delimitedPreview("text/tab-separated-values", "甲\t乙\r0\t1\r2\t3\r"), [["甲","乙"],["0","1"],["2","3"]]);
  assert.deepEqual(delimitedPreview("text/csv", "a,b\n,"), [["a","b"],["",""]]);
});

test("keeps irregular, incomplete, oversized and non-tabular previews as text", () => {
  for (const text of ["x", "a,b", "a,b\nc", "a\nb", 'a,b\n"c,d', 'a,b\n"c"x,d', 'a,b\nc",d', "a,b\n".repeat(3001)]) {
    assert.equal(delimitedPreview("text/csv", text), null);
  }
  assert.equal(delimitedPreview("text/csv", "x,y\n1,2", true), null);
  assert.equal(delimitedPreview("text/plain", "x,y\n1,2"), null);
});

test("defaults to a header only for unique, label-like values", () => {
  assert.equal(likelyHeader(["温度", "replica", "mean_abs_m"]), true);
  assert.equal(likelyHeader(["1.6", "4", "0.96"]), false);
  assert.equal(likelyHeader(["Sample", "Sample"]), false);
});
