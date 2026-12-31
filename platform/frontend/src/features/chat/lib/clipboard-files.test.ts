import assert from "node:assert/strict";
import test from "node:test";

import { takeFilePaste } from "./clipboard-files.ts";

const item = (file: File | null) => ({ kind: "file", getAsFile: () => file });

function paste(files: File[], items: ReturnType<typeof item>[], types: string[]) {
  let prevented = 0;
  const result = takeFilePaste({ clipboardData: { files, items, types }, preventDefault: () => prevented++ });
  assert.equal(prevented, result === null ? 0 : 1);
  return result;
}

test("a copied batch takes precedence over filename text, once, in clipboard order", () => {
  const files = [new File(["solid"], "geometry.step"), new File(["pdf"], "paper.pdf")];
  const result = paste(files, files.map(item), ["text/plain", "Files"]);
  assert.deepEqual(result, files);
  assert.equal(result?.[0], files[0]);
  assert.equal(result?.[1], files[1]);
});

test("items-only paste handles screenshots and multiple files", async () => {
  const photo = new File(["bytes"], "", { type: "image/png" });
  const file = new File(["1"], "data.csv");
  const result = paste([], [item(photo), item(file)], ["Files"]);
  assert.ok(result);
  assert.match(result[0].name, /\.png$/);
  assert.equal(result[0].type, "image/png");
  assert.equal(await result[0].text(), "bytes");
  assert.equal(result[1], file);
});

test("text and code retain native or long-text paste, inaccessible files never paste their names", () => {
  assert.equal(paste([], [{ kind: "string", getAsFile: () => null }], ["text/plain"]), null);
  assert.deepEqual(paste([], [item(null)], ["Files", "text/plain"]), []);
  assert.deepEqual(paste([], [], ["Files"]), []);
});
