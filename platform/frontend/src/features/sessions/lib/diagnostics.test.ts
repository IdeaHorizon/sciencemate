import test from "node:test";
import assert from "node:assert/strict";
import { diagnosticsFailureMessage, diagnosticsFilename, looksLikeDiagnosticsZip } from "./diagnostics.ts";

test("服务器给的文件名原样用", () => {
  assert.equal(
    diagnosticsFilename('attachment; filename="session-diagnostics-f4a5d198-20260923-163302.zip"', "f4a5d198-d838"),
    "session-diagnostics-f4a5d198-20260923-163302.zip",
  );
});

test("没给文件名、或给的名字带路径，就自己拼一个，不照着路径存", () => {
  assert.equal(diagnosticsFilename(null, "f4a5d198-d838"), "session-diagnostics-f4a5d198.zip");
  assert.equal(
    diagnosticsFilename('attachment; filename="../../evil.zip"', "f4a5d198-d838"),
    "session-diagnostics-f4a5d198.zip",
  );
});

test("旧的组织服务器没有这个接口：说该升级哪一边，而不是一句出错了", () => {
  const message = diagnosticsFailureMessage(404, "Not Found", "zh");
  assert.match(message, /升级/);
  assert.match(message, /组织服务器/);
});

test("会话不在了就照后端的话说，不冒充成版本问题", () => {
  const message = diagnosticsFailureMessage(404, "Session not found", "zh");
  assert.doesNotMatch(message, /升级/);
  assert.match(message, /Session not found/);
});

test("后端没给原因时至少说出状态码", () => {
  assert.match(diagnosticsFailureMessage(500, { weird: true }, "en"), /HTTP 500/);
});

test("结构化错误显示原因、错误码和服务端请求编号，忽略未经筛选的其他字段", () => {
  const message = diagnosticsFailureMessage(503, {
    code: "diagnostics_deadline", message: "打包超时", request_id: "a1b2c3d4", detail: "private",
  }, "zh", "relay-id");
  assert.match(message, /打包超时.*diagnostics_deadline.*a1b2c3d4/);
  assert.doesNotMatch(message, /private|relay-id/);
  assert.match(diagnosticsFailureMessage(429, "Busy", "en", "edab1234"), /Busy.*Request edab1234/);
});

test("旧服务器没有摘要时说明差异，文件名损坏时也保留摘要标记", () => {
  assert.match(diagnosticsFailureMessage(404, "Not Found", "zh", null, "summary"), /摘要/);
  assert.equal(diagnosticsFilename("filename=%ZZ.zip", "f4a5d198-d838", "summary"), "session-diagnostics-summary-f4a5d198.zip");
});

test("丢弃 HTML 响应和没有 ZIP 尾部的下载", async () => {
  const start = new Uint8Array([80, 75, 3, 4]);
  const end = new Uint8Array([80, 75, 5, 6, ...Array(18).fill(0)]);
  assert.equal(await looksLikeDiagnosticsZip(new Blob(["<html>Sign in</html>"])), false);
  assert.equal(await looksLikeDiagnosticsZip(new Blob([start, new Uint8Array(64)])), false);
  assert.equal(await looksLikeDiagnosticsZip(new Blob([start, new Uint8Array(64), end])), true);
});
