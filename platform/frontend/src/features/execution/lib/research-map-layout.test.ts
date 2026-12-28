import test from "node:test";
import assert from "node:assert/strict";
import { bandHeight, mapBands, stationX, WIDTH } from "./research-map-layout.ts";

const stations = ["analysis", "observation", "experiment", "derivation", "writing"]
  .map(nodeType => ({nodeType, visits: 1, running: false}));
const edges = [[0, 1], [1, 2], [0, 4], [4, 0], [2, 1], [4, 2]].map(([a, b]) => ({
  from: stations[a].nodeType, to: stations[b].nodeType, count: 1, active: false,
}));
const model = {stations, edges, rows: []};

test("each arc lands in the middle of its column, with returns on their own side", () => {
  const {forward, backward} = mapBands(model);
  assert.equal(forward.length, 3);
  assert.equal(backward.length, 3);
  for (const arc of forward) assert.ok(arc.x1 < arc.x2);
  for (const arc of backward) assert.ok(arc.x1 > arc.x2);
  assert.equal(forward[0].x1, WIDTH / 10);
  assert.equal(forward[2].x2, WIDTH * 0.9);
  assert.equal(stationX(0, 1), WIDTH / 2);
  assert.ok(forward[2].rise > forward[0].rise);
});

test("no empty bands, fixed vertical budget even for a five-station round trip", () => {
  assert.equal(bandHeight([]), 0);
  const {forward, backward} = mapBands(model);
  for (const arcs of [forward, backward]) {
    assert.ok(bandHeight(arcs) <= 35);
    for (const arc of arcs) assert.ok(arc.rise + 3 < bandHeight(arcs));
  }
});

test("focusing one station shows just its incoming and outgoing transitions", () => {
  const {forward, backward} = mapBands(model, "experiment");
  assert.deepEqual(forward.map(a => a.edge), [edges[1]]);
  assert.deepEqual(backward.map(a => a.edge), [edges[4], edges[5]]);
});
