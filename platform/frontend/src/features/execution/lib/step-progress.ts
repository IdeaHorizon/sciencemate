import { say, type Language } from "../../../shared/i18n/language.ts";
import type { ExecutionEvent } from "./execution-event.ts";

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
