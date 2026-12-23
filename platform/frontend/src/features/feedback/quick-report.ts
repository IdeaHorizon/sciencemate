import type { ResearchSession, SessionMessage } from "../sessions/types";
import type { EventReadFailure } from "../execution/lib/run-event-recovery.ts";
import { newId, platformName, resultCode, versionNumber } from "./report.ts";

type Scope = "summary" | "detailed";
export type ExportAttempt = {
  scope: Scope;
  started: number;
  elapsed: number;
  status: "pending" | "error" | "success";
  http?: number;
  requestId?: string | null;
  code?: string;
};

function identifier(value?: string | null) {
  return typeof value === "string" && /^[\w.:-]{1,128}$/.test(value) ? value : undefined;
}

function timestamp(value?: string | number | null) {
  if (!value) return undefined;
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date.toISOString() : undefined;
}

function member(value: unknown, choices: string[]) {
  return typeof value === "string" && choices.includes(value) ? value : undefined;
}

function count(value?: number) {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

// No serialization of source objects, log lines, error messages, query strings,
// file names or user text. The work is bounded even for very long conversations.
export function quickReport(input: {
  project?: string; session?: string; detail?: ResearchSession; messages?: SessionMessage[];
  reader?: {
    runId: string; history?: string; stream?: string; cursor?: number; updated?: number;
    failures: (EventReadFailure | undefined)[];
  };
  attempts: ExportAttempt[]; version?: string | null; build?: string; agent: string; online: boolean;
}) {
  const detail = input.detail && input.detail.id === input.session && input.detail.projectId === input.project
    ? input.detail : undefined;
  const run = detail?.execution;
  const observation = run?.observation;
  const reader = run?.runId && input.reader?.runId === run.runId ? input.reader : undefined;
  const messages = input.session && Array.isArray(input.messages)
    ? input.messages.slice(-12).filter(m => m?.sessionId === input.session) : undefined;
  const exports = input.attempts.slice(-6).map(item => ({
    scope: item.scope, started_at: timestamp(item.started), duration_ms: count(item.elapsed),
    http_status: item.http && item.http >= 100 && item.http <= 599 ? count(item.http) : undefined,
    request_id: item.requestId && /^[0-9a-f]{8}$/i.test(item.requestId) ? item.requestId : undefined,
    code: item.status === "pending" ? "pending" : item.status === "success" ? "save_requested" : resultCode(item.code, "network"),
  }));
  return {
    schema: "sciencemate.quick-diagnostics.v1", report_id: newId(), created_at: new Date().toISOString(),
    version: versionNumber(input.version || input.build), ui_version: versionNumber(input.build),
    os: platformName(input.agent), browser_online: input.online, recent_exports: exports,
    session: input.session ? {
      project_id: identifier(input.project), session_id: identifier(input.session),
      lifecycle: member(detail?.lifecycleStatus, ["active", "completed", "archived"]), run_count: count(detail?.runCount), retries: count(detail?.retryCount),
      updated_at: timestamp(detail?.updatedAt), run: run && {
        id: identifier(run.runId), phase: member(run.phase, ["alive", "ended", "interrupted"]),
        outcome: member(run.outcome, ["ok", "ok_with_warning", "incomplete", "failed", "cancelled"]), since: timestamp(run.since),
        has_error: !!run.error, observer: member(observation?.observer, ["connected", "recovering", "unknown"]), disconnects: count(observation?.disconnectCount),
        last_heartbeat: timestamp(observation?.heartbeatAt), last_progress: timestamp(observation?.lastProgressAt),
        event_reader: reader && {
          history: member(reader.history, ["pending", "success", "error"]),
          stream: member(reader.stream, ["connecting", "live", "reconnecting", "polling", "terminal", "error"]),
          cursor: count(reader.cursor), updated_at: timestamp(reader.updated),
          last_failures: reader.failures.slice(0, 3).flatMap(item => item ? [{
            stage: member(item.stage, ["history", "stream", "backfill"]),
            kind: member(item.kind, ["http", "network", "timeout", "contract", "interrupted"]),
            at: timestamp(item.at),
            http_status: item.http && item.http >= 400 && item.http <= 599 ? count(item.http) : undefined,
            request_id: item.requestId && /^[0-9a-f]{8}$/i.test(item.requestId) ? item.requestId : undefined,
          }] : []),
        },
      },
      cached_message_count: messages ? input.messages?.length : undefined,
      recent_messages: messages?.map(m => ({
        id: identifier(m.id), sequence: count(m.sequence), role: member(m.role, ["user", "assistant", "system"]),
        run_id: identifier(m.runId), at: timestamp(m.createdAt),
      })),
    } : undefined,
  };
}
