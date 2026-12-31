import { API_BASE_URL, ApiError, api, type CurrentUser } from "@/lib/api";
import {
  adaptCanonicalSession,
  adaptSessionNavigation,
  type NavigationPayload,
  type CanonicalSessionPayload,
} from "../lib/session-adapter";
import { readMessageWindow, type WindowOptions, type MessageWindow } from "../lib/message-window";
import { sessionFixtures, sessionMessageFixtures } from "../fixtures/session-fixtures";
import type { ScienceGoal, ScienceGoalPatch } from "../lib/science-goal";
import { projectSessionsCollectionPath, scienceGoalPath } from "../lib/session-paths";
import {
  adaptSessionCandidate,
  adaptSessionChangeSet,
  adaptSessionConflict,
  adaptSessionConflicts,
  buildSessionCandidateRequest,
} from "../lib/change-set-adapter";
import type {
  ResearchSession,
  SessionNavigationItem,
  ProjectFileTree,
  SessionCandidateInput,
  SessionChangeSet,
} from "../types";
import { say, type Language } from "@/shared/i18n";
import { resultCode } from "@/features/feedback/report";
import { ContractViolation } from "@/shared/contract-violation";
import {
  DIAGNOSTICS_STREAM, DiagnosticsStreamError, readDiagnosticsStream, type ExportProgress,
} from "../lib/diagnostics-stream";
import { diagnosticsFailureMessage, diagnosticsFilename, looksLikeDiagnosticsZip, type DiagnosticsScope } from "../lib/diagnostics";
import type { EnvironmentRepairResult, SessionEnvironment } from "../lib/environment";

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body) headers.set("Content-Type", "application/json");
  const response = await api.fetchWithAuth(`${API_BASE_URL}${path}`, { ...init, headers });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw ApiError.fromBody(body, response.status);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

function payloadItems<T>(payload: T[] | { items: T[] }) {
  return Array.isArray(payload) ? payload : payload.items;
}

export type SessionDataMode = "api" | "fixture";

export async function listProjectSessions(
  projectId: string,
  lang: Language,
  currentUser?: CurrentUser | null,
  mode: SessionDataMode = "api",
  signal?: AbortSignal,
): Promise<SessionNavigationItem[]> {
  if (mode === "fixture") return sessionFixtures(projectId, lang, currentUser);
  // 不再顺带拉 /runs：会话的局面由后端在 payload 里给成品。原先这里拉项目
  // 最近 100 条 run 供客户端自己推导，于是 run 多的项目里，老会话拿不到自己
  // 的 run，一律显示成 "Ready"。
  // Older servers ignore the view parameter and return a full array.
  const payload = await requestJson<NavigationPayload[] | { items: NavigationPayload[] }>(
    projectSessionsCollectionPath(projectId, { includeArchived: true, navigation: true }),
    { signal },
  );
  return payloadItems(payload).map((session) => adaptSessionNavigation(session, lang));
}

