import { resultCode, newId, platformName, versionNumber } from "./report.ts";

export type Stage = "chat" | "artifact" | "login" | "update" | "diagnostics" | "summary" | "frontend";
export type Counter = { stage: Stage; code: string; count: number };
type Snapshot = {
  schema: "sciencemate.metrics.v1"; sample_id: string; day: string;
  version: string; os: string; counts: Counter[];
};
type View = { snapshot: Snapshot; delivery: "local" | "pending" | "sent" | "failed" };

export function receiver(value?: string) {
  if (!value) return "";
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash || !/^\/v1\/counts$/.test(url.pathname)) return "";
    return url.href;
  } catch { return ""; }
}
export const destination = receiver(process.env.NEXT_PUBLIC_SCIENCEMATE_METRICS_URL);

export function httpResult(status: number) {
  if (status >= 200 && status < 300) return "ok";
  return Number.isInteger(status) && status >= 400 && status < 600 ? "http_" + status : "network";
}

// Record only completed user operations. In particular, a 200 opening a stream
// says nothing about whether the stream reached its terminal event.
export function requestStage(input: string, method = "GET"): Stage | undefined {
  const path = input.split(/[?#]/, 1)[0];
  if (method === "POST" && /\/auth\/login$/.test(path)) return "login";
  if (method === "GET" && /\/projects\/[^/]+\/(?:catalog|artifacts\/[^/]+\/content)$/.test(path)) return "artifact";
  return undefined;
}

const listeners = new Set<() => void>();
let current: View | undefined;
let publishTimer: ReturnType<typeof setTimeout> | undefined;
let active: AbortController | undefined;
const notify = () => listeners.forEach(listener => listener());
export const metricsView = () => current;
export function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

// Only this window, only after the user opts in. No disk persistence or stable
// identity. A fresh random sample ID makes retries idempotent on the receiver.
export function enableMetrics(version: string | null | undefined, agent: string) {
  if (current) return;
  current = {
    snapshot: { schema: "sciencemate.metrics.v1", day: new Date().toISOString().slice(0, 10),
      version: versionNumber(version), os: platformName(agent), sample_id: newId(), counts: [] },
    delivery: "local",
  };
  if (typeof window !== "undefined") {
    window.addEventListener("error", onException);
    window.addEventListener("unhandledrejection", onRejection);
    window.addEventListener("pagehide", disableMetrics);
  }
  notify();
}

function onException() { measure("frontend")("uncaught"); }
function onRejection() { measure("frontend")("unhandled"); }

export function disableMetrics() {
  if (!current) return;
  current = undefined;
  if (typeof window !== "undefined") {
    window.removeEventListener("error", onException);
    window.removeEventListener("unhandledrejection", onRejection);
    window.removeEventListener("pagehide", disableMetrics);
  }
  clearTimeout(publishTimer);
  publishTimer = undefined;
  active?.abort();
  active = undefined;
  notify();
}

export function measure(stage?: Stage) {
  const sample = current?.snapshot.sample_id;
  let finished = false;
  return (result: string, fallback = "network") => {
    if (finished || !stage || !sample || !current || current.snapshot.sample_id !== sample) return;
    finished = true;
    const code = resultCode(result, fallback);
    const snapshot = current.snapshot;
    const entry = snapshot.counts.find(row => row.stage === stage && row.code === code);
    const counts = entry
      ? snapshot.counts.map(row => row === entry ? { ...row, count: Math.min(1000000, row.count + 1) } : row)
      : [...snapshot.counts, { stage, code, count: 1 }];
    if (counts.length > 128) return;
    current = { snapshot: { ...snapshot, counts }, delivery: destination ? "pending" : "local" };
    if (destination && !publishTimer) publishTimer = setTimeout(sendCounts, 5000);
    notify();
  };
}

export async function sendCounts() {
  const snapshot = current?.snapshot;
  if (!destination || !snapshot?.counts.length) return;
  clearTimeout(publishTimer);
  publishTimer = undefined;
  active?.abort();
  const controller = new AbortController();
  active = controller;
  const timeout = setTimeout(() => controller.abort(), 10000);
  let sent = false;
  try {
    const response = await fetch(destination, {
      method: "POST", body: JSON.stringify(snapshot), headers: { "Content-Type": "application/json" },
      credentials: "omit", referrerPolicy: "no-referrer", redirect: "error", signal: controller.signal,
    });
    sent = response.status === 204;
  } catch { /* Local export remains available. Never fail the original operation. */ }
  finally {
    clearTimeout(timeout);
    if (active === controller) {
      active = undefined;
      if (current?.snapshot === snapshot) {
        current = { snapshot, delivery: sent ? "sent" : "failed" };
        notify();
      }
    }
  }
}
