import test from "node:test";
import assert from "node:assert/strict";
import { composeReply, composeAnswer, toWireAnswer } from "../../chat/lib/answer.ts";
import { extractPauseBrief } from "../../chat/lib/pause-facts.ts";
import { toChatPause } from "./session-presentation.ts";
import { continueTarget, requestsNextTurn, stopRequest, taskMinutes } from "./answer-affordance.ts";

const input = {
  runId: "run", pauseKind: null, askedAt: null, reason: "waiting_human", kind: "human_input" as const,
  prompt: "What should we compare?", context: "Only nine days observed",
  options: ["Observed", "Sensitivity"],
  optionDetails: [
    { id: "days", label: "Observed", description: "No imputation", recommended: false },
    { id: "month", label: "Sensitivity", description: "Missingness threshold", recommended: true },
  ],
  offer: { offer_id: "question-1" }, recommendedOptionIndex: 1, askingNodeType: "orchestrator",
};
const pause = toChatPause(input, "zh")!;
test("推荐在第二项，文字序号和点击提交同一个选项身份，问题版本一起发送", () => {
  assert.deepEqual(pause.options.map(o => o.label), ["Observed", "Sensitivity"]);
  assert.equal(pause.options[1].recommended, true);
  for (const [index, texts] of [["1", "第一个", "选1"], ["２", "第二项", "选择 2"]].entries()) {
    const click = composeAnswer({ selected: pause.options[index], note: "", offerId: pause.offerId })!;
    for (const text of texts) assert.deepEqual(composeReply(text, pause), click);
  }
  for (const text of ["第一个有什么限制？", "1 是什么意思", "不要选1", "两个都做，别补值", "3"]) {
    assert.deepEqual(toWireAnswer(composeReply(text, pause)!), { kind: "text", text, offer_id: "question-1" });
  }
  assert.deepEqual(toWireAnswer(composeReply("1")!), { kind: "text", text: "1" });
});

test("旧版本错标为普通问题的授权也不能通过序号构造批准", () => {
  const permission = toChatPause({ ...input,
    optionDetails: input.optionDetails.map((o,i) => ({...o, id: i === 0 ? "approve" : "deny" })),
  }, "zh")!;
  assert.equal(permission.kind, "permission");
  assert.equal(composeReply("1", permission)?.kind, "text");
  assert.equal(composeReply("1", { ...permission, kind: "human_input" })?.kind, "text");
});

test("明确停止才中断，余下说明留作草稿，引用、否定和问句不取消", () => {
  assert.deepEqual(stopRequest("先停一下，数据用错了。"), { remainder: "数据用错了。" });
  for (const text of ["先停一下", "停止本轮", "请暂停", "stop", "Please stop now."]) {
    assert.deepEqual(stopRequest(text), { remainder: "" });
  }
  for (const text of ["如果停了会怎样", "STOP?", "停止？", "停止训练子任务", "先停一下会怎样", "不要停", "『先停一下』", "别写稿了，只看原表", "stop, if possible", "暂停，是否会扣费"]) {
    assert.equal(stopRequest(text), null, text);
  }
});

test("仅明确要求稍后工作时排队", () => {
  for (const text of ["跑完再画图", "下一轮，补充一个对照", "等本轮结束后再核对", "Next turn, summarize"]) {
    assert.equal(requestsNextTurn(text), true, text);
  }
  for (const text of ["数据用错了，先别跑", "现在查到哪了？", "考虑下一轮的计划", "下一轮做什么？"]) {
    assert.equal(requestsNextTurn(text), false, text);
  }
});

test("科研背景保留负数及末尾限制，不能在第 3 行截断", () => {
  const details = "-4.25 ppb\n样本很少\n" + "a".repeat(340) + "\n本结论仅适用于实测日。";
  assert.equal(extractPauseBrief(details, "decision"), details);
});

test("only unambiguous task time limits become a deadline", () => {
  assert.equal(taskMinutes("只做本次核对，最多用20分钟。"), 20);
  assert.equal(taskMinutes("本轮限时 ２ 小时，核查表格"), 120);
  assert.equal(taskMinutes("Check the inputs, time limit: 30 minutes."), 30);
  for (const example of ["上次最多用20分钟。", "分析20分钟的记录", "限时20分钟？", "请解释“限时20分钟”", "最多用 0 分钟", "限时20分钟，最多用30分钟"]) {
    assert.equal(taskMinutes(example), undefined, example);
  }
});

test("continue targets the interrupted turn and leaves live decisions and verification alone", () => {
  const view = {
    runId: "previous", phase: "interrupted", outcome: null, waitingOn: null, answer: { via: "composer" },
  } as const;
  const target = { mode: "continue", run_id: "previous" };
  assert.deepEqual(continueTarget(view), target);
  for (const outcome of ["failed", "cancelled", "incomplete"] as const) {
    assert.deepEqual(continueTarget({ ...view, phase: "ended", outcome }), target);
  }
  assert.equal(continueTarget({ ...view, runId: null }), undefined);
  assert.equal(continueTarget({ ...view, phase: "alive" }), undefined);
  assert.equal(continueTarget({ ...view, phase: "ended", outcome: "ok" }), undefined);
  assert.equal(continueTarget({ ...view, stopping: true }), undefined);
  assert.equal(continueTarget({ ...view, waitingOn: { kind: "permission" } }), undefined);
  assert.equal(continueTarget({ ...view, answer: { via: "none", reason: "read-only" } }), undefined);
  assert.equal(continueTarget({ ...view, pauseRecovery: { id: "a", message: "Review" } }), undefined);
  assert.equal(continueTarget({ ...view, completions: [
    { runId: "previous", canResume: true, recoverable: true, notice: null },
  ] }), undefined);
});