export async function getProjectSession(
  projectId: string,
  sessionId: string,
  lang: Language,
  currentUser?: CurrentUser | null,
  mode: SessionDataMode = "api",
  signal?: AbortSignal,
): Promise<ResearchSession> {
  if (mode === "fixture") {
    const fixture = sessionFixtures(projectId, lang, currentUser).find((session) => session.id === sessionId);
    // 演示模式下扮后端那句 404 —— 打不开会话的页面会照念 ApiError 的 message。
    if (!fixture) throw new ApiError(say({ zh: "找不到这个会话", en: "Session not found" }, lang), 404);
    return fixture;
  }
  const payload = await requestJson<CanonicalSessionPayload>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}`,
    { signal },
  );
  if (payload.projectId !== projectId || payload.id !== sessionId) {
    throw new ContractViolation("Session identity mismatch.");
  }
  return adaptCanonicalSession(payload, lang, currentUser);
}

export function updateScienceGoal(projectId: string, sessionId: string, patch: ScienceGoalPatch) {
  return requestJson<ScienceGoal>(scienceGoalPath(projectId, sessionId), {
    method: "PATCH",
    body: JSON.stringify(patch),
  });
}

export async function listSessionMessages(
  projectId: string,
  sessionId: string,
  lang: Language,
  mode: SessionDataMode,
  options: WindowOptions,
): Promise<MessageWindow> {
  if (mode === "fixture") {
    return { items: sessionMessageFixtures(sessionId, lang), before: null, after: 0 };
  }
  const path = projectSessionsCollectionPath(projectId) + "/" + encodeURIComponent(sessionId) + "/messages";
  return readMessageWindow(sessionId, (params, signal) => requestJson(path + "?" + params, { signal }), options);
}

/** 标题由调用方按界面语言给 —— 它会存进库，此后谁打开都是这几个字。 */
export async function createProjectSession(projectId: string, title: string, researchWorkspaceId?: string) {
  return requestJson<CanonicalSessionPayload>(
    projectSessionsCollectionPath(projectId),
    { method: "POST", body: JSON.stringify({ title, researchWorkspaceId, automaticWorkspace: true }) },
  );
}

export interface ProjectResearchWorkspace {
  id: string;
  title: string;
  branch: string;
}

export interface ResearchMigrationConflict {
  path: string;
  reason?: string;
  candidates: { workspace_id: string; record: { sha256?: string } | null }[];
}

export interface ProjectResearchWorkspaces {
  activeWorkspaceId: string;
  workspaces: ProjectResearchWorkspace[];
  migration: { conflicts?: ResearchMigrationConflict[] };
}

export function listResearchWorkspaces(projectId: string) {
  return requestJson<ProjectResearchWorkspaces>(`/projects/${encodeURIComponent(projectId)}/workspaces`);
}

export function createResearchWorkspace(projectId: string, sourceWorkspaceId: string) {
  return requestJson<ProjectResearchWorkspace>(`/projects/${encodeURIComponent(projectId)}/workspaces`, {
    method: "POST", body: JSON.stringify({ title: undefined, sourceWorkspaceId }),
  });
}

export function activateResearchWorkspace(projectId: string, workspaceId: string) {
  return requestJson<ProjectResearchWorkspace>(`/projects/${encodeURIComponent(projectId)}/workspaces/${encodeURIComponent(workspaceId)}/activate`, { method: "POST" });
}

export function resolveResearchMigration(projectId: string, path: string, sourceWorkspaceId: string) {
  return requestJson(`/projects/${encodeURIComponent(projectId)}/workspaces/migration/resolve`, {
    method: "POST", body: JSON.stringify({ path, sourceWorkspaceId }),
  });
}

export function setProjectDefaultModel(projectId: string, modelBackendId: string) {
  return requestJson(`/projects/${encodeURIComponent(projectId)}/workspaces/profile`, {
    method: "PUT", body: JSON.stringify({ modelBackendId }),
  });
}

export async function renameProjectSession(projectId: string, sessionId: string, title: string) {
  return requestJson<CanonicalSessionPayload>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}`,
    { method: "PATCH", body: JSON.stringify({ title }) },
  );
}

/**
 * 收起一个会话。什么都没发生过的（无消息 / 无 run / 无改动）后端会**直接删掉**，
 * 并在 `outcome` 里说明它做了哪一件——"空"的判据在后端一处，前端不自己数。
 */
export async function archiveProjectSession(projectId: string, sessionId: string) {
  return requestJson<{ outcome: "archived" | "deleted"; session: CanonicalSessionPayload | null }>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/archive`,
    { method: "POST" },
  );
}

/** 恢复已归档会话，使其重新回到活跃列表。 */
export async function restoreProjectSession(projectId: string, sessionId: string) {
  return requestJson<CanonicalSessionPayload>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/restore`,
    { method: "POST" },
  );
}

/** 从现有会话分叉出一个独立研究分支与新会话（复制历史对话，保留原会话不变）。 */
export async function forkProjectSession(
  projectId: string,
  sessionId: string,
  options?: { title?: string; forkWorkspace?: boolean },
) {
  return requestJson<CanonicalSessionPayload>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/fork`,
    {
      method: "POST",
      body: JSON.stringify({
        title: options?.title,
        forkWorkspace: options?.forkWorkspace ?? true,
      }),
    },
  );
}

/** 显式永久删除会话（含非空会话）。 */
export async function deleteProjectSession(projectId: string, sessionId: string, force = true) {
  const query = force ? "?force=true" : "";
  return requestJson<void>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}${query}`,
    { method: "DELETE" },
  );
}

/** 撤销本会话最近一次写（Git revert，留痕；冻结产物不许回滚）。 */
export async function undoLastSessionWrite(projectId: string, sessionId: string) {
  return requestJson<{
    revertedSubject: string;
    headCommit: string;
    changedPaths: string[];
  }>(`/projects/${projectId}/sessions/${sessionId}/undo`, { method: "POST" });
}

