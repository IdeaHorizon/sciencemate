import type { ExecutionEvent } from "./execution-event.ts";
import { ExecutionReadContractError } from "./execution-read-client.ts";
import type {
  CanonicalRunStreamEnd,
  TransientRunToken,
  TransientRunTokenGap,
} from "./run-event-stream.ts";

export class WebSocketTransportUnavailableError extends Error {
  constructor(message = "ws_unavailable") {
    super(message);
    this.name = "WebSocketTransportUnavailableError";
  }
}

type ActiveSub = {
  sessionId: string;
  runId: string;
  onEvent: (event: ExecutionEvent) => void;
  onToken?: (token: TransientRunToken) => void;
  onTokenGap?: (gap: TransientRunTokenGap) => void;
  resolve: (end: CanonicalRunStreamEnd) => void;
  reject: (error: unknown) => void;
};

type WsFrame = {
  subId?: string;
  type?: string;
  data?: Record<string, unknown>;
  status?: number;
  detail?: string;
};

const WS_SEGMENT = ["events", "ws"].join("/");

function websocketUrl(baseUrl: string): string | null {
  if (typeof globalThis.WebSocket !== "function") return null;
  if (typeof globalThis.location === "undefined") return null;
  const trimmed = baseUrl.replace(/\/$/, "");
  if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
    return [trimmed.replace(/^http/, "ws"), WS_SEGMENT].join("/");
  }
  const protocol = globalThis.location.protocol === "https:" ? "wss:" : "ws:";
  return [protocol + "//" + globalThis.location.host + trimmed, WS_SEGMENT].join("/");
}

class SharedRunEventSocket {
  private socket: WebSocket | null = null;
  private connectPromise: Promise<WebSocket> | null = null;
  private subs = new Map<string, ActiveSub>();
  private subCounter = 0;
  private unavailableUntil = 0;

  private failAll(error: unknown) {
    const pending = [...this.subs.values()];
    this.subs.clear();
    for (const sub of pending) sub.reject(error);
  }

  private async ensureSocket(baseUrl: string, token: string | null): Promise<WebSocket> {
    if (Date.now() < this.unavailableUntil) {
      throw new WebSocketTransportUnavailableError();
    }
    if (this.socket && this.socket.readyState === WebSocket.OPEN) {
      return this.socket;
    }
    if (this.connectPromise) return this.connectPromise;

    const url = websocketUrl(baseUrl);
    if (!url) throw new WebSocketTransportUnavailableError();

    this.connectPromise = new Promise<WebSocket>((resolve, reject) => {
      let settled = false;
      let ws: WebSocket;
      try {
        ws = new WebSocket(url);
      } catch (error) {
        this.unavailableUntil = Date.now() + 30_000;
        this.connectPromise = null;
        reject(new WebSocketTransportUnavailableError(String(error)));
        return;
      }

      const timer = globalThis.setTimeout(() => {
        if (settled) return;
        settled = true;
        this.unavailableUntil = Date.now() + 30_000;
        this.connectPromise = null;
        try { ws.close(); } catch { /* noop */ }
        reject(new WebSocketTransportUnavailableError("ws_handshake_timeout"));
      }, 4_000);

      ws.onopen = () => {
        if (settled) return;
        settled = true;
        globalThis.clearTimeout(timer);
        this.socket = ws;
        this.connectPromise = null;
        if (token) {
          try {
            ws.send(JSON.stringify({ op: "auth", token }));
          } catch { /* handled onclose */ }
        }
        resolve(ws);
      };

      ws.onerror = () => {
        if (!settled) {
          settled = true;
          globalThis.clearTimeout(timer);
          this.unavailableUntil = Date.now() + 30_000;
          this.connectPromise = null;
          reject(new WebSocketTransportUnavailableError("ws_handshake_failed"));
        }
      };

      ws.onclose = () => {
        globalThis.clearTimeout(timer);
        if (this.socket === ws) this.socket = null;
        this.connectPromise = null;
        if (!settled) {
          settled = true;
          this.unavailableUntil = Date.now() + 30_000;
          reject(new WebSocketTransportUnavailableError("ws_closed_early"));
          return;
        }
        this.failAll(new Error("ws_disconnected"));
      };

      ws.onmessage = (event) => {
        let frame: WsFrame;
        try {
          frame = JSON.parse(String(event.data)) as WsFrame;
        } catch {
          return;
        }
        if (!frame.subId) return;
        const sub = this.subs.get(frame.subId);
        if (!sub) return;
        if (frame.type === "execution" && frame.data) {
          sub.onEvent(frame.data as unknown as ExecutionEvent);
        } else if (frame.type === "token" && frame.data) {
          sub.onToken?.(frame.data as unknown as TransientRunToken);
        } else if (frame.type === "token-gap" && frame.data) {
          sub.onTokenGap?.(frame.data as unknown as TransientRunTokenGap);
        } else if (frame.type === "end" && frame.data) {
          this.subs.delete(frame.subId);
          sub.resolve(frame.data as unknown as CanonicalRunStreamEnd);
        } else if (frame.type === "error") {
          this.subs.delete(frame.subId);
          const status = frame.status ?? 500;
          const detail = frame.detail || ["ws_error", String(status)].join(":");
          if (status === 404 || status === 401 || status === 403) {
            sub.reject(new ExecutionReadContractError(detail));
          } else {
            sub.reject(new Error(detail));
          }
        }
      };
    });

    return this.connectPromise;
  }

