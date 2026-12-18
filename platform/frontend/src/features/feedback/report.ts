import type { CatalogEntry } from "../../lib/api";
import type { ChatMessage } from "../chat/types";
import type { SessionMessage } from "../sessions/types";

const allowed = /^(?:ok|network|client_timeout|invalid_zip|save_failed|stream_closed|stream_error|uncaught|unhandled|http_[45]\d\d|diagnostics_(?:deadline|storage_full|storage_denied|temp_unavailable|worker_failed|input_limit|cleanup_unconfirmed|interrupted_for_restart|output_invalid|completion_missing|completion_invalid|client_disconnected))$/;

export function resultCode(value: unknown, fallback: string) {
  if (typeof value === "string" && allowed.test(value)) return value;
  return allowed.test(fallback) ? fallback : "network";
}

export function platformName(agent: string) {
  if (/Windows/i.test(agent)) return "Windows";
  if (/Macintosh/i.test(agent)) return "macOS";
  if (/Linux/i.test(agent)) return "Linux";
  return "Other";
}

export function versionNumber(version?: string | null) {
  return version && /^\d{1,5}(\.\d{1,5}){1,3}(-(?:alpha|beta|rc)\.?\d{0,4})?$/.test(version) ? version : "unknown";
}

export function newId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
}

// Construct each target explicitly. The source objects can contain entire documents.
function id(value?: string | null) {
  return value && /^[\w.:-]{1,160}$/.test(value) ? value : undefined;
}

function timestamp(value?: string) {
  if (!value) return undefined;
  const time = new Date(value);
  return Number.isFinite(time.valueOf()) ? time.toISOString() : undefined;
}

export function messageTarget(project: string, session: string, message: ChatMessage, saved?: SessionMessage) {
  const original = saved?.id === message.id && saved.sessionId === session ? saved : undefined;
  return {
    kind: "message" as const, project_id: id(project), session_id: id(session),
    message_id: id(message.id), role: message.role, sequence: original?.sequence ?? message.sequence,
    run_id: id(original?.runId ?? message.runId), command_id: id(original?.commandId ?? message.commandId),
    message_at: timestamp(original?.createdAt),
  };
}

export function artifactTarget(project: string, artifact: string, version?: number, revision?: string | null) {
  return { kind: "artifact" as const, project_id: id(project), artifact_id: id(artifact),
    artifact_version: version, revision_id: id(revision) };
}

export function outputTarget(project: string, session: string, entry: CatalogEntry) {
  return { ...artifactTarget(project, entry.artifactId, entry.version),
    // The project catalog can include outputs inherited from an earlier session.
    viewing_session_id: id(session), run_id: id(entry.producedByRunId), artifact_at: timestamp(entry.createdAt) };
}

export type FeedbackTarget = ReturnType<typeof messageTarget | typeof artifactTarget | typeof outputTarget>
  | { kind: "login" }
  | { kind: "diagnostics"; scope: "summary" | "detailed"; project_id?: string; session_id?: string;
      request_id?: string; code: string };

export function exportTarget(project: string, session: string, scope: "summary" | "detailed",
  code: string, requestId?: string | null): FeedbackTarget {
  return { kind: "diagnostics", scope, project_id: id(project), session_id: id(session),
    code: resultCode(code, "network"), request_id: requestId && /^[a-f0-9]{8}$/i.test(requestId) ? requestId : undefined };
}

export function cleanNote(text: string) {
  return text.trim().replace(/\b(?:sk-[\w-]{8,}|Bearer\s+\S+|(?:api[_-]?key|token|password)\s*[:=]\s*\S+)/gi, "[redacted]");
}

export function feedbackReport(target: FeedbackTarget | undefined, version: string | undefined | null,
  draft: { reportId: string; created: Date; when: string; description: string; expected: string; agent: string; consent: boolean }) {
  return {
    schema: "sciencemate.feedback.v1", report_id: draft.reportId, created_at: draft.created.toISOString(),
    occurred_at: timestamp(draft.when) ?? null, os: platformName(draft.agent), version: versionNumber(version),
    stage: target?.kind ?? "other", code: target?.kind === "diagnostics" ? target.code : "reported",
    statistics_consent: draft.consent, description: cleanNote(draft.description),
    expected: cleanNote(draft.expected), target,
  };
}