export class DiagnosticsError extends ApiError {
  readonly code: string;
  readonly requestId: string | null;
  elapsed?: number;

  constructor(message: string, status: number, code: unknown, requestId: string | null = null) {
    super(message, status);
    this.code = resultCode(code, "http_" + status);
    this.requestId = requestId;
  }
}

/** The summary has its own route. Never retry with a detailed archive on an old server. */
export async function fetchSessionDiagnostics(
  projectId: string,
  sessionId: string,
  lang: Language,
  scope: DiagnosticsScope,
  signal: AbortSignal,
  onProgress: (progress: ExportProgress) => void,
): Promise<{ blob: Blob; filename: string; requestId: string | null }> {
  const suffix = scope === "summary" ? "/summary" : "";
  const response = await api.fetchWithAuth(
    `${API_BASE_URL}/projects/${projectId}/sessions/${sessionId}/diagnostics${suffix}`,
    { signal, headers: { Accept: DIAGNOSTICS_STREAM } },
  ).catch(() => {
    throw new DiagnosticsError(say({
      zh: "诊断请求未收到响应。请检查应用与服务器的连接后重试。",
      en: "No response to the diagnostics request. Check the server connection and try again.",
    }, lang), 0, "network");
  });
  const requestId = response.headers.get("X-Request-ID");
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const code = body?.detail?.code ?? body?.code;
    throw new DiagnosticsError(diagnosticsFailureMessage(response.status, body?.detail ?? body, lang, requestId, scope),
      response.status, typeof code === "string" && code.startsWith("diagnostics_") ? code : null,
      typeof body?.detail?.request_id === "string" ? body.detail.request_id : requestId);
  }
  let blob: Blob | undefined;
  let filename = diagnosticsFilename(response.headers.get("Content-Disposition"), sessionId, scope);
  try {
    if (response.headers.get("content-type")?.split(";")[0] === DIAGNOSTICS_STREAM) {
      ({ blob, filename } = await readDiagnosticsStream(response, sessionId, scope, signal, onProgress));
    } else {
      // Older servers return a plain ZIP. Keep the same scope and cancellation.
      blob = await response.blob();
    }
  } catch (error) {
    signal.throwIfAborted();
    if (error instanceof DiagnosticsStreamError) {
      const detail = error.detail as { code?: unknown; request_id?: unknown } | null;
      throw new DiagnosticsError(
        diagnosticsFailureMessage(error.status, detail, lang, requestId, scope),
        error.status, detail?.code, typeof detail?.request_id === "string" ? detail.request_id : requestId,
      );
    }
  }
  signal.throwIfAborted();
  if (!blob || !await looksLikeDiagnosticsZip(blob)) {
    throw new DiagnosticsError(say({
      zh: "未收到完整的诊断 ZIP 文件，请重新下载。{id}",
      en: "The diagnostics ZIP was invalid or incomplete. Download it again. {id}",
    }, lang, { id: requestId ?? "" }), response.status, "invalid_zip", requestId);
  }
  return {
    blob,
    filename,
    requestId,
  };
}

/** 清对话历史（memory / KB / 产物不动）。只在空闲时可用。 */
export async function resetSessionConversation(projectId: string, sessionId: string) {
  return requestJson<{ status: string; clearedMessages?: number }>(
    `/projects/${projectId}/sessions/${sessionId}/reset`,
    { method: "POST" },
  );
}

/** 跳过本次 dreaming（KB 整理）。项目级。 */
export async function skipProjectDreaming(projectId: string) {
  return requestJson<{ status: string }>(
    `/projects/${projectId}/projects-dreaming/skip`,
    { method: "POST" },
  );
}

/**
 * 会话附件：把文件放进本会话工作区，让 agent 能直接 read_file 读。
 *
 * 与资料库上传不是一回事：资料库是"进项目语料供检索"，这里是"你现在看一下
 * 这个文件"。返回路径与预览，由调用方写进草稿 —— 你看到什么，模型就看到什么，
 * 不引入隐藏注入通道。
 */
export type AddedFile = {
  name: string;
  /** 工作区内的相对路径（`sources/<名字>`）。 */
  path: string;
  /** agent 会用的绝对路径 —— 和 sandbox 里是同一条。 */
  absolutePath: string;
  sha256: string;
  sizeBytes: number;
  commitSha: string | null;
  /** false = 同名同内容重传，没有产生新提交。 */
  committed: boolean;
  staged?: boolean;
  uploadId?: string;
};

export class MaterialNameConflict extends ApiError {}

