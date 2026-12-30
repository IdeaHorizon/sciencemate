import assert from "node:assert/strict";
import test from "node:test";
import { sidebarPinned, sidebarWidth } from "./sidebar-width.ts";

test("the main pane keeps its space when restoring or resizing a wide sidebar", () => {
  assert.equal(sidebarWidth(0, 1600), 252);
  assert.equal(sidebarWidth(NaN, 1600), 252);
  assert.equal(sidebarWidth(105, 1600), 208);
  assert.equal(sidebarWidth(1000, 1600), 600);
  assert.equal(sidebarWidth(440, 801), 241);
  assert.equal(sidebarWidth(440, 1280), 440);
});

test("docking keeps a usable chat column and restores the preference after a narrow window", () => {
  assert.equal(sidebarPinned(true, 768), true);
  assert.equal(sidebarPinned(true, 479), false);
  assert.equal(sidebarPinned(true, 480), true);
  assert.equal(sidebarPinned(false, 1440), false);
  for (const viewport of [480, 510, 528, 600, 768, 800]) {
    assert.ok(sidebarWidth(440, viewport) >= 160);
    assert.ok(viewport - sidebarWidth(440, viewport) >= 320);
  }
});
