"use client";

/**
 * 会话输入框上方的控制条。
 *
 * 改造前这里是三段截断的文字挤在一行：模型名、访问状态、以及一句很长的
 * "Research is still running. You can leave this page..."。信息密度看着不低，
 * 但**没有一样是能点的**，而且长句子把另外两段挤成了省略号——读者既看不全，
 * 也做不了任何事。
 *
 * 重做的原则：**这一行上的每一项都要么是能操作的控件，要么是一眼能读懂的
 * 状态**。凡是"看起来像开关、点了没反应"的都不要——那和平台里那些
 * "机制存在但没接到路径"的假开关是同一类错误，只不过发生在界面上。
 *
 * 所以每个 chip 背后都对应一个真实存在的后端能力：
 *   模式  → PATCH /projects/{id}/config     （operation_mode 真能改）
 *   模型  → PATCH …/sessions/{id}（model_backend_id，随时可换）
 *   执行位置 → PATCH /projects/{id}/config（execution_target：本机 / WSL 发行版；
 *            只在这台机器上真有第二个选项时才摆，见 RFC_WINDOWS_EXECUTION_TARGETS）
 *   分支  → session.gitBranch + 未发布改动数（Git 工作区是真相源）
 *   添加  → POST …/sessions/{id}/files（落进工作区 sources/，agent 直接读）
 *   上下文 → harness 每次 LLM 响应后自报的 `context.updated`（只读状态：占了多少、
 *            离自动压缩线多远；没有报告就不摆这个 chip）
 */

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { Bot, Check, Clock, GitBranch, Loader2, Package, Paperclip, Server, Zap } from "lucide-react";

import type { ScienceGoalControls } from "../hooks/useScienceGoal";
import { ScienceGoalProgress, ScienceGoalSwitch } from "./ScienceGoal";
import { ResearchTimeBudgetEditor } from "./ResearchTimeBudgetEditor";
import { formatBudgetTime, type ResearchTimeBudget } from "../lib/research-time-budget";
import { formatBytes } from "@/shared/format/numbers";
import { useSettingsModal } from "@/stores/settings-modal";
import { useT, useLanguage } from "@/shared/i18n";
import { APPROVAL_MODE_LABEL, MODE_HINT, MODE_LABEL, OPERATION_MODES, type OperationMode } from "@/lib/operation-mode";
import type { ContextWindowState } from "../lib/context-window";
import { contextWindowTone } from "../lib/context-window";
import { ContextWindowChipLabel, ContextWindowPanel, contextWindowChipTitle } from "./ContextWindowChip";

export type ComposerModelOption = {
  id: string;
  label: string;
  /** 模型名 + 地址那类一眼能认出"这是哪一路"的信息 */
  detail: string;
  ready: boolean;
};

export type ComposerTargetOption = {
  /** `local` / `wsl:<发行版>` —— 原样存进项目配置 */
  value: string;
  kind: "local" | "wsl" | "ssh";
  name: string;
};

export type ComposerRunState =
  | { kind: "idle" }
  | { kind: "running" }
  | { kind: "stopping" }
  | { kind: "answering" }
  | { kind: "readonly"; reason: string }
  | { kind: "unavailable"; reason: string };

/**
 * 状态徽标 —— **只在有话可说的时候出现**。
 *
 * 原来空闲时它显示「就绪」（wangd 2026-08-20：「那个就绪是啥意思啊？什么
 * 信息都没有啊？」）。确实没有：能不能打字，输入框自己就说明了；一个恒亮
 * 的"就绪"只是在控制条上占一格。
 *
 * 有信息的是另外几种：在跑（可以离开本页）、等你回答、只读、状态未知。
 */
function StateDot({ state }: { state: ComposerRunState }) {
  const t = useT();
  if (state.kind === "idle") return null;
  const label =
    state.kind === "running" ? t({ zh: "运行中", en: "Running" })
    : state.kind === "stopping" ? t({ zh: "正在停止", en: "Stopping" })
    : state.kind === "answering" ? t({ zh: "等你回答", en: "Needs your input" })
    : state.kind === "readonly" ? t({ zh: "只读", en: "Read only" })
    : t({ zh: "状态未知", en: "Status unknown" });
  const title =
    state.kind === "running" ? t({ zh: "会话在后台运行，离开本页不会中断。你也可以在下方继续发消息。", en: "This session keeps running in the background; leaving this page won't stop it. You can also send messages below." })
    : state.kind === "stopping" ? t({ zh: "正在停止", en: "Stopping" })
    : state.kind === "answering" ? t({ zh: "请回答上方的问题", en: "Please answer the question above" })
    : state.reason;
  return (
    <span className={`composer-chip composer-chip--state is-${state.kind}`} title={title}>
      <i aria-hidden />
      {label}
    </span>
  );
}

