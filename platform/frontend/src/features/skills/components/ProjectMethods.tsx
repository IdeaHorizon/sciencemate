"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useT } from "@/shared/i18n";
import { skillsClient } from "../api";
import { methodActions, needsReason } from "../lib/methods";
import type { Method, MethodAction } from "../types";

const labels = {
  pending: { zh: "待审核", en: "Pending review" },
  unverified: { zh: "草稿 · 尚未通过独立验证", en: "Draft · not verified" },
  verified: { zh: "已验证", en: "Verified" },
  blocked: { zh: "不可用 · 需重新核验", en: "Blocked · needs review" },
  active: { zh: "已启用", en: "Active" },
  restricted: { zh: "已限制使用", en: "Restricted" },
  accept: { zh: "保存为项目草稿", en: "Save project draft" },
  reject: { zh: "驳回", en: "Reject" },
  activate: { zh: "在此工作区启用", en: "Activate in this workspace" },
  rollback: { zh: "恢复此版本", en: "Restore revision" },
  withdraw: { zh: "撤回此版本", en: "Withdraw revision" },
};

export function ProjectMethods({ projectId, editable }: { projectId: string; editable: boolean }) {
  const t = useT();
  const qc = useQueryClient();
  const [offset, setOffset] = useState(0);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const methods = useQuery({
    queryKey: ["skills", "methods", projectId, offset],
    queryFn: () => skillsClient.methods(projectId, offset),
    retry: false,
    refetchOnMount: "always",
  });
  const page = methods.data;
  const change = useMutation({
    mutationFn: ({ row, action }: { row: Method; action: MethodAction }) =>
      skillsClient.changeMethod(projectId, page!.workspace_id, row, action, reasons[row.id] || ""),
    onError: () => qc.invalidateQueries({ queryKey: ["skills", "methods", projectId] }),
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: ["skills", "methods", projectId] });
      setReasons({});
    },
  });
  return (
    <details className="skill-card">
      <summary>{t({ zh: "工作区研究方法", en: "Workspace methods" })}
        {page && <small> · {page.total} · {page.workspace_id ?? t({ zh: "本项目", en: "Project" })}</small>}
      </summary>
      <p>{t({
        zh: "审核只保存本工作区的草稿。通过独立验证并获准启用后，后续运行才可使用。",
        en: "Approval saves a workspace draft. New runs can use a method after independent verification and activation.",
      })}</p>
      <button type="button" className="settings-secondary-action" disabled={methods.isFetching}
        onClick={() => void methods.refetch()}>{t({ zh: "刷新", en: "Refresh" })}</button>
      {methods.isError && <p className="settings-inline-error" role="alert">{methods.error.message}</p>}
      {change.isError && <p className="settings-inline-error" role="alert">{change.error.message}</p>}
      {page && page.unavailable > 0 && <p className="skill-warning">{t({
        zh: "{count} 条记录缺失或无法解析，请核对来源。", en: "{count} unreadable records. Check the sources.",
      }, { count: page.unavailable })}</p>}
      {page && page.total === 0 && <p>{t({ zh: "尚无候选方法。", en: "No method proposals yet." })}</p>}
      {page?.items.map((row) => {
        const actions = methodActions(row, page.can_review, editable);
        return (
          <details className="skill-card" key={row.id}>
            <summary><strong>{row.name}</strong> · {t(labels[row.status])} · <code>{row.revision.slice(0, 12)}</code></summary>
            <p>{row.description}</p>
            <p>{row.reasoning}</p>
            {row.head && <small>{t({ zh: "当前指向 {version}", en: "Selected revision {version}" }, { version: row.head.slice(0, 12) })}</small>}
            <p>{row.nodes.join(", ")} {Object.entries(row.guard).map(([k, v]) => k + " = " + v).join(" · ")}</p>
            {row.dependencies.length > 0 && <p>{t({ zh: "依赖", en: "Dependencies" })} · {row.dependencies.join(", ")}</p>}
            {row.proof && <p>{t({ zh: "{count} 项检查通过", en: "{count} checks passed" }, { count: row.proof.cases })} · {row.proof.checker} · <code>{row.proof.suite_digest.slice(0, 12)}</code></p>}
            {row.reasons.map((reason, i) => <p key={i} className="skill-warning">{reason}</p>)}
            <div className="skill-preview-content"><pre>{row.diff}</pre></div>
            {row.truncated && <p className="skill-warning">{t({ zh: "差异过长。请核对完整内容后再批准。", en: "Diff truncated. Review the full change before approval." })}</p>}
            {actions.some(needsReason) && <label className="skill-search">
              <span>{t({ zh: "理由，至少五个字符", en: "Reason, at least five characters" })}</span>
              <input value={reasons[row.id] || ""} maxLength={500}
                onChange={(event) => setReasons({ ...reasons, [row.id]: event.target.value })} />
            </label>}
            {actions.map((action) => <button key={action} type="button" className="settings-secondary-action"
              disabled={change.isPending || methods.isFetching || methods.isError ||
                (needsReason(action) && (reasons[row.id] || "").trim().length < 5)}
              onClick={() => {
                if (action === "withdraw" && !window.confirm(t({
                  zh: "确认撤回该版本？所有引用它的运行都将停止加载。", en: "Withdraw this revision and stop new loads in all runs that reference it?",
                }))) return;
                change.mutate({ row, action });
              }}>{t(labels[action])}</button>)}
          </details>
        );
      })}
      {offset > 0 && <button type="button" className="settings-secondary-action" onClick={() => setOffset(offset - 20)}>{t({ zh: "上一页", en: "Previous" })}</button>}
      {page?.has_more && <button type="button" className="settings-secondary-action" onClick={() => setOffset(offset + 20)}>{t({ zh: "下一页", en: "Next" })}</button>}
    </details>
  );
}
