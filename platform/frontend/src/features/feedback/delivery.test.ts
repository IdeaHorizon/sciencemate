import assert from "node:assert/strict";
import test from "node:test";

test("a configured receiver only sees opt-in counts, never headers, text or project URLs", async () => {
  const previous = process.env.NEXT_PUBLIC_SCIENCEMATE_METRICS_URL;
  const original = globalThis.fetch;
  const url = "https://receiver.invalid/v1/counts";
  process.env.NEXT_PUBLIC_SCIENCEMATE_METRICS_URL = url;
  const calls: RequestInit[] = [];
  globalThis.fetch = async (input, options) => {
    assert.equal(input, url);
    calls.push(options ?? {});
    return new Response(null, { status: calls.length === 1 ? 503 : 204 });
  };
  const metrics = await import("./metrics.ts");
  try {
    metrics.measure("chat")("ok");
    await metrics.sendCounts();
    assert.equal(calls.length, 0);
    metrics.enableMetrics("0.5.25", "Windows private");
    metrics.measure("diagnostics")("diagnostics_secret", "http_503");
    await metrics.sendCounts();
    assert.equal(metrics.metricsView()?.delivery, "failed");
    await metrics.sendCounts();
    assert.equal(metrics.metricsView()?.delivery, "sent");
    assert.equal(calls[0].body, calls[1].body);
    assert.doesNotMatch(String(calls[0].body), /private|secret/);
    assert.deepEqual(calls[0].headers, { "Content-Type": "application/json" });
    assert.equal(calls[0].credentials, "omit");
    assert.equal(calls[0].referrerPolicy, "no-referrer");
    assert.equal(calls[0].redirect, "error");
    metrics.measure("summary")("network");
    metrics.disableMetrics();
    await metrics.sendCounts();
    assert.equal(calls.length, 2);
  } finally {
    metrics.disableMetrics();
    globalThis.fetch = original;
    if (previous === undefined) delete process.env.NEXT_PUBLIC_SCIENCEMATE_METRICS_URL;
    else process.env.NEXT_PUBLIC_SCIENCEMATE_METRICS_URL = previous;
  }
});
