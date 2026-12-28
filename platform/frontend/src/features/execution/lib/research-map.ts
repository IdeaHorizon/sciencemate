import type { ExecutionEvent } from "./execution-event";
import type { RunActivityDetail, RunActivityStep } from "./run-activity-detail";
import type { FlowStepItem } from "./research-flow";
import { canonicalNodeType } from "../../../shared/node-type.ts";

// Governance is declared in harness.yaml. tests/test_research_map_stations_match_node_roles.py
// checks this list. Other types, including future nodes, still appear in the call rows.
const STATION_ORDER = [
  "analysis", "observation", "experiment", "derivation", "writing",
] as const;
export const PRODUCING_STATIONS = new Set<string>(STATION_ORDER);

export function parseRunLineage(runId: string): { dispatcher: string; nodeType: string } | null {
  const match = /::([^:>]+)->([^@:>]+)@d\d+$/.exec(runId);
  if (!match) return null;
  return { dispatcher: canonicalNodeType(match[1]), nodeType: canonicalNodeType(match[2]) };
}

export type ResearchCall = {
  step: RunActivityStep;
  activity: RunActivityDetail;
  nodeType: string;
  callerType: string | null;
  callerStepId?: string;
};

/**
 * Resolve one owning run at a time. Public parentRunId scopes the entire turn.
 * The actual caller is recorded in the child start or on the dispatch event.
 * Index both sides before joining since transcripts can arrive out of order.
 */
export function resolveResearchCalls(
  events: readonly ExecutionEvent[],
  activity: RunActivityDetail,
): ResearchCall[] {
  const starts = new Map<number, ExecutionEvent>();
  const rootIds = new Set<string>();
  for (const event of events) {
    if (event.kind !== "run.started") continue;
    starts.set(event.sequence, event);
    if (!event.parentRunId) {
      if (event.runId) rootIds.add(event.runId);
      if (typeof event.payload.runtimeRunId === "string") rootIds.add(event.payload.runtimeRunId);
    }
  }
  const announcements = new Map(activity.said.flatMap(line =>
    line.dispatch?.dispatchId && line.runId ? [[line.dispatch.dispatchId, line] as const] : [],
  ));
  const calls: ResearchCall[] = [];
  const byRun = new Map<string, ResearchCall[]>();
  const byType = new Map<string, ResearchCall[]>();
  function index(map: Map<string, ResearchCall[]>, key: string, call: ResearchCall) {
    const bucket = map.get(key) ?? [];
    bucket.push(call);
    map.set(key, bucket);
  }
  for (const step of activity.steps) {
    if (step.kind !== "child") continue;
    const start = starts.get(step.dispatchStart ?? step.sequence);
    const lineage = parseRunLineage(step.runId ?? "");
    const name = start?.payload.nodeType;
    const fallback = step.title !== step.runId ? step.title : undefined;
    const nodeType = canonicalNodeType(lineage?.nodeType ||
      (typeof name === "string" && name) || fallback || "research");
    const call = { step, activity, nodeType, callerType: lineage?.dispatcher ?? null };
    calls.push(call);
    index(byType, nodeType, call);
    if (step.runId) index(byRun, step.runId, call);
    const nativeId = start?.payload.runtimeRunId;
    if (typeof nativeId === "string" && nativeId !== step.runId) index(byRun, nativeId, call);
  }

  for (const call of calls) {
    const { step } = call;
    const sequence = step.dispatchStart ?? step.sequence;
    const native = starts.get(sequence)?.payload.parentRuntimeRunId;
    const dispatch = step.dispatchIds?.map(id => announcements.get(id)).find(Boolean);
    let parent: ResearchCall | undefined;
    for (const id of [native, dispatch?.runId]) {
      if (typeof id !== "string" || !id) continue;
      if (rootIds.has(id) || id === step.parentRunId || id.startsWith("orchestrator__")) {
        call.callerType = "_orchestrator";
        break;
      }
      const candidates = byRun.get(id) ?? byRun.get(step.parentRunId + "::" + id);
      if (!candidates) continue;
      const at = dispatch?.sequence ?? sequence;
      parent = candidates.length === 1 ? candidates[0] : candidates.find(({step: item}) =>
        (item.dispatchStart ?? item.sequence) <= at && at < (item.nextDispatchStart ?? Infinity));
      break;
    }
    // Old IDs encode the caller's type but not its round. Only link the
    // card when the available history identifies one possible dispatch.
    if (!native && !dispatch && call.callerType) {
      const candidates = byType.get(call.callerType)?.filter(({step: item}) =>
        (item.dispatchStart ?? item.sequence) < sequence);
      if (candidates?.length === 1) parent = candidates[0];
    }
    if (parent && parent !== call) {
      call.callerType = parent.nodeType;
      call.callerStepId = parent.step.id;
    }
  }
  return calls;
}

export type MapStation = { nodeType: string; visits: number; running: boolean };
export type MapEdge = { from: string; to: string; count: number; active: boolean };
// A station selects a type, a row selects a pair, and a service chip on a
// specific card additionally restricts the results to that parent dispatch.
export type MapTarget = { nodeType: string; callerType?: string | null; callerStepId?: string };
export type MapBranch = { nodeType: string; count: number; running: boolean; hasIssue: boolean };

export type ResearchMapModel = {
  latestStation?: string;
  stations: MapStation[];
  edges: MapEdge[];
  rows: { callerType: string | null; children: MapBranch[] }[];
};

export function matchesMapTarget(item: FlowStepItem, target: MapTarget): boolean {
  return item.nodeType === target.nodeType &&
    (target.callerType === undefined || item.callerType === target.callerType) &&
    (target.callerStepId === undefined || item.callerStepId === target.callerStepId);
}

/** Arcs describe start order only. Rows describe actual direct calls, including
 * service-to-service and review calls. A resume already belongs to its original
 * dispatch in projectRunActivity, so the map and the cards count the same visits. */
export function projectResearchMap(steps: readonly FlowStepItem[]): ResearchMapModel {
  const stations = new Map<string, MapStation>();
  const edges = new Map<string, MapEdge>();
  const rows = new Map<string | null, Map<string, MapBranch>>();
  let previous: string | undefined;
  for (const item of steps) {
    const { nodeType, callerType } = item;
    const running = item.status === "running" || Boolean(item.reviewingNow);
    const row = rows.get(callerType) ?? new Map<string, MapBranch>();
    const branch = row.get(nodeType) ?? { nodeType, count: 0, running: false, hasIssue: false };
    branch.count++;
    branch.running ||= running;
    branch.hasIssue ||= item.hasIssue;
    row.set(nodeType, branch);
    rows.set(callerType, row);

    if (!PRODUCING_STATIONS.has(nodeType)) continue;
    const station = stations.get(nodeType) ?? { nodeType, visits: 0, running: false };
    station.visits++;
    station.running ||= running;
    stations.set(nodeType, station);
    if (previous && previous !== nodeType) {
      const key = previous + "→" + nodeType;
      const edge = edges.get(key) ?? { from: previous, to: nodeType, count: 0, active: false };
      edge.count++;
      edge.active ||= running;
      edges.set(key, edge);
    }
    previous = nodeType;
  }
  return {
    latestStation: previous,
    stations: STATION_ORDER.flatMap(type => stations.get(type) ?? []),
    edges: [...edges.values()],
    rows: Array.from(rows, ([callerType, children]) => ({ callerType, children: [...children.values()] })),
  };
}
