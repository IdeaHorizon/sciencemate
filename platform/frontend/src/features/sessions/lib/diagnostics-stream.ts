import { diagnosticsFilename, type DiagnosticsScope } from "./diagnostics.ts";

export const DIAGNOSTICS_STREAM = "application/vnd.sciencemate.diagnostics-v1";
const stages = ["preparing", "scanning", "reading", "redacting", "compressing", "logs", "finalizing"] as const;
export type ExportProgress =
  | { stage: typeof stages[number]; percent: number }
  | { stage: "downloading"; received: number; total: number };

export class DiagnosticsStreamError extends Error {
  readonly status: number;
  readonly detail: unknown;
  constructor(status: number, detail: unknown) {
    super("diagnostics_export_failed");
    this.status = status;
    this.detail = detail;
  }
}

/** JSON lines until the ZIP header, then exactly size bytes of unencoded binary.
 * A single HTTP request owns both parts, including cancellation and cleanup. */
export async function readDiagnosticsStream(
  response: Response, sessionId: string, scope: DiagnosticsScope,
  signal: AbortSignal, onProgress: (progress: ExportProgress) => void,
) {
  if (!response.body) throw new Error("missing_diagnostics_stream");
  const reader = response.body.getReader();
  const abort = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener("abort", abort, { once: true });
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let line = "";
  let header: { filename: string; size: number } | undefined;
  const parts: BlobPart[] = [];
  let received = 0;
  let nextUpdate = 0;
  try {
    signal.throwIfAborted();
    while (true) {
      const { value, done } = await reader.read();
      signal.throwIfAborted();
      if (done) break;
      let start = 0;
      while (!header && start < value.length) {
        const newline = value.indexOf(10, start);
        const end = newline < 0 ? value.length : newline;
        if (line.length + end - start > 8192) throw new Error("oversized_diagnostics_header");
        line += decoder.decode(value.subarray(start, end), { stream: newline < 0 });
        start = end + 1;
        if (newline < 0) break;
        const event = JSON.parse(line);
        line = "";
        if (event?.type === "progress" && stages.includes(event.stage)
            && Number.isFinite(event.percent) && event.percent >= 0 && event.percent <= 99) {
          onProgress({ stage: event.stage, percent: event.percent });
        } else if (event?.type === "error" && Number.isInteger(event.status)
                   && event.status >= 400 && event.status < 600) {
          throw new DiagnosticsStreamError(event.status, event.detail);
        } else if (event?.type === "zip" && Number.isSafeInteger(event.size) && event.size > 0) {
          const name = typeof event.filename === "string" && /^[\w.-]+\.zip$/i.test(event.filename)
            ? event.filename : diagnosticsFilename(null, sessionId, scope);
          header = { size: event.size, filename: name };
          onProgress({ stage: "downloading", received: 0, total: header.size });
        } else {
          throw new Error("invalid_diagnostics_header");
        }
      }
      if (header && start < value.length) {
        received += value.length - start;
        if (received > header.size) throw new Error("unexpected_diagnostics_data");
        parts.push(start ? value.slice(start) : value);
        if (Date.now() >= nextUpdate || received === header.size) {
          onProgress({ stage: "downloading", received, total: header.size });
          nextUpdate = Date.now() + 100;
        }
      }
    }
    if (!header || received !== header.size) throw new Error("truncated_diagnostics_transfer");
    return { blob: new Blob(parts, { type: "application/zip" }), filename: header.filename };
  } finally {
    signal.removeEventListener("abort", abort);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function elapsedLabel(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  const pad = (n: number) => String(n).padStart(2, "0");
  const minutes = pad(Math.floor(whole / 60) % 60);
  return (whole >= 3600 ? Math.floor(whole / 3600) + ":" : "") + minutes + ":" + pad(whole % 60);
}

export function completionEstimate(
  progress: ExportProgress, start: number, sampled: number,
): number | null {
  const fraction = progress.stage === "downloading"
    ? progress.received / progress.total : progress.percent / 100;
  // Estimate only from measurements. No extrapolation during discovery or
  // when a transfer is too short for a meaningful rate.
  if (fraction < 0.01 || fraction >= 1 || sampled - start < 1000) return null;
  return start + (sampled - start) / fraction;
}