/**
 * 把一份文件交进**这个会话的工作区**。平台上传文件的唯一入口。
 *
 * 落点是 `sources/<名字>`，agent 下一轮就能按绝对路径读到；要跨
 * 会话复用就发布，和其它任何改动同一条路。老实现有两个入口（会话附件、项目
 * 材料）落在两个地方，各覆盖一半场景 —— 用户在会话里传的文件正好落进两者
 * 中间那个洞里，谁都读不到。
 */
export async function addFileToSession(
  projectId: string,
  sessionId: string,
  file: File,
  note = "",
  // 兜底文案跟着界面语言 —— 后端给了 detail.message 就用后端那句。
  lang: Language,
) {
  const form = new FormData();
  form.append("file", file);
  if (note) form.append("note", note);
  // 走与其它调用同一条鉴权路径（api.fetchWithAuth）；multipart 不能自己设
  // Content-Type，交给浏览器带 boundary。
  const response = await api.fetchWithAuth(
    `${API_BASE_URL}/projects/${projectId}/sessions/${sessionId}/files`,
    { method: "POST", body: form },
  );
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const detail = body?.detail;
    // 后端把「上限多少、超了走哪条路」放在 detail.message 里。把整个对象
    // 丢给 String() 会渲染成 [object Object]，用户拿不到那句唯一有用的话。
    const message =
      typeof detail === "string"
        ? detail
        : typeof detail?.message === "string"
          ? detail.message
          : say({ zh: "上传失败（HTTP {status}）", en: "Upload failed (HTTP {status})" }, lang, { status: response.status });
    if (response.status === 409 && detail?.code === "material_name_conflict") {
      throw new MaterialNameConflict(message, response.status);
    }
    throw new ApiError(message, response.status);
  }
  return response.json() as Promise<AddedFile>;
}

/**
 * 跑轮中插话：把一句话投递给**正在干活**的 agent。
 *
 * 与发新消息的区别：新消息要等这一轮结束才轮得到，插话是**当下**送进去的
 * —— agent 会在几秒内取走，然后决定是把话注入给正在跑的子节点、取消它、
 * 还是只回一句进度。回执只保证"已投递"，不保证"已照办"。
 */
export async function interruptSession(
  projectId: string,
  sessionId: string,
  text: string,
) {
  return requestJson<{ status: string; deliveredAt: string }>(
    `/projects/${projectId}/sessions/${sessionId}/interrupt`,
    { method: "POST", body: JSON.stringify({ text }) },
  );
}

/** Interrupt exactly the displayed execution; its worker reports the final outcome. */
export async function interruptRun(runId: string) {
  return requestJson<{ runId: string; status: string }>(
    `/runs/${encodeURIComponent(runId)}/interrupt`,
    { method: "POST", body: JSON.stringify({}) },
  );
}

export async function interjectQueuedInput(projectId: string, sessionId: string, commandId: string, runId: string) {
  return requestJson<{ runId: string; status: string; messageSequence: number }>(
    `/projects/${projectId}/sessions/${sessionId}/queued-inputs/${commandId}/interject?run_id=${encodeURIComponent(runId)}`,
    { method: "POST" },
  );
}

export async function withdrawQueuedInput(projectId: string, sessionId: string, commandId: string) {
  return requestJson<void>(`/projects/${projectId}/sessions/${sessionId}/queued-inputs/${commandId}`, { method: "DELETE" });
}

