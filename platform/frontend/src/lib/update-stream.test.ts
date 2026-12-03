import test from "node:test";
import assert from "node:assert/strict";
import { ApiClient } from "./api.ts";
import { readUpdateStream } from "./update-stream.ts";

function stream(events: unknown[]) {
  const bytes = new TextEncoder().encode(": keep-alive\r\n\r\n" + events.map((event) =>
    `data: ${JSON.stringify(event)}\r\n\r\n`).join(""));
  let offset = 0;
  return new Response(new ReadableStream({
    pull(controller) {
      if (offset === bytes.length) return controller.close();
      controller.enqueue(bytes.slice(offset, offset + 7));
      offset = Math.min(offset + 7, bytes.length);
    },
  }), { headers: { "content-type": "text/event-stream" } });
}

test("install sends auth, language and progress preference to this computer", async () => {
  const progress = { type: "progress", stage: "downloading", downloaded_bytes: 12, total_bytes: 24, bytes_per_second: 6 };
  const observed: unknown[] = [];
  const client = new ApiClient((async (url, options) => {
    assert.ok(String(url).endsWith("/update/install"));
    const headers = new Headers(options?.headers);
    assert.equal(headers.get("Authorization"), "Bearer local-token");
    assert.equal(headers.get("X-Interface-Language"), "zh");
    assert.equal(headers.get("X-Project"), null);
    assert.equal(headers.get("Accept"), "text/event-stream");
    assert.equal(options?.method, "POST");
    return stream([progress, { type: "done", status: { staged_version: "0.5.15" } }]);
  }) as typeof fetch);
  client.setToken("local-token");
  client.speaking("zh");
  client.askingAbout({ project: "remote-project" });
  assert.equal((await client.installUpdate((event) => observed.push(event))).staged_version, "0.5.15");
  assert.deepEqual(observed, [progress]);
});

test("errors survive split UTF-8 frames and a truncated stream never counts as success", async () => {
  await assert.rejects(readUpdateStream(stream([{ type: "error", message: "摘要校验失败" }]), () => {}, "cut"), /摘要校验失败/);
  await assert.rejects(readUpdateStream(stream([{ type: "progress", stage: "verifying" }]), () => {}, "cut"), /cut/);
});

test("older JSON backends remain compatible and HTTP failures are errors", async () => {
  const client = new ApiClient((async () => new Response(JSON.stringify({ staged_version: "0.5.15" }))) as typeof fetch);
  assert.equal((await client.installUpdate()).staged_version, "0.5.15");
  const denied = new ApiClient((async () => new Response(JSON.stringify({ detail: "already installing" }), { status: 409 })) as typeof fetch);
  await assert.rejects(denied.installUpdate(), /already installing/);
});
