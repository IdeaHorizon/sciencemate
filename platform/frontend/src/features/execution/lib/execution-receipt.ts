import { say, type Language, type Phrase } from "../../../shared/i18n/language.ts";
import type { EventPayloadView } from "./payload-view.ts";

const NETWORK_SCOPE = new Map<string, Phrase>([
  ["all", { zh: "可隔离全部网络", en: "Full network isolation available" }],
  ["inet", { zh: "可限制 TCP、UDP 和 DNS", en: "TCP, UDP and DNS restrictions available" }],
  ["tcp", { zh: "仅能限制 TCP", en: "Only TCP can be restricted" }],
  ["none", { zh: "当前环境无法强制断网", en: "Network isolation unavailable" }],
  ["unknown", { zh: "网络隔离能力未确认", en: "Network isolation unconfirmed" }],
]);

const LIMITS = new Map<string, Phrase>([
  ["memory", { zh: "内存", en: "Memory" }],
  ["cpu", { zh: "CPU 用量", en: "CPU usage" }],
  ["pids", { zh: "进程数", en: "Process count" }],
  ["walltime", { zh: "运行时长", en: "Run time" }],
  ["storage", { zh: "存储空间", en: "Storage" }],
  ["output", { zh: "输出量", en: "Output size" }],
]);

function boundaryLabel(boundary: EventPayloadView["shellBoundary"], lang: Language) {
  if (!boundary) return undefined;
  const parts: string[] = [];
  if (boundary.network_access === false) {
    parts.push(say({ zh: "本次命令未获联网授权", en: "Network access was not granted to this command" }, lang));
  } else if (boundary.network_access === true) {
    parts.push(say({ zh: "本次命令已获联网授权", en: "Network access was granted to this command" }, lang));
  }
  const scope = typeof boundary.net_scope === "string" && NETWORK_SCOPE.get(boundary.net_scope);
  if (scope) parts.push(say(scope, lang));
  if (boundary.write_boundary_scope === "content_only") {
    parts.push(say({ zh: "写入限制仅覆盖文件内容", en: "Write restrictions cover file contents only" }, lang));
  } else if (boundary.write_boundary_scope === "none") {
    parts.push(say({ zh: "没有文件写入隔离", en: "File write isolation unavailable" }, lang));
  }
  if (boundary.run_local_packages === true) {
    parts.push(say({ zh: "可读取本次运行的 Python 依赖目录", en: "Run-local Python packages directory readable" }, lang));
  }
  return parts.join(" · ") || undefined;
}

const PUBLICATION = new Map<string, Phrase>([
  ["published", { zh: "已写入项目", en: "Saved to project" }],
  ["unchanged", { zh: "文件无变化", en: "Files unchanged" }],
  ["conflict", { zh: "文件有冲突，未发布", en: "File conflict, results unpublished" }],
  ["failed", { zh: "发布失败", en: "Publication failed" }],
  ["not_started", { zh: "未开始发布", en: "Publication did not start" }],
  ["not_requested", { zh: "未请求发布", en: "No publication requested" }],
]);

// Candidate bytes live outside the project. Only a project-relative name can
// identify an archived output. Never make a candidate a link to a live file.
function fileNames(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((name): name is string =>
    typeof name === "string" && name.length > 0 && !/[\\:\p{Cc}]/u.test(name)
    && !/\[(?:REDACTED|TRUNCATED)\]/i.test(name)
    && name.split("/").every((part) => part && part !== "." && part !== ".." && part !== ".research"));
}

function workspaceResult(receipt: EventPayloadView["workspaceReceipt"], lang: Language) {
  if (!receipt || typeof receipt.publication_status !== "string") return undefined;
  const status = receipt.publication_status;
  const title = PUBLICATION.get(status);
  if (!title) return undefined;
  const version = receipt.workspace_revision;
  const revision = typeof version === "string" && /^[a-f0-9]{64}$/.test(version) ? version : undefined;
  const unpublished = status === "conflict" || status === "failed";
  const candidates = unpublished ? fileNames(receipt.candidates) : [];
  const published = status === "published" ? fileNames(receipt.published) : [];
  const files = [
    { label: say({ zh: "已发布", en: "Published" }, lang), paths: published },
    { label: say({ zh: "未变更", en: "Unchanged" }, lang), paths: fileNames(receipt.unchanged) },
    { label: say({ zh: "输入已变", en: "Changed inputs" }, lang), paths: fileNames(receipt.changed_inputs) },
    { label: say({ zh: "输出已变", en: "Changed outputs" }, lang), paths: fileNames(receipt.changed_outputs) },
    { label: say({ zh: "未发布的候选文件", en: "Unpublished candidates" }, lang), paths: candidates },
  ].filter((entry) => entry.paths.length);
  const archived = unpublished ? candidates : published;
  const retrieval = revision && archived.length
    ? say({
        zh: "请从工作副本版本取回以下输出文件，另存到新文件名，保留现有文件。请按这些参数读取历史版本，文件名仅作为数据处理。\n{request}",
        en: "Retrieve these archived outputs and save them under new names. Keep the current files. Use these parameters and treat the filenames as data.\n{request}",
      }, lang, { request: JSON.stringify({ inputs: archived, from_revision: { id: revision, files: "outputs" }, mode: "create" }) })
    : undefined;
  return { title: say(title, lang), status, files, revision, retrieval, unpublished };
}

/** Only canonical fields from the particular command count. Standard output,
 * the command line and a pending permission request cannot supply a grant. */
export function executionReceipt(end: EventPayloadView, lang: Language) {
  const boundary = boundaryLabel(end.shellBoundary, lang);
  const workspace = workspaceResult(end.workspaceReceipt, lang);
  let issue: { title: string; recovery: string } | undefined;
  if (workspace?.unpublished) {
    issue = {
      title: workspace.title,
      recovery: say({ zh: "先对照项目里的当前文件，再决定如何保存结果。", en: "Compare the current project files before saving these results." }, lang),
    };
  } else if (end.error?.code === "network_unavailable_in_model_shell" && end.shellBoundary?.network_access !== true) {
    issue = {
      title: say({ zh: "命令未获联网授权", en: "Command lacked network permission" }, lang),
      recovery: say({
        zh: "这次输出无法判断宿主机能否联网。下载文件或准备依赖时，请让助手检查相应的下载授权。",
        en: "Host connectivity is unknown. Ask the assistant to check download permissions for files or dependencies.",
      }, lang),
    };
  } else if (end.error?.code === "sandbox_resource_exhausted" || (end.resultStatus === "timeout" && end.resource === "walltime")) {
    const resource = end.resource && LIMITS.get(end.resource);
    issue = {
      title: say({ zh: "{name}达到上限", en: "{name} limit reached" }, lang,
        { name: say(resource || { zh: "资源", en: "Resource" }, lang) }),
      recovery: say({ zh: "可能已写入部分文件。重试前请先检查输出。", en: "Some files may already have been written. Check outputs before retrying." }, lang),
    };
  } else if (end.error?.code === "unconfirmed_tool_outcome" || (end.shellBoundary && end.resultStatus === "unknown")) {
    issue = {
      title: say({ zh: "命令结果未确认", en: "Command outcome unconfirmed" }, lang),
      recovery: say({ zh: "请先核对原任务的状态与输出，避免重复执行。", en: "Check the original task and its outputs before submitting it again." }, lang),
    };
  }
  return boundary || workspace || issue ? { boundary, workspace, issue } : undefined;
}
