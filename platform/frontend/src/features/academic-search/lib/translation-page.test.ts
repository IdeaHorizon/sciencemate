import assert from "node:assert/strict";
import test from "node:test";
import { translatePage } from "./translation-page.ts";

const page = Array.from({ length: 20 }, (_, i) => i);

test("switching pages stops unfinished batches even if a transport ignores cancellation", async () => {
  let requests = 0;
  const pending: Promise<boolean>[] = [];
  const signals: AbortSignal[] = [];
  for (let i = 0; i < 3; i++) {
    const controller = new AbortController();
    pending.push(translatePage(page, controller.signal, async (_, signal) => {
      requests++;
      signals.push(signal);
      await Promise.resolve();
      return true;
    }));
    controller.abort();
  }
  assert.deepEqual(await Promise.all(pending), [false, false, false]);
  assert.equal(requests, 9);
  assert.ok(signals.every(signal => signal.aborted));
});

test("active page translates every paper once, keeping failures local", async () => {
  const requests: number[][] = [];
  const status = await translatePage(page, new AbortController().signal, async batch => {
    requests.push(batch);
    if (batch.includes(4)) throw Error("translation unavailable");
    return true;
  });
  assert.equal(status, false);
  assert.equal(requests.length, 7);
  assert.deepEqual(requests.flat(), page);
});