export async function getSessionChangeSet(projectId: string, sessionId: string): Promise<SessionChangeSet | null> {
  try {
    const payload = await requestJson<unknown>(
      `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/change-set`,
    );
    return adaptSessionChangeSet(payload, { projectId, sessionId });
  } catch (error) {
    // 会话还没有变更集时后端如实 404 —— 这里的 null 是「没有」，不是「接口不可用」。
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/**
 * 列举工作区里 `path` 那一层（`""` = 根）—— 树是展开一层取一层的。
 *
 * `sessionId` 可以为空：那时问的是**项目主干**。一个还没开过会话的项目，
 * 仓库里照样有文件（建仓骨架、别人发布过来的产物），说"没有会话"然后一个
 * 都不列是在撒谎（2026-09-10 真机看出来的）。
 */
export async function getSessionProjectTree(
  projectId: string,
  sessionId: string,
  path = "",
  expanded: string[] = [],
  signal?: AbortSignal,
) {
  const params = new URLSearchParams();
  if (sessionId) params.set("sessionId", sessionId);
  if (path) params.set("path", path);
  for (const item of expanded) params.append("expanded", item);
  const query = params.size ? `?${params}` : "";
  return requestJson<ProjectFileTree & { levels?: ProjectFileTree[] }>(
    `/projects/${encodeURIComponent(projectId)}/repository/tree${query}`, { signal },
  );
}

export function getSessionMaterials(projectId: string, sessionId: string, signal: AbortSignal) {
  // Older servers ignore view but still return the same receipt fields from sources.
  const query = new URLSearchParams({ sessionId, path: "sources", view: "materials" });
  return requestJson<{ entries: {
    name: string; path: string; sha256?: string; missing?: boolean; sizeBytes?: number;
    staged?: boolean; uploadId?: string; retryOf?: string;
  }[] }>(
    `/projects/${encodeURIComponent(projectId)}/repository/tree?${query}`, { signal },
  );
}

/** 读 Project Git 工作树里的一个文件（MEMORY.md / PROJECT.md / 节点产物…）。 */
export async function getProjectRepositoryFile(
  projectId: string,
  path: string,
  sessionId?: string,
): Promise<{ path: string; content: string; truncated?: boolean }> {
  const session = sessionId ? `&sessionId=${encodeURIComponent(sessionId)}` : "";
  return requestJson(
    `/projects/${encodeURIComponent(projectId)}/repository/file`
      + `?path=${encodeURIComponent(path)}${session}`,
  );
}

export async function stageSessionCandidate(
  projectId: string,
  sessionId: string,
  input: SessionCandidateInput,
) {
  const payload = await requestJson<unknown>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/candidates`,
    { method: "POST", body: JSON.stringify(buildSessionCandidateRequest(input)) },
  );
  return adaptSessionCandidate(payload);
}

export async function listSessionConflicts(projectId: string, sessionId: string) {
  const payload = await requestJson<unknown>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/conflicts`,
  );
  return adaptSessionConflicts(payload);
}

export async function resolveSessionConflict(
  projectId: string,
  sessionId: string,
  conflictId: string,
  choice: "use_project" | "use_proposed",
) {
  const payload = await requestJson<unknown>(
    // 冲突的身份是**文件路径** —— git 里冲突就是两边动了同一个文件。
    // 从前它是 merge_conflicts 表里一行的 id。
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/conflicts/resolve`,
    { method: "POST", body: JSON.stringify({ path: conflictId, choice }) },
  );
  return adaptSessionConflict(payload);
}

export async function publishSessionChanges(
  projectId: string,
  sessionId: string,
  message?: string,
) {
  return requestJson<{ commitSha: string; projectId: string; sessionId: string }>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/publish`,
    { method: "POST", body: JSON.stringify(message ? { message } : {}) },
  );
}

/** worker 起来时哪些持久化前提没成立、修好了什么、是不是连续出现（会话顶部的环境条幅）。 */
export async function getSessionEnvironment(projectId: string, sessionId: string) {
  return requestJson<SessionEnvironment>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/environment`,
  );
}

/** 经人点头的修复：只回传 code 与路径，命令由服务端按表重算、以用户自己的身份执行。 */
export async function repairSessionEnvironment(
  projectId: string, sessionId: string, input: { code: string; path: string | null },
) {
  return requestJson<EnvironmentRepairResult>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/environment/repair`,
    { method: "POST", body: JSON.stringify(input) },
  );
}

export function latestSessionId(sessions: SessionNavigationItem[]) {
  return [...sessions]
    .filter((session) => session.lifecycleStatus !== "archived")
    .sort((a, b) => Date.parse(b.updatedAt) - Date.parse(a.updatedAt))[0]?.id ?? null;
}

export function rememberProjectSession(projectId: string, sessionId: string) {
  localStorage.setItem(`atrium.project.${projectId}.recent_session_id`, sessionId);
}

export function recalledProjectSession(projectId: string) {
  return localStorage.getItem(`atrium.project.${projectId}.recent_session_id`);
}

/** Resume the original completion continuation through the concurrent management channel. */
export async function resumeSessionCompletion(projectId: string, sessionId: string, runId: string) {
  return requestJson<{ status: string; runId: string }>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/completions/${encodeURIComponent(runId)}/resume`,
    { method: "POST" },
  );
}

export function recoverSessionPause(projectId: string, sessionId: string, recoveryId: string) {
  return requestJson<{ status: string; runId: string }>(
    `/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/pause-recovery`,
    { method: "POST", body: JSON.stringify({ recoveryId }) },
  );
}
