"use client";

import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { useT } from "@/shared/i18n";
import { pushError } from "@/stores/notification";
import { budgetDraft, jobBudget, type BudgetDraft } from "../lib/job-budget";

export function ProjectJobBudget({ projectId, value, editable }: {
  projectId: string;
  value: unknown;
  editable: boolean;
}) {
  const t = useT();
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<BudgetDraft | null>(null);
  const current = budgetDraft(value);
  const fields = draft ?? current;
  const update = useMutation({
    mutationFn: (next: BudgetDraft) => api.updateProjectConfig(projectId, { resource_budget: jobBudget(next) }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: qk.project(projectId) });
      setDraft(null);
    },
    onError: (error) => pushError(error instanceof Error ? error.message : t({ zh: "保存失败", en: "Save failed" })),
  });
  const inputs = [
    ["jobs", t({ zh: "并发作业数", en: "Concurrent jobs" }), 1, 2147483647, 1],
    ["hours", t({ zh: "累计核时", en: "Total CPU core-hours" }), 1e-9, Number.MAX_SAFE_INTEGER, "any"],
    ["disk", t({ zh: "申请存储量（GiB）", en: "Requested storage (GiB)" }), 2 ** -30, Number.MAX_SAFE_INTEGER / 2 ** 30, "any"],
  ] as const;
  const disabled = !editable || update.isPending;
  const changed = inputs.some(([name]) => fields[name] !== current[name]);
  return (
    <form className="settings-compact-section" onSubmit={(event) => {
      event.preventDefault();
      if (!disabled && changed) update.mutate(fields);
    }}>
      <div className="settings-compact-heading">
        <div>
          <h2>{t({ zh: "每次研究的作业预算", en: "Job budget per research run" })}</h2>
          <p>{t({
            zh: "主任务与子任务共享额度，按作业申请量计。留空表示项目不另设限额。调整后可重新评估计划，进行中的任务只能收紧额度。硬件与队列权限由执行环境决定。",
            en: "Each run shares these limits with its subtasks. Charges use requested resources. Leave blank for no project limit. Reassess plans after changes. Active runs can only tighten limits. Hardware and queue access depend on the execution environment.",
          })}</p>
        </div>
        <button type="submit" className="settings-primary-action" disabled={disabled || !changed}>
          {update.isPending ? t({ zh: "正在保存…", en: "Saving…" }) : t({ zh: "保存", en: "Save" })}
        </button>
      </div>
      <div className="settings-row-group project-profile-group">
        {inputs.map(([name, label, min, max, step]) => (
          <label className="settings-row" key={name}>
            <span><strong>{label}</strong></span>
            <input type="number" min={min} max={max} step={step} disabled={disabled}
              placeholder={t({ zh: "未设置", en: "Not set" })} value={fields[name]}
              onChange={(event) => setDraft({ ...fields, [name]: event.target.value })} />
          </label>
        ))}
      </div>
    </form>
  );
}
