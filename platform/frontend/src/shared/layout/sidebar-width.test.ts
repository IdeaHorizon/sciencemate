import assert from "node:assert/strict";
import test from "node:test";
import { sidebarWidth } from "./sidebar-width.ts";

test("the main pane keeps its space when restoring or resizing a wide sidebar", () => {
  assert.equal(sidebarWidth(0, 1600), 252);
  assert.equal(sidebarWidth(NaN, 1600), 252);
  assert.equal(sidebarWidth(105, 1600), 208);
  assert.equal(sidebarWidth(1000, 1600), 600);
  assert.equal(sidebarWidth(440, 801), 241);
  assert.equal(sidebarWidth(440, 1280), 440);
});
