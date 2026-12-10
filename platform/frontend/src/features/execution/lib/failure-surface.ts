import { say, type Language } from "../../../shared/i18n/language.ts";
import type { RunActivityStep, RunActivityTool } from "./run-activity-detail.ts";

/**
 * 失败 / 重试这类东西，什么时候该出现在对话主线上。
 *
 * 第一性原理：Agent Loop 在自主执行过程中遇到工具报错（Python 异常、bash 退出码
 * 非 0、文件编辑未命中等），并在下一轮自行修正继续推进，这是正常的执行循环，不是
 * 要向用户汇报的事故。只有真正导致整轮运行失败、或需要用户介入的未恢复失败，才
 * 应该在主对话流中展示。
 *
 * - run 还在跑 / 已完成 / 用户主动取消（cancelled） / 平台重启中断（interrupted，
 *   已有温和续跑提示） / 未达完整交付但无 run 级失败（incomplete）：不把历史工具
 *   试错汇成「技术细节 · N 个操作失败」抽屉。
 * - run 真正以失败告终（outcome === "failed"）或携带 run 级失败原文：显示根因与
 *   真正未恢复的失败动作。
 *
 * 所有原始失败记录一条未删 —— 完整保留在执行历史（`?view=execution`）与右侧检查器中。
 */
export function shouldShowFailureDrawer({ view, hasRunFailureDetail }: {
  /** 后端那一次现算的局面。 */
  view: { phase: string; outcome: string | null };
  /** run 级失败原文（不是某一次工具失败）。 */
  hasRunFailureDetail: boolean;
}) {
  if (hasRunFailureDetail) return true;
  return view.outcome === "failed";
}

/**
 * 过滤掉 Agent Loop 已自愈的过程试错：
 * - 已完成的节点（`step.status === "completed"`）：里面所有曾失败过的工具都已在后续
 *   轮次解决，属于正常循环过程，不进入用户面失败清单。
 * - 未完成的节点：某次工具失败之后，如果同一节点里仍有后续工具成功完成，说明模型
 *   已经绕过/修复了那次试错，只保留真正停在末端的未恢复失败。
 */
export function unrecoveredFailedTools(steps: readonly RunActivityStep[]): RunActivityTool[] {
  const out: RunActivityTool[] = [];
  for (const step of steps) {
    if (step.status === "completed") continue;
    let lastCompletedSeq = Number.NEGATIVE_INFINITY;
    for (const tool of step.tools) {
      if (tool.status === "completed" && tool.sequence > lastCompletedSeq) {
        lastCompletedSeq = tool.sequence;
      }
    }
    for (const tool of step.tools) {
      if (tool.status !== "failed" || tool.declined) continue;
      if (tool.sequence < lastCompletedSeq) continue;
      out.push(tool);
    }
  }
  return out;
}

/**
 * 「1 recorded retry」是个不带上下文的计数（wangd：「如果是在重试能不能搞成
 * 那种 retrying 1/3 啥的」）。
 *
 * 事件里本来就带着 `attempt` / `maxAttempts`（后端 execution_ingest 建
 * `run.retrying` 时就写进去了），显示层一直没读。正在重试就说第几次、共几次；
 * 已经重试成功的，事后不再单独报一行——那属于执行历史。
 */
export function retryProgressLabel({ attempt, maxAttempts }: {
  attempt?: number;
  maxAttempts?: number;
}, lang: Language) {
  if (!attempt || !maxAttempts || maxAttempts < 1) return say({ zh: "重试中", en: "retrying" }, lang);
  return say({ zh: "第 {attempt}/{max} 次重试", en: "retry {attempt}/{max}" }, lang, { attempt, max: maxAttempts });
}
