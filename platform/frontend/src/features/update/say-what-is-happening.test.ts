/** 更新进行中说什么：按行为测（喂阶段与秒数，看它说什么）。 */
import { test } from "node:test";
import assert from "node:assert/strict";

import { downloadPercent, sayItWasUpdated, sayWhatIsHappening } from "./say-what-is-happening.ts";
import type { UpdateDownloadProgress } from "../../lib/api.ts";

const zh = (p: { zh: string }) => p.zh;
const en = (p: { en: string }) => p.en;

const progress: UpdateDownloadProgress = {
  stage: "downloading", downloaded_bytes: 5 * 1024 * 1024, total_bytes: 10 * 1024 * 1024,
  bytes_per_second: 2 * 1024 * 1024,
};

test("download reports real percentage, transferred size and speed", () => {
  assert.equal(sayWhatIsHappening("installing", "0.5.15", progress, zh),
    "正在下载 0.5.15 · 50% · 5.0 MB / 10.0 MB · 2.0 MB/s");
  assert.equal(sayWhatIsHappening("installing", "0.5.15", progress, en),
    "Downloading 0.5.15 · 50% · 5.0 MB / 10.0 MB · 2.0 MB/s");
  assert.equal(downloadPercent({ ...progress, downloaded_bytes: progress.total_bytes! - 1 }), 99);
  assert.equal(downloadPercent({ ...progress, downloaded_bytes: progress.total_bytes! }), 100);
});

test("unknown totals and preparation stages never invent percentages", () => {
  assert.equal(downloadPercent(null), null);
  assert.doesNotMatch(sayWhatIsHappening("installing", "0.5.15", { ...progress, total_bytes: null }, zh)!, /%/);
  assert.equal(sayWhatIsHappening("installing", "0.5.15", null, zh), "正在获取 0.5.15 更新信息…");
  for (const [stage, expected] of [["extracting", "解压"], ["verifying", "校验"], ["staging", "准备安装"]] as const) {
    const said = sayWhatIsHappening("installing", "0.5.15", { ...progress, stage }, zh)!;
    assert.ok(said.includes(expected));
    assert.doesNotMatch(said, /%|MB\/s/);
  }
});

test("restarting says the window comes back", () => {
  assert.match(sayWhatIsHappening("restarting", "0.5.7", null, zh) ?? "", /0\.5\.7 已就绪.*窗口会自动重新打开/);
});

test("nothing to say when nothing is happening", () => {
  for (const phase of ["idle", "checking", "failed"] as const) {
    assert.equal(sayWhatIsHappening(phase, "0.5.7", null, zh), null);
  }
});

test("after the update it says from what to what", () => {
  assert.equal(sayItWasUpdated("0.5.6", "0.5.7", zh), "已更新到 0.5.7（原 0.5.6）。");
  assert.equal(sayItWasUpdated("0.5.6", "0.5.7", en), "Updated to 0.5.7 (was 0.5.6).");
});
