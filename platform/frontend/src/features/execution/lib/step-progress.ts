import { say, type Language } from "../../../shared/i18n/language.ts";
import type { ExecutionEvent } from "./execution-event.ts";
import { blockerCategoryLabel } from "./display-names.ts";
import type { RunActivityStep } from "./run-activity-detail.ts";
import { unrecoveredFailedTools } from "./failure-surface.ts";

function shortReason(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const text = value.replace(/\s+/g, " ").trim();
  return text.length > 180 ? text.slice(0, 179) + "…" : text || undefined;
}

export function blockerDescription(payload: ExecutionEvent["payload"], lang: Language): string {
  const category = blockerCategoryLabel(shortReason(payload.category) ?? "other", lang);
  const summary = shortReason(payload.summary);
  // Resource downloads report curl diagnostics. Show the failed host without URL parameters.
  const host = summary?.match(/^https?:\/\/([\w.-]+)(?=[/:])/i)?.[1];
  if (host && summary && /resolving timed out/i.test(summary)) {
    return say({ zh: "{category} · {host} 域名解析超时。", en: "{category} · DNS lookup for {host} timed out." }, lang, { category, host });
  }
  return summary ? [category, summary].join(" · ") : category;
}

/** Use the latest attempt within this dispatch. Earlier blockers may have been resolved on resume. */
export function childIssue(
  step: RunActivityStep, events: readonly ExecutionEvent[], terminal: ExecutionEvent | undefined, lang: Language,
): string | undefined {
  if (step.status !== "incomplete" && step.status !== "failed") return undefined;
  const lastStart = events.findLast(event => event.kind === "run.started" || event.kind === "run.resumed")?.sequence ?? 0;
  const blocked = events.findLast(event => event.kind === "run.blocked" && event.sequence > lastStart);
  if (blocked) return blockerDescription(blocked.payload, lang);
  const end = terminal && terminal.sequence > lastStart ? terminal.payload : undefined;
  const detail = shortReason(end?.taskOutcomeDetail);
  if (detail) return detail;
  const missing = end?.missingRequiredOutputs;
  if (Array.isArray(missing)) {
    const items = shortReason(missing.filter(item => typeof item === "string").join(lang === "zh" ? "、" : ", "));
    if (items) return say({ zh: "尚未交付 {items}", en: "Missing required outputs · {items}" }, lang, { items });
  }
  const category = shortReason(end?.failureCategory);
  if (category === "provider_unavailable") return say({ zh: "模型服务暂时不可用。", en: "The model service was unavailable." }, lang);
  if (category) return say({ zh: "执行失败（{category}）", en: "Execution failed ({category})" }, lang, { category });
  const lastError = unrecoveredFailedTools([step]).findLast(tool => tool.sequence > lastStart)?.error;
  const message = shortReason(lastError?.message);
  if (message) return say({ zh: "最近一次报错 · {message}", en: "Last error · {message}" }, lang, { message });
  const failure = events.findLast(event => event.kind === "step.failed" && event.sequence > lastStart);
  const reason = shortReason(failure?.payload.errorMessage);
  if (reason) return reason;
  return step.summary ? undefined : say({ zh: "执行记录未说明具体原因。", en: "No reason was recorded." }, lang);
}

export function stepProgressLabel(event: ExecutionEvent, lang: Language): string | undefined {
  if (event.kind !== "step.progress") return undefined;
  const { activityCode, status, actualCells, minimumCells, checkStatus } = event.payload;
  if (activityCode === "mesh_generate") return say({ zh: "正在生成 Gmsh 网格", en: "Generating the Gmsh mesh" }, lang);
  if (activityCode === "mesh_convert_openfoam") return say({ zh: "Gmsh 网格已生成，正在转换为 OpenFOAM polyMesh", en: "Gmsh mesh generated. Converting to OpenFOAM polyMesh" }, lang);
  if (activityCode === "mesh_check_openfoam") return say({ zh: "正在用 checkMesh 检查网格拓扑与几何", en: "Checking mesh topology and geometry with checkMesh" }, lang);
  if (activityCode !== "mesh_review") return undefined;
  if (status === "pass") return say({ zh: "网格已通过交付检查", en: "Mesh passed the delivery checks" }, lang);
  if (status !== "retrying" && status !== "blocked") return undefined;
  const check = checkStatus === "pass"
    ? say({ zh: "checkMesh 已通过", en: "checkMesh passed" }, lang)
    : checkStatus === "fail" ? say({ zh: "checkMesh 未通过", en: "checkMesh failed" }, lang) : undefined;
  const lowCellCount = typeof actualCells === "number" && typeof minimumCells === "number" && actualCells < minimumCells;
  const finding = lowCellCount ? say({ zh: "实际 {actual} 个单元，低于下限 {minimum}", en: "{actual} cells, below the minimum of {minimum}" }, lang, {
    actual: new Intl.NumberFormat(lang).format(actualCells),
    minimum: new Intl.NumberFormat(lang).format(minimumCells),
  }) : undefined;
  const action = status === "retrying"
    ? say({ zh: "正在调整参数并重试", en: "Adjusting parameters and retrying" }, lang)
    : say({ zh: "网格未满足交付要求，自动修复已停止", en: "Mesh failed the delivery checks and automatic repair stopped" }, lang);
  return [check, finding, action].filter(Boolean).join(" · ");
}
