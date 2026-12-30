import assert from "node:assert/strict";
import test from "node:test";
import { completionEstimate, DiagnosticsStreamError, elapsedLabel, readDiagnosticsStream, type ExportProgress } from "./diagnostics-stream.ts";

const encode = (s: string) => new TextEncoder().encode(s);
const event = (obj: object) => JSON.stringify(obj) + "\n";
const zip = Uint8Array.of(80, 75, 3, 4, 10, 255, 0, 13, 10);
const prefix = event({ type: "progress", stage: "redacting", percent: 31.5 })
  + event({ type: "zip", size: zip.length, filename: "diagnostics-qa.zip" });

function stream(...chunks: Uint8Array[]) {
  return new Response(new ReadableStream({
    start(c) {
      for (const chunk of chunks) c.enqueue(chunk);
      c.close();
    },
  }));
}

function read(response: Response, events: ExportProgress[] = []) {
  return readDiagnosticsStream(response, "qa", "detailed", new AbortController().signal, p => events.push(p));
}

test("every split, including coalesced binary data and JSON lines, preserves bytes", async () => {
  const bytes = Uint8Array.from([...encode(prefix), ...zip]);
  for (let index = 0; index <= bytes.length; index++) {
    const events: ExportProgress[] = [];
    const result = await read(stream(bytes.slice(0, index), bytes.slice(index)), events);
    assert.equal(result.filename, "diagnostics-qa.zip");
    assert.deepEqual(new Uint8Array(await result.blob.arrayBuffer()), zip);
    assert.deepEqual(events[0], { stage: "redacting", percent: 31.5 });
    assert.deepEqual(events.at(-1), { stage: "downloading", received: zip.length, total: zip.length });
  }
});

test("cancellation closes a quiet stream immediately and cannot return a ZIP", async () => {
  let cancelled = false;
  const response = new Response(new ReadableStream({
    start(c) { c.enqueue(encode(prefix)); },
    cancel() { cancelled = true; },
  }));
  const stop = new AbortController();
  const download = readDiagnosticsStream(response, "qa", "summary", stop.signal, () => stop.abort());
  await assert.rejects(download, { name: "AbortError" });
  assert.ok(cancelled);
  assert.equal(response.body?.locked, false);
});

test("an export error after HTTP 200 keeps localized detail and code", async () => {
  const detail = { code: "diagnostics_storage_full", message: "磁盘空间不足" };
  const message = encode(event({ type: "error", status: 503, detail }));
  const split = message.indexOf(0xe7) + 1;
  await assert.rejects(read(stream(message.slice(0, split), message.slice(split))), error => {
    assert.ok(error instanceof DiagnosticsStreamError);
    assert.equal(error.status, 503);
    assert.deepEqual(error.detail, detail);
    return true;
  });
});

test("reject malformed, oversized and incomplete frames, never accept paths from a server", async () => {
  for (const response of [
    stream(encode(prefix), zip.slice(1)), stream(encode(prefix), zip, zip),
    stream(encode("x".repeat(9000))), stream(encode("{}\n")),
    stream(encode(event({ type: "progress", stage: "invalid", percent: -1 }))),
  ]) await assert.rejects(read(response));
  const result = await read(stream(encode(prefix.replace("diagnostics-qa.zip", "../bad.zip")), zip));
  assert.equal(result.filename, "session-diagnostics-qa.zip");
});

test("estimate by processed fraction and measured time, also for long exports", () => {
  assert.equal(elapsedLabel(65), "01:05");
  assert.equal(elapsedLabel(3661), "1:01:01");
  assert.equal(completionEstimate({ stage: "preparing", percent: 0 }, 0, 90000), null);
  assert.equal(completionEstimate({ stage: "logs", percent: 15 }, 200, 700), null);
  assert.equal(completionEstimate({ stage: "reading", percent: 25 }, 1000, 61000), 241000);
  assert.equal(completionEstimate({ stage: "downloading", received: 500, total: 1000 }, 1000, 4000), 7000);
});
