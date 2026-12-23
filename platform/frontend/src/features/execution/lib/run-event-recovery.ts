import { ContractViolation } from "../../../shared/contract-violation.ts";
import { ExecutionReadApiError, ExecutionStreamInterruptedError } from "./execution-read-client.ts";

// These are safe to keep after recovery. Never retain the response body, URL,
// token, exception message or event payload for a diagnostic.
export function eventReadFailure(stage: "history" | "stream" | "backfill", error: unknown) {
  const api = error instanceof ExecutionReadApiError ? error : undefined;
  const status = api?.status;
  const kind = error instanceof ContractViolation ? "contract"
    : error instanceof ExecutionStreamInterruptedError ? "interrupted"
    : error instanceof Error && error.name === "TimeoutError" ? "timeout"
    : status ? "http" : "network";
  return {
    stage, kind, at: Date.now(),
    http: status && status >= 400 && status <= 599 ? status : undefined,
    requestId: api?.requestId && /^[0-9a-f]{8}$/i.test(api.requestId) ? api.requestId : undefined,
  } as const;
}

export type EventReadFailure = ReturnType<typeof eventReadFailure>;

export function retryableEventRead(error: unknown) {
  if (error instanceof ContractViolation) return false;
  if (error instanceof Error && error.name === "AbortError") return false;
  if (!(error instanceof ExecutionReadApiError)) return true;
  return error.status === 408 || error.status === 429 || error.status >= 500;
}

// A live run has no stream until the first page succeeds. Retry the read only,
// and stop polling as soon as the shared query recovers or the run ends.
export function historyRefreshInterval(follow: boolean, error: unknown) {
  return follow && error && retryableEventRead(error) ? 10_000 : false;
}

// Multiple observers share the same page. A component switching from an
// empty key to the run key can refetch even with retryOnMount disabled.
// Keep explicit refetch() available for a user who has restored access.
export function eventReadPolicy(enabled: boolean, follow: boolean) {
  type PageQuery = { state: { error: unknown } };
  return {
    enabled: (q: PageQuery) => enabled && retryableEventRead(q.state.error),
    retry: (count: number, error: unknown) => count < 1 && retryableEventRead(error),
    refetchInterval: (q: PageQuery) => historyRefreshInterval(follow, q.state.error),
  };
}