function Popover({
  open,
  onClose,
  children,
}: {
  open: boolean;
  onClose: () => void;
  children: React.ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (!ref.current?.parentElement?.contains(e.target as Node)) onClose();
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open, onClose]);
  if (!open) return null;
  return (
    <div className="composer-popover" ref={ref} role="dialog">
      {children}
    </div>
  );
}

export function SessionComposerBar({
  science,
  mode,
  wildcard,
  onModeChange,
  modeBusy,
  canChangeMode,
  modelLabel,
  modelId,
  models = [],
  modelSyncState = null,
  modelListError = false,
  onRefreshModels,
  onModelChange,
  modelBusy,
  onUseModelAsProjectDefault,
  branch,
  unpublishedCount,
  onOpenChanges,
  onOpenOutputs,
  outputsOpen = false,
  onAddFiles,
  addingFile,
  canAddFile,
  maxFileBytes,
  state,
  timeBudget = null,
  activeDeadline = null,
  onTimeBudgetChange,
  contextWindow = null,
  target = null,
  targets = [],
  onTargetChange,
  targetBusy,
}: {
  science: ScienceGoalControls | null;
  mode: OperationMode | null;
  wildcard: boolean;
  onModeChange: (next: OperationMode) => void;
  modeBusy?: boolean;
  canChangeMode: boolean;
  modelLabel: string | null;
  modelId?: string | null;
  models?: readonly ComposerModelOption[];
  modelSyncState?: string | null;
  modelListError?: boolean;
  onRefreshModels?: () => void;
  onModelChange?: (backendId: string) => void;
  modelBusy?: boolean;
  onUseModelAsProjectDefault?: () => void;
  branch: string | null;
  unpublishedCount: number;
  onOpenChanges?: () => void;
  onOpenOutputs?: () => void;
  outputsOpen?: boolean;
  onAddFiles?: (files: File[]) => void;
  addingFile?: boolean;
  canAddFile: boolean;
  /** 单份文件上限，由后端给（session.materialMaxBytes）。 */
  maxFileBytes?: number;
  state: ComposerRunState;
  /** 调度器上一次请求的窗口占用；null = 还没发过请求，chip 不画。 */
  contextWindow?: ContextWindowState | null;
  timeBudget?: ResearchTimeBudget | null;
  activeDeadline?: string | null;
  onTimeBudgetChange?: (value: ResearchTimeBudget | null) => void;
  /** 项目当前的执行位置（`local` / `wsl:<发行版>`）。 */
  target?: string | null;
  /** 这台机器上可选的执行位置。少于两个就不摆 chip —— 没得选的开关只是占地方。 */
  targets?: readonly ComposerTargetOption[];
  onTargetChange?: (value: string) => void;
  targetBusy?: boolean;
}) {
  const t = useT();
  const language = useLanguage();
  const [openMenu, setOpenMenu] = useState<"mode" | "model" | "target" | "context" | "time" | null>(null);
  const targetLabel = (option: { kind: string; name: string } | undefined) =>
    !option || option.kind === "local"
      ? t({ zh: "本机", en: "This computer" })
      : t({ zh: "WSL · {name}", en: "WSL · {name}" }, { name: option.name });
  const currentTarget = targets.find((option) => option.value === (target ?? "local"));
  const fileRef = useRef<HTMLInputElement>(null);

  return (
    <div className="composer-bar">
      {science && science.goal.status !== "off" && (
        <ScienceGoalProgress science={science} />
      )}
      {/* 模式 —— 真能改，改的是项目级配置，所以标注出来，别让人以为只影响本会话 */}
      <div className="composer-chip-wrap">
        <button
          type="button"
          className={`composer-chip composer-chip--mode${mode === "autonomous" || mode === "unattended" ? " is-on" : ""}`}
          onClick={() => setOpenMenu(openMenu === "mode" ? null : "mode")}
          aria-haspopup="dialog"
          aria-expanded={openMenu === "mode"}
          disabled={!science && !mode}
          title={mode ? t(MODE_HINT[mode]) : t({ zh: "正在加载…", en: "Loading…" })}
        >
          {modeBusy ? <Loader2 size={13} className="spin" /> : <Zap size={13} />}
          {mode ? t(MODE_LABEL[mode]) : "…"}
          {wildcard && <span className="composer-chip-badge">{t({ zh: "高风险已全授权", en: "All pre-approved" })}</span>}
        </button>
        <Popover open={openMenu === "mode"} onClose={() => setOpenMenu(null)}>
          <p className="composer-popover-title">{t(APPROVAL_MODE_LABEL)}</p>
          {OPERATION_MODES.map((value) => (
            <button
              key={value}
              type="button"
              className="composer-popover-item"
              disabled={!canChangeMode || modeBusy || !mode}
              aria-pressed={value === mode}
              onClick={() => {
                setOpenMenu(null);
                if (value !== mode) onModeChange(value);
              }}
            >
              <span>
                <strong>{t(MODE_LABEL[value])}</strong>
                <small>{t(MODE_HINT[value])}</small>
              </span>
              {value === mode && <Check size={14} />}
            </button>
          ))}
          {wildcard && (
            <div className="composer-grant-notice">
              {t({
                zh: "所有高风险操作均已预授权。切换模式或撤销后，仅保留单独授权的类别。",
                en: "All high-risk actions are pre-approved. Switching modes or revoking keeps only specific grants.",
              })}
              <button
                type="button"
                disabled={!canChangeMode || modeBusy}
                onClick={() => {
                  setOpenMenu(null);
                  onModeChange("unattended");
                }}
              >
                {t({ zh: "撤销统一预授权，保留无人值守", en: "Revoke blanket approval and stay unattended" })}
              </button>
            </div>
          )}
          <p className="composer-popover-foot">
            {canChangeMode
              ? t({ zh: "审批模式适用于项目中的所有会话。", en: "Approval mode applies to every session in this project." })
              : t({ zh: "项目审批模式仅可查看。", en: "Project approval mode is read-only." })}
          </p>
          {science && <ScienceGoalSwitch science={science} />}
        </Popover>
      </div>

      {/* 模型 —— 随时可换。归因靠每条 run 记下自己实际用的那个，不靠锁死会话 */}
      <div className="composer-chip-wrap">
        <button
          type="button"
          className="composer-chip"
          onClick={() => setOpenMenu(openMenu === "model" ? null : "model")}
          disabled={modelBusy}
          title={modelLabel ?? ""}
        >
          {modelBusy ? <Loader2 size={13} className="spin" /> : <Bot size={13} />}
          <span className="composer-chip-text">{modelLabel ?? t({ zh: "未指定模型", en: "No model specified" })}</span>
        </button>
        <Popover open={openMenu === "model"} onClose={() => setOpenMenu(null)}>
          <p className="composer-popover-title">{t({ zh: "本会话使用的模型", en: "Model used by this session" })}</p>
          {modelListError && (
            <p className="composer-popover-foot">
              {t({ zh: "暂时无法获取该项目所在环境的模型列表，请检查连接后重试。", en: "Could not load models from this project's runtime. Check the connection and retry." })}
            </p>
          )}
          {!modelListError && modelSyncState === "legacy_defaults_only" && (
            <p className="composer-popover-foot">
              {t({ zh: "远程后端版本较旧，仅同步了本机默认模型；更新远程后端即可切换全部本机模型。", en: "This remote runtime is older and only synced default desktop models. Update it to switch across all desktop models." })}
            </p>
          )}
          {!modelListError && modelSyncState === "requires_runtime_update" && (
            <p className="composer-popover-foot">
              {t({ zh: "远程后端尚不支持自动同步本机模型，请更新远程后端。", en: "This remote runtime does not support desktop model sync yet. Update the remote runtime." })}
            </p>
          )}
          {!modelListError && models.length === 0 && (
            <p className="composer-popover-foot">{t({ zh: "还没有可用的模型。", en: "No model is available yet." })}</p>
          )}
          {(modelListError || modelSyncState === "legacy_defaults_only" || modelSyncState === "requires_runtime_update") && onRefreshModels && (
            <button type="button" className="composer-popover-item" disabled={modelBusy} onClick={onRefreshModels}>
              {t({ zh: "重新同步模型列表", en: "Retry model sync" })}
            </button>
          )}
          {models.map((item) => (
            <button
              key={item.id}
              type="button"
              className="composer-popover-item"
              disabled={!item.ready}
              onClick={() => {
                setOpenMenu(null);
                if (item.id !== modelId) onModelChange?.(item.id);
              }}
            >
              <span>
                <strong>{item.label}</strong>
                <small>{item.ready ? item.detail : t({ zh: `${item.detail} · 不可用`, en: `${item.detail} · unavailable` })}</small>
              </span>
              {item.id === modelId && <Check size={14} />}
            </button>
          ))}
          {onUseModelAsProjectDefault && (
            <button type="button" className="composer-popover-item" disabled={modelBusy || !modelId}
              onClick={() => { setOpenMenu(null); onUseModelAsProjectDefault(); }}>
              {t({ zh: "将当前模型设为项目默认", en: "Use this model as the project default" })}
            </button>
          )}
          <p className="composer-popover-foot">{t({ zh: "切换从下一次模型请求生效。", en: "Switching applies from the next model request." })}</p>
          <Link
            className="composer-popover-link"
            href="/settings/models"
            onClick={(event) => {
              if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
                event.preventDefault();
                setOpenMenu(null);
                useSettingsModal.getState().openSettings("models");
              }
            }}
          >
            {t({ zh: "管理模型连接 →", en: "Manage model connections →" })}
          </Link>
        </Popover>
      </div>

      {/* 执行位置 —— 命令在本机跑还是在某个 WSL 发行版里跑。项目级设置，与模式一样标注出来。 */}
      {targets.length > 1 && onTargetChange && (
        <div className="composer-chip-wrap">
          <button
            type="button"
            className={`composer-chip${currentTarget && currentTarget.kind !== "local" ? " is-on" : ""}`}
            onClick={() => setOpenMenu(openMenu === "target" ? null : "target")}
            disabled={!canChangeMode || targetBusy}
            title={t({ zh: "模型命令在哪里跑", en: "Where the assistant's commands run" })}
          >
            {targetBusy ? <Loader2 size={13} className="spin" /> : <Server size={13} />}
            <span className="composer-chip-text">{targetLabel(currentTarget)}</span>
          </button>
          <Popover open={openMenu === "target"} onClose={() => setOpenMenu(null)}>
            <p className="composer-popover-title">{t({ zh: "命令在哪里跑", en: "Where commands run" })}</p>
            {targets.map((option) => (
              <button
                key={option.value}
                type="button"
                className="composer-popover-item"
                onClick={() => {
                  setOpenMenu(null);
                  if (option.value !== (target ?? "local")) onTargetChange(option.value);
                }}
              >
                <span>
                  <strong>{targetLabel(option)}</strong>
                  <small>{option.kind === "local"
                    ? t({ zh: "在这台 Windows 上跑", en: "Runs on this Windows computer" })
                    : t({ zh: "在这个 Linux 发行版里跑：用它自己的 bash、python3 和工具链", en: "Runs inside this Linux distro, with its own bash, python3 and toolchains" })}
                  </small>
                </span>
                {option.value === (target ?? "local") && <Check size={14} />}
              </button>
            ))}
            <p className="composer-popover-foot">{t({
              zh: "这是项目级设置，对之后的执行生效。WSL 发行版里需要装 bubblewrap（sudo apt install bubblewrap），没装时命令会如实报错，不会改在本机跑。",
              en: "This is a project-level setting and applies to later runs. A WSL distro needs bubblewrap installed (sudo apt install bubblewrap); without it commands fail with that reason instead of running on this computer.",
            })}
            </p>
          </Popover>
        </div>
      )}

      {activeDeadline && <span className="composer-chip" role="status">
        <Clock size={13} />
        {t({ zh: "截止于 {time}", en: "Due {time}" }, { time: formatBudgetTime(activeDeadline, language) })}
      </span>}
      {onTimeBudgetChange && <div className="composer-chip-wrap">
        <button type="button" className="composer-chip" aria-expanded={openMenu === "time"}
          onClick={() => setOpenMenu(openMenu === "time" ? null : "time")}
          title={t({ zh: "设置本次研究时限", en: "Set this task’s time limit" })}>
          <Clock size={13} />
          {timeBudget && "duration_minutes" in timeBudget
            ? t({ zh: "{n} 分钟", en: "{n} min" }, { n: timeBudget.duration_minutes })
            : timeBudget && "deadline_at" in timeBudget ? formatBudgetTime(timeBudget.deadline_at, language)
              : t({ zh: "时限", en: "Time limit" })}
        </button>
        <Popover open={openMenu === "time"} onClose={() => setOpenMenu(null)}>
          <ResearchTimeBudgetEditor value={timeBudget} onSave={(value) => {
            onTimeBudgetChange(value);
            setOpenMenu(null);
          }} />
        </Popover>
      </div>}

      {/* 上下文 —— 只读状态：占了多少、离自动压缩线多远。数是 harness 自报的，
          这里只画；没有报告（会话还没发过请求）就不摆。 */}
      {contextWindow && (
        <div className="composer-chip-wrap">
          <button
            type="button"
            className={`composer-chip composer-chip--context is-${contextWindowTone(contextWindow)}`}
            onClick={() => setOpenMenu(openMenu === "context" ? null : "context")}
            title={contextWindowChipTitle(contextWindow, t)}
            aria-label={contextWindowChipTitle(contextWindow, t)}
          >
            <ContextWindowChipLabel state={contextWindow} />
          </button>
          <Popover open={openMenu === "context"} onClose={() => setOpenMenu(null)}>
            <ContextWindowPanel state={contextWindow} />
          </Popover>
        </div>
      )}

      {/* 改动 —— 点开是这个会话的改动面板。分支名对读者没有意义，只留在 title 里。 */}
      {branch && (
        <button
          type="button"
          className="composer-chip"
          onClick={onOpenChanges}
          title={`${t({ zh: "会话分支", en: "Session branch" })} ${branch} · ${unpublishedCount
            ? t({ zh: "{count} 处改动未发布", en: "{count} unpublished change{s}" }, { count: unpublishedCount, s: unpublishedCount === 1 ? "" : "s" })
            : t({ zh: "没有未发布的改动", en: "No unpublished changes" })}`}
        >
          <GitBranch size={13} />
          <span className="composer-chip-text">{t({ zh: "改动", en: "Changes" })}</span>
          {unpublishedCount > 0 && <em className="composer-chip-badge">{unpublishedCount}</em>}
        </button>
      )}

      {onOpenOutputs && <button type="button" className={`composer-chip composer-chip--outputs${outputsOpen ? " is-on" : ""}`}
        aria-pressed={outputsOpen} onClick={() => { setOpenMenu(null); onOpenOutputs(); }}
        title={t({ zh: "查看已定稿产物和其他成果", en: "View finalized outputs and other results" })}>
        <Package size={13} />{t({ zh: "产物", en: "Outputs" })}
      </button>}

      {/* 添加文件 —— 平台唯一的上传入口 */}
      {canAddFile && onAddFiles && (
        <>
          <button
            type="button"
            className="composer-chip"
            onClick={() => fileRef.current?.click()}
            disabled={addingFile}
            title={
              maxFileBytes
                ? t({ zh: "上传文件到这个会话的工作区，助手可以直接读取（单个文件不超过 {limit}）", en: "Upload a file to this session's workspace for the assistant to read (up to {limit} per file)" }, { limit: formatBytes(maxFileBytes) })
                : t({ zh: "上传文件到这个会话的工作区，助手可以直接读取", en: "Upload a file to this session's workspace for the assistant to read" })
            }
          >
            {addingFile ? <Loader2 size={13} className="spin" /> : <Paperclip size={13} />}
            {addingFile ? t({ zh: "正在上传…", en: "Uploading…" }) : t({ zh: "添加文件", en: "Add a file" })}
          </button>
          <input
            ref={fileRef}
            type="file"
            multiple
            hidden
            onChange={(event) => {
              const files = Array.from(event.currentTarget.files ?? []);
              event.currentTarget.value = "";
              onAddFiles(files);
            }}
          />
        </>
      )}

      <StateDot state={state} />
    </div>
  );
}
