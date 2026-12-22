"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { projectRead } from "@/features/research-state/lib/project-read";
import { api } from "@/lib/api";
import { useProjectTruthSession } from "@/features/research-state/hooks/useProjectTruthSession";
import { researchMemoryKey } from "@/features/research-state/lib/research-session";
import { useT } from "@/shared/i18n";
import { Badge, Card, Empty, Skeleton } from "@/shared/ui";

import { PersonalReviews } from "./PersonalReviews";
import { entryId, groupMemory } from "../lib/project-memory";

export function ProjectMemoryView({ projectId, sessionId }: { projectId: string; sessionId?: string }) {
  const truth = useProjectTruthSession(projectId, sessionId);
  if (!projectId || truth.isLoading) return <Skeleton height={140} />;
  return (
    <div className="memory-list">
      <PersonalReviews key={JSON.stringify([projectId, truth.sessionId])} projectId={projectId} sessionId={truth.sessionId} />
      <MemorySections projectId={projectId} sessionId={truth.sessionId} />
    </div>
  );
}

function MemorySections({ projectId, sessionId }: { projectId: string; sessionId?: string }) {
  const t = useT();
  const client = useQueryClient();
  const { data, isLoading, error } = useQuery({
    queryKey: researchMemoryKey(projectId, sessionId),
    ...projectRead(client, projectId, (signal) => api.listMemoryEntries(projectId, sessionId, signal)),
  });
  if (isLoading) return <Skeleton height={140} />;
  if (error) {
    return (
      <Empty
        title={t({ zh: "无法加载项目记忆", en: "Project memory is unavailable" })}
        hint={t({ zh: "请核对工作区后重试。", en: "Check the workspace and try again." })}
      />
    );
  }

  const sections = groupMemory(data ?? []);
  if (!sections.size) {
    return (
      <Empty
        title={t({ zh: "还没有项目记忆", en: "No project memory yet" })}
        hint={t({ zh: "项目记录的目标、决定和经验会显示在这里。", en: "Recorded goals, decisions and lessons will appear here." })}
      />
    );
  }
  const headings: Record<string, string> = {
    goal: t({ zh: "研究目标", en: "Research goal" }),
    law: t({ zh: "科研铁律", en: "Research rules" }),
    decision: t({ zh: "待核决策", en: "Open decisions" }),
    narrative: t({ zh: "决策与理由", en: "Decisions and rationale" }),
    manual_pitfall: t({ zh: "已知问题", en: "Known problems" }),
    manual_method: t({ zh: "研究方法", en: "Methods" }),
    history: t({ zh: "历史记录 · 不再自动使用", en: "History · no longer applied" }),
    legacy: t({ zh: "旧版记录", en: "Legacy notes" }),
  };
  const reasons: Record<string, string> = {
    tool_succeeded: t({ zh: "工具已有成功记录", en: "A later call succeeded" }),
    runtime_changed: t({ zh: "运行版本已变", en: "Runtime changed" }),
  };
  return (
    <div className="memory-list">
      {[...sections].map(([kind, entries]) => (
        <Card key={kind}>
          <Card.Body>
            <div className="memory-row-head">
              <Badge size="sm" kind={kind === "history" ? "muted" : "info"}>
                {Object.hasOwn(headings, kind) ? headings[kind] : kind}
              </Badge>
            </div>
            {entries.map((entry) => {
              const id = entryId(entry.content);
              const reason = String(entry.source.reason ?? "");
              return (
                <p className="memory-content" style={{ whiteSpace: "pre-line" }} key={entry.id}>
                  {id && <Badge size="sm" kind="muted">{id}</Badge>} {entry.content}
                  {reason && <small> · {Object.hasOwn(reasons, reason) ? reasons[reason] : reason}</small>}
                </p>
              );
            })}
          </Card.Body>
        </Card>
      ))}
    </div>
  );
}
