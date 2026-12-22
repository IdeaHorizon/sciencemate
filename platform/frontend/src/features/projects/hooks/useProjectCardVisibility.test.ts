import test from "node:test";
import assert from "node:assert/strict";
import { observeProjectCard } from "./useProjectCardVisibility.ts";

test("only visible project rows subscribe, including when scrolling back", (t) => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "IntersectionObserver");
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, "IntersectionObserver", previous);
    else Reflect.deleteProperty(globalThis, "IntersectionObserver");
  });
  const watched = new Set<Element>();
  let report!: (entries: Pick<IntersectionObserverEntry, "target" | "isIntersecting">[]) => void;
  let observers = 0;
  let disconnected = false;
  class Viewport {
    constructor(callback: typeof report) { report = callback; observers++; }
    observe(row: Element) { watched.add(row); }
    unobserve(row: Element) { watched.delete(row); }
    disconnect() { disconnected = true; }
  }
  Object.defineProperty(globalThis, "IntersectionObserver", { configurable: true, value: Viewport });
  const first = { id: "first" } as Element;
  const second = { id: "second" } as Element;
  const visible = new Set<Element>();
  const watch = (row: Element) => observeProjectCard(row, (inView) => {
    if (inView) visible.add(row);
    else visible.delete(row);
  });
  const leaveFirst = watch(first);
  const leaveSecond = watch(second);
  assert.equal(observers, 1);
  assert.equal(visible.size, 0);
  report([{ target: first, isIntersecting: true }, { target: second, isIntersecting: false }]);
  assert.deepEqual([...visible], [first]);
  report([{ target: first, isIntersecting: false }, { target: second, isIntersecting: true }]);
  assert.deepEqual([...visible], [second]);
  leaveFirst?.();
  assert.equal(watched.has(first), false);
  assert.equal(disconnected, false);
  report([{ target: first, isIntersecting: true }, { target: second, isIntersecting: false }]);
  assert.equal(visible.size, 0);
  report([{ target: second, isIntersecting: true }]);
  assert.deepEqual([...visible], [second]);
  leaveSecond?.();
  assert.equal(watched.size, 0);
  assert.equal(disconnected, true);
});

test("project activity remains available without IntersectionObserver", () => {
  const states: boolean[] = [];
  observeProjectCard({} as Element, (visible) => states.push(visible));
  assert.deepEqual(states, [true]);
});
