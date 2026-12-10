import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { retryProgressLabel, shouldShowFailureDrawer, unrecoveredFailedTools } from "./failure-surface.ts";
import type { RunActivityStep, RunActivityTool } from "./run-activity-detail.ts";

test("跑着、成功、主动取消、无报错中断/未完成，都不把历史「N 个操作失败」摆在主对话里", () => {
  const quietViews = [
    { phase: "alive", outcome: null },
    { phase: "ended", outcome: "ok" },
    { phase: "ended", outcome: "ok_with_warning" },
    { phase: "ended", outcome: "cancelled" },
    { phase: "ended", outcome: "incomplete" },
    { phase: "interrupted", outcome: null },
  ];
  for (const view of quietViews) {
    assert.equal(shouldShowFailureDrawer({ view, hasRunFailureDetail: false }), false, JSON.stringify(view));
  }
});

test("只有真正失败（outcome=failed）或存在 run 级失败原文时，才展示失败抽屉", () => {
  assert.equal(shouldShowFailureDrawer({ view: { phase: "ended", outcome: "failed" }, hasRunFailureDetail: false }), true);
  // run 级失败原文在场 = 有一个"根"要解释，不管 run 现在什么状态。
  assert.equal(shouldShowFailureDrawer({ view: { phase: "alive", outcome: null }, hasRunFailureDetail: true }), true);
  assert.equal(shouldShowFailureDrawer({ view: { phase: "interrupted", outcome: null }, hasRunFailureDetail: true }), true);
});

test("Agent Loop 自愈过的过程错误不进入失败列表，只保留真正未恢复的失败", () => {
  const makeTool = (seq: number, status: RunActivityTool["status"], declined = false): RunActivityTool => ({
    id: `t${seq}`, sequence: seq, title: `tool-${seq}`, status, declined, retryCount: 0, notices: [],
  });
  const steps: RunActivityStep[] = [
    // 已完成的子节点：里面的 tool failure 已经自愈，全部忽略
    {
      id: "completed-child", kind: "child", sequence: 1, status: "completed",
      tools: [makeTool(2, "failed"), makeTool(3, "completed")],
    },
    // 真正失败的节点：seq 10 失败后 seq 11 成功（已自愈），seq 12 失败后没再成功（未恢复）
    {
      id: "failed-child", kind: "child", sequence: 9, status: "failed",
      tools: [
        makeTool(10, "failed"),
        makeTool(11, "completed"),
        makeTool(12, "failed"),
        makeTool(13, "failed", true), // declined: loop-level
      ],
    },
  ];
  assert.deepEqual(unrecoveredFailedTools(steps).map((t) => t.id), ["t12"]);
});

test("重试说第几次，不说「recorded 1」", () => {
  assert.equal(retryProgressLabel({ attempt: 2, maxAttempts: 5 }, "en"), "retry 2/5");
  assert.equal(retryProgressLabel({ attempt: 2, maxAttempts: 5 }, "zh"), "第 2/5 次重试");
  // 事件没带计数就别编一个 —— 只说在重试。
  assert.equal(retryProgressLabel({ attempt: 2 }, "en"), "retrying");
  assert.equal(retryProgressLabel({}, "en"), "retrying");
  assert.equal(retryProgressLabel({}, "zh"), "重试中");
});

test("失败/重试的显示层接线：判据真的被调用了", () => {
  const activity = readFileSync(
    new URL("../../chat/components/CanonicalRunActivity.tsx", import.meta.url),
    "utf8",
  );
  assert.match(activity, /shouldShowFailureDrawer\(\{/);
  assert.match(activity, /isTailWindow && showFailureDrawer &&/);
  // 这两样整个删掉了：一个不带上下文的计数 + 一句我们自己的记账状态。
  // 判据看**渲染**（className / JSX），不看注释里提到的字样。
  assert.equal(activity.includes('className="chat-run-event-mismatch"'), false);
  assert.equal(/\{retryCount\} recorded \{retryCount === 1 \? "retry" : "retries"\}/.test(activity), false);

  const detail = readFileSync(
    new URL("./run-activity-detail.ts", import.meta.url),
    "utf8",
  );
  assert.match(detail, /retryProgressLabel\(\{ attempt, maxAttempts: maximum \}, lang\)/);

  const css = readFileSync(
    new URL("../../../shared/styles/chat.css", import.meta.url),
    "utf8",
  );
  // 调度器说的话 = 正文，不是带竖线的旁注卡。
  assert.equal(/\.chat-orchestrator-said \{[^}]*border-left/.test(css), false);
});
