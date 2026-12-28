import assert from "node:assert/strict";
import test from "node:test";
import { replyPresentation } from "./reply-presentation.ts";
import { cleanAssistantDisplayText } from "./chat-message-hygiene.ts";
import { withoutReplyEcho, type RunTimelineItem } from "../../execution/lib/run-activity-timeline.ts";

const body = "原始对照不公平。\n\n**现有数据不足以判断两种顺序是否等效。**";
const header = "已登记文件（框架记录，不表示科学审读通过）：";
const review = "manuscript v3 · 未查到同版独审意见";
const status = "（作者标记 ready，未查到同版独审意见）";
const pdf = "[paper.pdf](paper/version/paper.pdf)";
const zip = "[source.zip](paper/version/source.zip)";
const registered = `**主要文件**\n- ${pdf}\n- ${zip}`;
function narration(sequence: number, text: string): RunTimelineItem {
  return { kind: "narration", sequence, narration: { id: String(sequence), sequence, text, turn: 1, previewOnly: false } };
}

test("legacy batches keep one answer, one version note and all files by path", () => {
  const other = Array.from({ length: 24 }, (_, i) => `- [trial.json](experiments/${i}/trial.json)`);
  const text = [body, [header, `- ${pdf}${status}`, `- ${zip}${status}`, ...other.slice(0, 18)].join("\n"),
    review, [header, ...other.slice(18)].join("\n")].join("\n\n");
  const reply = replyPresentation(text);
  assert.equal(reply.body, body);
  assert.equal(reply.links, `${pdf} · ${zip}`);
  assert.equal(reply.notes.split("未查到同版独审意见").length, 2);
  assert.ok(reply.notes.includes(review));
  assert.deepEqual(reply.more, other);
  const progress = narration(1, "原始对照不公平。");
  const timeline = [progress, narration(2, body)];
  assert.deepEqual(withoutReplyEcho(timeline, text), [progress]);
  assert.deepEqual(withoutReplyEcho(timeline, undefined), timeline);
});

test("ordinary prose, later corrections and quoted examples never become a file footer", () => {
  for (const text of [
    `${body}\n\n我还需要核对实验。\n\n${registered}`,
    `${body}\n\n${header}\n- [报告](paper/main.pdf)`,
    `${body}\n\n${header}\n- [trial.json](https://example.org/trial.json)`,
    `${body}\n\n\x60\x60\x60md\n\n${registered}\n\n\x60\x60\x60`,
  ]) {
    assert.deepEqual(replyPresentation(text).more, []);
    assert.equal(withoutReplyEcho([narration(2, body)], text).length, 1);
  }
});

test("the same narration is suppressed for live and reloaded replies with worker notes", () => {
  const raw = body + "\n\nCONTINUOUS_STATUS: complete";
  for (const footer of [review, registered, `${registered}\n\n${review}`,
    `${registered}\n\n科学增强已完成本版投稿前核验。未对外投稿。`,
    `${registered}\n\n**科学增强**　当前证据无法支持收尾，需补齐核验。`,
    "**文件改动核对**（你要求不修改文件）：本次没有新增或修改任何 Project 文件。"]) {
    const text = raw + "\n\n" + footer;
    for (const reply of [text, cleanAssistantDisplayText(text)]) {
      assert.equal(withoutReplyEcho([narration(2, raw)], reply).length, 0);
    }
  }
});

test("file-specific version warnings remain attached to their own links", () => {
  const warning = "（文件字节已变化；尚未核实同版）";
  const text = `${body}\n\n实际稿件文件（文件可用不表示科学审读或投稿通过）：\n- ${pdf}\n- [v2.pdf](paper/v2.pdf)${warning}`;
  assert.equal(replyPresentation(text).links, `${pdf} · [v2.pdf](paper/v2.pdf)${warning}`);
});

test("registered manuscript and source stay together in the delivery area even across body and footer", () => {
  const folder = "paper/deliveries/" + "a".repeat(64) + "-recovered-1/";
  const document = "[manuscript.pdf](" + folder + "manuscript.pdf)";
  const archive = "[manuscript-source.zip](" + folder + "manuscript-source.zip)";
  const inline = document.replace("[manuscript.pdf]", "[论文]");
  for (const text of [
    [inline, "**主要文件**\n- " + archive, review],
    [archive, "**主要文件**\n- " + document, review],
    [inline + " " + archive, review],
    [body, "**主要文件**\n- " + document + "\n- " + archive, review],
    [inline + " " + archive, review, header + "\n- " + pdf],
  ]) {
    const result = replyPresentation(text.join("\n\n"));
    assert.equal(result.links, document + " · " + archive);
    assert.equal(result.body, text[0]);
    assert.ok(result.more.every(row => !row.includes(folder)));
  }
  for (const other of [
    archive.replace("a".repeat(64), "b".repeat(64)), "https://example.com/", "`" + archive + "`",
    "\n\n```md\n" + archive + "\n```",
  ]) {
    assert.equal(replyPresentation(inline + " " + other + "\n\n" + review).links, "");
  }
  assert.equal(replyPresentation(inline + " " + archive).links, "");
});
