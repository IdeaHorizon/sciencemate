import type { Phrase } from "../shared/i18n/language";

export const OPERATION_MODES = ["assisted", "autonomous", "unattended"] as const;
export type OperationMode = typeof OPERATION_MODES[number];
export const DEFAULT_OPERATION_MODE: OperationMode = "autonomous";

export const APPROVAL_MODE_LABEL: Phrase = { zh: "审批模式", en: "Approval mode" };
export const MODE_LABEL: Record<OperationMode, Phrase> = {
  assisted: { zh: "协作", en: "Assisted" },
  autonomous: { zh: "自主", en: "Autonomous" },
  unattended: { zh: "无人值守", en: "Unattended" },
};
export const MODE_HINT: Record<OperationMode, Phrase> = {
  assisted: {
    zh: "关键研究决策和新增授权由你确认，常规工作自动推进。",
    en: "You confirm key research decisions and new permissions. Routine work continues automatically.",
  },
  autonomous: {
    zh: "系统独立复核常规决策，需要额外权限或无法判断时再问你。",
    en: "Routine decisions get independent review. You’re asked about unclear choices or new permissions.",
  },
  unattended: {
    zh: "不等待人工确认。超出授权时尝试其他方案，无法继续时说明原因。",
    en: "Works without waiting for you. Tries alternatives within existing permissions and reports blockers.",
  },
};

type Config = Record<string, unknown> | null | undefined;

function riskClasses(config: Config): string[] {
  const classes = config?.autonomous_authorized_risk_classes;
  return Array.isArray(classes) ? classes.filter((value): value is string => typeof value === "string") : [];
}

export function projectApproval(config: Config) {
  const stored = OPERATION_MODES.find(value => value === config?.operation_mode) ?? null;
  // Older projects stored Continuous as Autonomous with explicit wildcard pre-approval.
  const wildcard = (stored === "autonomous" || stored === "unattended")
    && riskClasses(config).some(value => value.trim() === "*");
  return { mode: wildcard ? "unattended" as const : stored, wildcard };
}