  async subscribe(options: {
    baseUrl: string;
    token: string | null;
    projectId: string;
    sessionId: string;
    runId: string;
    afterSequence: number;
    language: string;
    onReady?: () => void;
    signal?: AbortSignal;
    onEvent: (event: ExecutionEvent) => void;
    onToken?: (token: TransientRunToken) => void;
    onTokenGap?: (gap: TransientRunTokenGap) => void;
  }): Promise<CanonicalRunStreamEnd> {
    if (options.signal?.aborted) {
      throw options.signal.reason ?? new DOMException("Aborted", "AbortError");
    }
    const ws = await this.ensureSocket(options.baseUrl, options.token);
    if (options.signal?.aborted) {
      throw options.signal.reason ?? new DOMException("Aborted", "AbortError");
    }
    const subId = `sub-${++this.subCounter}`;
    return new Promise<CanonicalRunStreamEnd>((resolve, reject) => {
      const cleanup = () => {
        options.signal?.removeEventListener("abort", onAbort);
        this.subs.delete(subId);
      };
      const onAbort = () => {
        cleanup();
        if (ws.readyState === WebSocket.OPEN) {
          try {
            ws.send(JSON.stringify({ op: "unsubscribe", subId }));
          } catch { /* noop */ }
        }
        reject(options.signal?.reason ?? new DOMException("Aborted", "AbortError"));
      };
      this.subs.set(subId, {
        sessionId: options.sessionId,
        runId: options.runId,
        onEvent: options.onEvent,
        onToken: options.onToken,
        onTokenGap: options.onTokenGap,
        resolve: (end) => {
          cleanup();
          resolve(end);
        },
        reject: (err) => {
          cleanup();
          reject(err);
        },
      });
      options.signal?.addEventListener("abort", onAbort, { once: true });
      try {
        ws.send(JSON.stringify({
          op: "subscribe",
          subId,
          projectId: options.projectId,
          sessionId: options.sessionId,
          runId: options.runId,
          afterSequence: options.afterSequence,
          language: options.language,
        }));
        options.onReady?.();
      } catch (error) {
        cleanup();
        reject(error);
      }
    });
  }
}

const sharedSocket = new SharedRunEventSocket();

export async function readCanonicalRunEventStreamViaWs(options: {
  baseUrl: string;
  token: string | null;
  projectId: string;
  sessionId: string;
  runId: string;
  afterSequence: number;
  language: string;
  onReady?: () => void;
  signal?: AbortSignal;
  onEvent: (event: ExecutionEvent) => void;
  onToken?: (token: TransientRunToken) => void;
  onTokenGap?: (gap: TransientRunTokenGap) => void;
}): Promise<CanonicalRunStreamEnd> {
  return sharedSocket.subscribe(options);
}
