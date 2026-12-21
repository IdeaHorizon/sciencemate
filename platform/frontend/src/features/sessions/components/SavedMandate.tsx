"use client";

import { useT } from "@/shared/i18n";
import type { ScienceGoalControls } from "../hooks/useScienceGoal";
import { toggleScienceGoal } from "../lib/science-goal";

// Only an existing pre-upgrade mandate has an independent pause and budget.
export function SavedMandate({ science }: { science: ScienceGoalControls }) {
  const t = useT();
  const { goal, canManage, busy, update } = science;
  return (
    <button
      type="button"
      className="composer-popover-item"
      disabled={!canManage || busy}
      aria-busy={busy}
      onClick={() => update(toggleScienceGoal(goal))}
    >
      <span>
        <strong>{goal.enabled
          ? t({ zh: "解除旧研究目标关联", en: "Unlink saved research goal" })
          : t({ zh: "接续旧研究目标", en: "Link saved research goal" })}</strong>
        <small>{goal.enabled
          ? t({ zh: "保留记录，已提交的作业可能继续运行。", en: "Keeps the record. Submitted jobs may continue." })
          : t({ zh: "沿用原时限。关联后可在对话中继续任务。", en: "Keeps the original deadline. Continue the task in chat." })}</small>
      </span>
    </button>
  );
}
