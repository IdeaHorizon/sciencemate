import type { Language } from "../../../shared/i18n/language.ts";
import type { ExecutionEvent } from "./execution-event.ts";
import { readPayload } from "./payload-view.ts";
import type { RunActivityTool } from "./run-activity-detail.ts";
import { isVisibleResearchTool } from "./tool-presentation.ts";

export function appendToGroup<T>(groups: Map<string, T[]>, key: string, value: T) {
  const existing = groups.get(key);
  if (existing) existing.push(value);
  else groups.set(key, [value]);
}

/** Mutable working set. No array owned by this index is published to React. */
export class ActivityIndex {
  readonly stepEvents = new Map<string, ExecutionEvent[]>();
  readonly toolEvents = new Map<string, ExecutionEvent[]>();
  readonly stepRunId = new Map<string, string | undefined>();
  readonly nodeTypeByRun = new Map<string, string>();
  readonly parentByRun = new Map<string, string>();
  readonly eventsByRun = new Map<string, ExecutionEvent[]>();
  readonly lifecycle: ExecutionEvent[] = [];
  readonly notices: ExecutionEvent[] = [];
  readonly artifacts: ExecutionEvent[] = [];
  readonly changes: ExecutionEvent[] = [];
  readonly statements: ExecutionEvent[] = [];
  readonly warnings = new Map<string, Set<string>>();
  readonly tools = new Map<string, { lang: Language; tool: RunActivityTool }>();
  private readonly toolByEvent = new Map<string, string>();
  rootRunId?: string;
  hasAssistantResponse = false;
  retryCount = 0;
  ordered: readonly ExecutionEvent[] = [];

  extend(ordered: readonly ExecutionEvent[]) {
    for (let i = this.ordered.length; i < ordered.length; i++) this.add(ordered[i]);
    this.ordered = ordered;
    return this;
  }

  private add(event: ExecutionEvent) {
    const { runId, parentRunId, kind } = event;
    const payload = readPayload(event);
    if (!parentRunId && runId) this.rootRunId ??= runId;
    if (runId && parentRunId && !this.parentByRun.has(runId)) this.parentByRun.set(runId, parentRunId);
    appendToGroup(this.eventsByRun, runId || "", event);
    if (kind.startsWith("run.") || kind === "session.completed") this.lifecycle.push(event);
    if (kind === "run.retrying" || kind === "run.recovering") this.retryCount++;
    if (kind === "session.message" && payload.role === "assistant" && payload.text) this.hasAssistantResponse = true;
    if (kind.startsWith("artifact.")) this.artifacts.push(event);
    if (kind === "workspace.changed") this.changes.push(event);
    if (kind === "autonomy.downgraded" || kind === "autonomy.weak_walls") this.notices.push(event);
    if (kind === "agent.message" || kind === "orchestrator.said" || kind === "node.dispatched"
        || kind === "interrupt.acknowledged" || kind === "interject.queued") this.statements.push(event);

    // Keep the first owner even when its event is hidden from the transcript.
    if (payload.stepId && !this.stepRunId.has(payload.stepId)) this.stepRunId.set(payload.stepId, runId);
    const nodeType = event.payload.nodeType;
    if (runId && typeof nodeType === "string" && nodeType && !this.nodeTypeByRun.has(runId)) {
      this.nodeTypeByRun.set(runId, nodeType);
    }
    if (kind.startsWith("step.") && payload.stepId) appendToGroup(this.stepEvents, payload.stepId, event);
    if (kind.startsWith("tool.")) {
      if (payload.technicalName && !isVisibleResearchTool(payload.technicalName)) return;
      const id = payload.toolCallId ?? `unassociated:${event.id}`;
      appendToGroup(this.toolEvents, id, event);
      this.toolByEvent.set(event.id, id);
      this.tools.delete(id);
    }
    if (kind === "redaction.warning") {
      const source = typeof event.payload.sourceEventId === "string"
        ? event.payload.sourceEventId : event.source.derivedFrom?.[0];
      if (!source || !Array.isArray(event.payload.codes)) return;
      const codes = this.warnings.get(source) ?? new Set<string>();
      for (const code of event.payload.codes) if (typeof code === "string") codes.add(code);
      this.warnings.set(source, codes);
      const id = this.toolByEvent.get(source);
      if (id !== undefined) this.tools.delete(id);
    }
  }
}

const indexes = new WeakMap<readonly ExecutionEvent[], ActivityIndex>();

/** Only the registry can prove that the entire prefix is unchanged. Transfer
 * ownership instead of retaining a chain of prior snapshots. A late event,
 * a separate fetch or a second branch always gets a fresh index. */
export function appendRunEventBatch(current: ExecutionEvent[], added: ExecutionEvent[]) {
  const events = current.concat(added);
  if (added.some((event, i) => event.sequence <= (events[current.length + i - 1]?.sequence ?? 0))) {
    return events.sort((a, b) => a.sequence - b.sequence);
  }
  const index = indexes.get(current);
  if (index) {
    indexes.delete(current);
    indexes.set(events, index);
  }
  return events;
}

export function activityIndexFor(events: readonly ExecutionEvent[]) {
  const index = indexes.get(events);
  if (index) return index.extend(events);
  const ordered = events.some((event, i) => i > 0 && event.sequence < events[i - 1].sequence)
    ? [...events].sort((a, b) => a.sequence - b.sequence)
    : events;
  const fresh = new ActivityIndex().extend(ordered);
  if (ordered === events) indexes.set(events, fresh);
  return fresh;
}
