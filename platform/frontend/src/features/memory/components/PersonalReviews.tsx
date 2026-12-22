"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { projectRead } from "@/features/research-state/lib/project-read";
import { api } from "@/lib/api";
import { researchReviewKey } from "@/features/research-state/lib/research-session";
import { useT } from "@/shared/i18n";
import { Badge, Button, Card, Skeleton } from "@/shared/ui";
import {
  reviewDecision, reviewUrl, type PendingReview, type ReviewAction, type ReviewPage,
} from "../lib/reviews";

const labels = {
  accepted: { zh: "已保存", en: "Saved" },
  rejected: { zh: "已拒绝", en: "Rejected" },
  unchanged: { zh: "无需更改", en: "No changes" },
  blocked: { zh: "需检查来源或结果", en: "Check source or result" },
  failed: { zh: "整理失败", en: "Review failed" },
  archived: { zh: "已归档", en: "Archived" },
  evidence: { zh: "证据", en: "Evidence" },
  test: { zh: "验证", en: "Test" },
  patch: { zh: "修订", en: "Revision" },
  question: { zh: "问题", en: "Question" },
};

export function PersonalReviews({ projectId, sessionId }: { projectId: string; sessionId?: string }) {
  const t = useT();
  const client = useQueryClient();
  const key = researchReviewKey(projectId, sessionId);
  const query = useQuery({
    queryKey: key,
    ...projectRead(client, projectId, (signal) =>
      api.request<ReviewPage>(reviewUrl(projectId, sessionId), { signal })),
    retry: false,
    enabled: !!projectId,
  });
  const page = query.data;
  const change = useMutation({
    mutationFn: async ({ row, action }: { row: PendingReview; action: ReviewAction }) => {
      const body = page && reviewDecision(page, row, action);
      if (!page || !body) throw new Error(t({ zh: "请刷新后再试。", en: "Refresh and try again." }));
      return api.request(reviewUrl(projectId, sessionId, page.workspace_id), {
        method: "POST", body: JSON.stringify(body),
      });
    },
    onError: () => client.invalidateQueries({ queryKey: key }),
    onSuccess: () => client.invalidateQueries({ queryKey: key, exact: true }),
  });
  if (query.isLoading) return <Skeleton height={80} />;
  return (
    <Card>
      <Card.Body>
        <div className="memory-row-head">
          <strong>{t({ zh: "独立整理建议", en: "Independent review" })}</strong>
          {page && <Badge size="sm" kind={page.pending.length ? "warning" : "muted"}>
            {t({ zh: "{n} 条待审", en: "{n} pending" }, { n: page.pending.length })}
          </Badge>}
          {page && !page.can_review && <Badge size="sm" kind="muted">{t({ zh: "只读", en: "Read only" })}</Badge>}
          <Button type="button" size="sm" variant="ghost" disabled={query.isFetching}
            onClick={() => { change.reset(); void query.refetch(); }}>{t({ zh: "刷新", en: "Refresh" })}</Button>
        </div>
        {query.isError && <p role="alert">{t({ zh: "暂时无法读取整理结果。", en: "Review results unavailable." })}</p>}
        {change.isError && <p role="alert">{change.error.message}</p>}
        {page && <small>{t({
          zh: "仅显示你在此工作区的建议。保存后留在个人记录中，不会发布到知识库或启用技能。",
          en: "Your suggestions for this workspace. Saving keeps a private record without publishing to the KB or activating skills.",
        })}</small>}
        {page?.pending.map((row) => (
          <section key={row.id} className="memory-review">
            <Badge size="sm" kind="info">{t(labels[row.suggestion.action])}</Badge>
            <p>{row.suggestion.finding}</p>
            <p><strong>{t({ zh: "适用边界", en: "Limitations" })}</strong> · {row.suggestion.boundary}</p>
            <p><strong>{t({ zh: "核验方法", en: "Check" })}</strong> · {row.suggestion.check}</p>
            <small>{t({ zh: "来源", en: "Sources" })} · {row.sources.map((s) =>
              s.version == null ? s.ref : s.ref + " v" + s.version).join(", ")}</small>
            {page.can_review && <div className="memory-row-head">
              <Button type="button" size="sm" variant="primary" disabled={change.isPending || query.isFetching}
                onClick={() => change.mutate({ row, action: "accept" })}>{t({ zh: "接受并保存", en: "Accept and save" })}</Button>
              <Button type="button" size="sm" disabled={change.isPending || query.isFetching}
                onClick={() => change.mutate({ row, action: "reject" })}>{t({ zh: "拒绝", en: "Reject" })}</Button>
            </div>}
          </section>
        ))}
        {page && page.recent.length > 0 && <details className="memory-review" open={!page.pending.length}>
          <summary>{t({ zh: "近期整理结果", en: "Recent results" })}</summary>
          {page.recent.map((r) => (
            <div key={r.id}>
              <small>{new Date(r.at * 1000).toLocaleString()} · {t(labels[r.status])}</small>
              {r.suggestion && <details>
                <summary>{r.suggestion.finding}</summary>
                <p>{t({ zh: "适用边界", en: "Limitations" })} · {r.suggestion.boundary}</p>
                <p>{t({ zh: "核验方法", en: "Check" })} · {r.suggestion.check}</p>
              </details>}
            </div>
          ))}
        </details>}
      </Card.Body>
    </Card>
  );
}
