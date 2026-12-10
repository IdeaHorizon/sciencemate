import test from "node:test";
import assert from "node:assert/strict";
import {
  cleanAssistantDisplayText,
  isBlankUserMessage,
  redundantOfferBodyIds,
} from "./chat-message-hygiene.ts";

test("redundantOfferBodyIds suppresses earlier duplicate assistant rows with the same offerId", () => {
  const redundant = redundantOfferBodyIds([
    { id: "u1", role: "user", text: "帮我调研 Agentic AI" },
    { id: "a1", role: "assistant", offerId: "offer-1", text: "你想往哪个方向做？" },
    { id: "a2", role: "assistant", offerId: "offer-1", text: "你想往哪个方向做？" },
    { id: "a3", role: "assistant", offerId: "offer-2", text: "第二个问题" },
  ]);
  assert.deepEqual([...redundant], ["a1"]);
});

test("isBlankUserMessage catches empty choice-only legacy user rows without affecting real messages", () => {
  assert.equal(isBlankUserMessage({ role: "user", text: "" }), true);
  assert.equal(isBlankUserMessage({ role: "user", text: "   \n " }), true);
  assert.equal(isBlankUserMessage({ role: "user", text: "继续" }), false);
  assert.equal(isBlankUserMessage({ role: "assistant", text: "" }), false);
});

test("cleanAssistantDisplayText strips CONTINUOUS_STATUS protocol lines and formats microsecond UTC timestamps", () => {
  const raw = [
    "本次任务已进入收尾，截止时间为 2026-12-09T03:05:12.950101+00:00。委托工作未全部完成。",
    "",
    "CONTINUOUS_STATUS: complete",
    "",
    "核心结论保留在报告中。",
  ].join("\n");
  assert.equal(
    cleanAssistantDisplayText(raw),
    "本次任务已进入收尾，截止时间为 2026-12-09 03:05 UTC。委托工作未全部完成。\n\n核心结论保留在报告中。",
  );
});
