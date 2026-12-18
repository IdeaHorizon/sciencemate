import { say, type Language } from "../../../shared/i18n/language.ts";

export type DiagnosticsScope = "summary" | "detailed";

/** Prefer the server's ZIP filename. Never allow a path or an alternate extension. */
export function diagnosticsFilename(contentDisposition: string | null, sessionId: string, scope: DiagnosticsScope = "detailed"): string {
  const match = contentDisposition?.match(/filename\*?=(?:UTF-8'')?"?([^";]+)"?/i);
  if (match) {
    try {
      const named = decodeURIComponent(match[1]).trim();
      if (/^[\w.-]+\.zip$/i.test(named)) return named;
    } catch {
      // A malformed Content-Disposition must not discard a valid download.
    }
  }
  const prefix = scope === "summary" ? "session-diagnostics-summary" : "session-diagnostics";
  return `${prefix}-${sessionId.slice(0, 8)}.zip`;
}

/** The collector writes a nonempty ZIP with no archive comment. Reject HTML
 * login pages and interrupted transfers before handing the file to the shell. */
export async function looksLikeDiagnosticsZip(blob: Blob): Promise<boolean> {
  if (blob.size < 26) return false;
  const first = new DataView(await blob.slice(0, 4).arrayBuffer());
  const end = new DataView(await blob.slice(-22).arrayBuffer());
  return first.getUint32(0) === 0x504b0304 && end.getUint32(0) === 0x504b0506;
}

/**
 * 没拿到包时给人看的那句话。
 *
 * 404 有两种：会话不在了（后端说 "Session not found"），或者回答这个请求的
 * 服务器根本没有这个接口（FastAPI 的 "Not Found"）。后一种是真会遇到的 ——
 * 项目住在组织服务器上、而那台服务器比这台桌面旧。说清该升级哪一边，
 * 而不是一句"出错了"。
 */
export function diagnosticsFailureMessage(
  status: number, detail: unknown, lang: Language, requestId?: string | null, scope: DiagnosticsScope = "detailed",
): string {
  if (status === 404 && detail === "Not Found") {
    if (scope === "summary") return say({
      zh: "这台服务器还不支持诊断摘要。请升级服务器。普通诊断包可能包含对话原文。",
      en: "Update the server to enable diagnostics summaries. Detailed archives may contain conversations.",
    }, lang);
    return say({
      zh: "这个会话所在的服务器还不支持诊断包。请让管理员把组织服务器升级到最新版。",
      en: "The server this session lives on does not support diagnostics yet. Ask your administrator to update the organisation server.",
    }, lang);
  }
  const failure = detail && typeof detail === "object"
    ? detail as { code?: unknown; message?: unknown; request_id?: unknown } : {};
  const message = typeof detail === "string" ? detail : failure.message;
  const text = typeof message === "string" && message.trim()
    ? say({ zh: "生成诊断包失败：{detail}", en: "Could not create the diagnostics package: {detail}" }, lang, { detail: message })
    : say({ zh: "生成诊断包失败（HTTP {status}）", en: "Could not create the diagnostics package (HTTP {status})" }, lang, { status });
  const code = typeof failure.code === "string" && /^diagnostics_[a-z_]+$/.test(failure.code) ? failure.code : "";
  const id = typeof failure.request_id === "string" ? failure.request_id : requestId;
  const reference = id && /^[\w-]{1,64}$/.test(id)
    ? say({ zh: "请求 {id}", en: "Request {id}" }, lang, { id }) : "";
  return [text, code, reference].filter(Boolean).join(" · ");
}
