"use client";

import { useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronRight,
  Compass,
  Crosshair,
  CornerDownRight,
  FileText,
  GitBranch,
  Loader2,
  PauseCircle,
  Sparkles,
} from "lucide-react";
import { ToolGroup } from "@/features/chat/components/CanonicalRunActivity";
import { useLanguage, useT } from "@/shared/i18n";
import { say } from "../../../shared/i18n/language";
import { RichText } from "../../chat/components/RichText";
import { nodeDisplayName } from "../lib/display-names";
import { matchesMapTarget, type MapTarget } from "../lib/research-map";
import { ResearchMap } from "./ResearchMap";
import type {
  FlowDecisionItem,
  FlowStepItem,
  FlowStepStatus,
  ResearchFlowModel,
} from "../lib/research-flow";

export type FlowFilterMode = "all" | "pivots" | "active" | MapTarget;

function stepStatusLabel(status: FlowStepStatus, reviewingNow: boolean | undefined, lang: "zh" | "en"): string {
  if (reviewingNow) return say({ zh: "审稿中", en: "Reviewing" }, lang);
  switch (status) {
    case "running":
      return say({ zh: "进行中", en: "Running" }, lang);
    case "completed":
      return say({ zh: "已完成", en: "Done" }, lang);
    case "blocked":
      return say({ zh: "受阻", en: "Blocked" }, lang);
    case "failed":
      return say({ zh: "失败", en: "Failed" }, lang);
    case "incomplete":
      return say({ zh: "未完结", en: "Incomplete" }, lang);
    case "interrupted":
      return say({ zh: "已中断", en: "Interrupted" }, lang);
    case "cancelled":
      return say({ zh: "已取消", en: "Cancelled" }, lang);
  }
}

function StepNodeCard({
  item,
  showRound,
  caller,
  onSelectService,
  trace,
  expanded,
  onToggleExpand,
  onOpenFile,
  onJumpToId,
}: {
  item: FlowStepItem;
  showRound: boolean;
  caller?: FlowStepItem;
  onSelectService: (target: MapTarget) => void;
  trace: boolean;
  expanded: boolean;
  onToggleExpand: () => void;
  onOpenFile?: (path: string) => void;
  onJumpToId?: (id: string) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const [findingExpanded, setFindingExpanded] = useState(false);
  const longFinding = (item.outcome?.length ?? 0) > 360;
  const title = nodeDisplayName(item.nodeType, lang);
  const started = item.at ? new Date(item.at) : null;
  const isLive = item.status === "running" || Boolean(item.reviewingNow);
  const statusTone = isLive
    ? "is-live"
    : item.hasIssue
      ? (item.status === "failed" || item.review?.tone === "block" ? "is-danger" : "is-warn")
      : item.status === "interrupted" || item.status === "cancelled"
        ? "is-muted"
        : "is-done";

  return (
    <article
      className={`rf-node rf-node-step ${statusTone}`}
      data-flow-id={item.id}
      data-map-node={item.nodeType}
      data-step-id={item.stepId}
    >
      <div className="rf-gutter" aria-hidden="true">
        <span className={`rf-marker rf-marker-step ${statusTone}`}>
          {isLive ? (
            <span className="rf-marker-pulse" />
          ) : item.hasIssue ? (
            <AlertTriangle size={10} />
          ) : item.status === "completed" ? (
            <Check size={12} strokeWidth={2.5} />
          ) : null}
        </span>
      </div>

      <div className="rf-body">
        {caller && (
          <button
            type="button"
            className="rf-caller-link"
            onClick={() => onJumpToId?.(caller.stepId)}
          >
            <CornerDownRight size={12} />
            {t({zh: "由{node}第 {n} 轮调用", en: "Called by {node}, round {n}"},
              {node: nodeDisplayName(caller.nodeType, lang), n: caller.round})}
          </button>
        )}
        {item.reworkLabel && (
          <button
            type="button"
            className="rf-rework-tag"
            onClick={() => item.reworkOfStepId && onJumpToId?.(item.reworkOfStepId)}
          >
            <CornerDownRight size={11} />
            <span>{item.reworkLabel}</span>
          </button>
        )}

        <div className={`rf-card ${isLive ? "is-live-card" : ""}`}>
          <div className="rf-card-head">
            <div className="rf-card-title-group">
              <strong className="rf-card-title">{title}</strong>
              {showRound && (
                <span className="rf-round-pill">
                  {t({ zh: "第 {n} 轮", en: "Round {n}" }, { n: item.round })}
                </span>
              )}
            </div>
            <div className="rf-card-badges">
              {started && Number.isFinite(started.getTime()) && (
                <time dateTime={started.toISOString()} title={started.toLocaleString(lang === "zh" ? "zh-CN" : "en-US")}>
                  {started.toLocaleTimeString(lang === "zh" ? "zh-CN" : "en-US", { hourCycle: "h23", hour: "2-digit", minute: "2-digit" })}
                </time>
              )}
              {item.review && item.review.tone === "pass" && (
                <span className="rf-pill is-pass">{item.review.verdictLabel}</span>
              )}
              <span className={`rf-pill ${statusTone}`}>
                {isLive && <Loader2 size={10} className="spin" />}
                {stepStatusLabel(item.status, item.reviewingNow, lang)}
              </span>
            </div>
          </div>

          {item.intent && (
            <p className="rf-line rf-line-intent">
              <span className="rf-line-label">{t({ zh: "目标", en: "Goal" })}</span>
              <span>{item.intent}</span>
            </p>
          )}

          {item.outcome && (
            <div className="rf-line rf-line-outcome">
              <span className="rf-line-label">{item.review?.incomplete
                ? t({zh: "阶段审读记录", en: "Reviewer observations"})
                : item.provisional ? t({zh: "暂定判断", en: "Provisional finding"}) : t({zh: "研究意见", en: "Finding"})}</span>
              <div className="rf-finding">
                <div className={longFinding && !findingExpanded ? "rf-finding-excerpt" : undefined}>
                  <RichText text={item.outcome} />
                </div>
                {longFinding && <button type="button" aria-expanded={findingExpanded} onClick={() => setFindingExpanded(!findingExpanded)}>
                  {findingExpanded ? t({zh: "收起全文", en: "Collapse"}) : t({zh: "阅读完整意见", en: "Read full finding"})}
                </button>}
              </div>
            </div>
          )}

          {item.changedFigureFiles && <p className="rf-line">{item.changedFigureFiles.length
            ? t({zh: "比上次预览变动的图文件：{files}", en: "Figure files changed since the previous preview: {files}"},
                {files: item.changedFigureFiles.join(", ")})
            : t({zh: "相较上次预览，编译所用图文件未变", en: "Compiled figure files unchanged since the previous preview"})}</p>}
          {item.reviewStatus && <p className="rf-line">{({
            submitted: t({zh: "已有同版独审意见", en: "Independent opinion on this version"}),
            partial_opinion: t({zh: "同版独审意见留有未核查范围", en: "Independent opinion with unchecked scope"}),
            observations_only: t({zh: "独审留下阶段记录，尚未提交最终意见", en: "Reviewer observations only"}),
            unverified: t({zh: "无法核实同版审读状态", en: "Review status unavailable"}),
            no_record: t({zh: "未查到同版独审意见", en: "No independent opinion on record for this version"}),
          } as Record<string, string>)[item.reviewStatus]}</p>}
          {onOpenFile && item.evidencePaths?.map(path => (
            <button key={path} className="rf-chip is-artifact" onClick={() => onOpenFile(path)}>
              <FileText size={11}/>{path}
            </button>
          ))}

          {item.hasIssue && (
            <div className={`rf-issue-box ${item.status === "failed" || item.review?.tone === "block" ? "is-danger" : ""}`}>
              <div className="rf-issue-row">
                <span className="rf-issue-tag">
                  {item.review && item.review.tone !== "pass"
                    ? item.review.verdictLabel
                    : item.blocker
                      ? t({ zh: "遇到阻塞", en: "Blocker" })
                      : t({ zh: "发现问题", en: "Issue" })}
                </span>
                <p className="rf-issue-text">
                  {item.issueSummary ?? t({ zh: "当前步骤需要调整后再继续。", en: "This step needs adjustment before continuing." })}
                </p>
              </div>

              {item.review && item.review.tone !== "pass" && item.review.topConcerns.length > 0 && (
                <ul className="rf-concerns">
                  {item.review.topConcerns.slice(0, 2).map((c, idx) => (
                    <li key={idx}>
                      <span className={`rf-sev is-${c.severity}`}>{c.severity}</span>
                      <span>{c.title}</span>
                    </li>
                  ))}
                </ul>
              )}

              {item.blocker?.requestedAction && !item.adjustmentSummary && (
                <p className="rf-issue-hint">
                  {t({ zh: "建议处理：", en: "Suggested: " })}
                  {item.blocker.requestedAction}
                </p>
              )}

              {item.adjustmentSummary && (
                <div className="rf-adjust-row">
                  <span className="rf-adjust-tag">
                    <ArrowRight size={10} />
                    {t({ zh: "已调整", en: "Adjusted" })}
                  </span>
                  {item.adjustmentTargetId && onJumpToId ? (
                    <button
                      type="button"
                      className="rf-adjust-link"
                      onClick={() => onJumpToId(item.adjustmentTargetId!)}
                    >
                      {item.adjustmentSummary}
                    </button>
                  ) : (
                    <span className="rf-adjust-text">{item.adjustmentSummary}</span>
                  )}
                </div>
              )}
            </div>
          )}

          {(item.artifacts.length > 0 || item.services.length > 0 || item.actionCount > 0) && (
            <div className="rf-card-foot">
              <div className="rf-chips">
                {item.artifacts.map((art) => (
                  art.path && onOpenFile ? (
                    <button
                      key={art.id}
                      type="button"
                      className="rf-chip is-artifact"
                      onClick={() => onOpenFile(art.path!)}
                      title={art.path}
                    >
                      <FileText size={11} />
                      <span>{art.name}</span>
                      {art.version && art.version > 1 && <em>v{art.version}</em>}
                    </button>
                  ) : (
                    <span key={art.id} className="rf-chip is-artifact is-static">
                      <FileText size={11} />
                      <span>{art.name}</span>
                    </span>
                  )
                ))}
                {item.services.map((svc) => (
                  <button
                    type="button"
                    onClick={() => onSelectService({
                      callerType: item.nodeType, callerStepId: item.stepId, nodeType: svc.nodeType,
                    })}
                    key={svc.nodeType}
                    className={`rf-chip is-service ${svc.running ? "is-running" : ""}`}
                  >
                    <span>{nodeDisplayName(svc.nodeType, lang)}</span>
                    {svc.count > 1 ? ` ×${svc.count}` : ""}
                  </button>
                ))}
              </div>

              {item.actionCount > 0 && (
                <button
                  type="button"
                  className={`rf-detail-btn ${expanded ? "is-open" : ""}`}
                  onClick={onToggleExpand}
                  aria-expanded={expanded}
                >
                  <span>
                    {expanded
                      ? t({ zh: "收起过程", en: "Hide trace" })
                      : t({ zh: "过程 · {n} 个操作", en: "Trace · {n} actions" }, { n: item.actionCount })}
                  </span>
                  <ChevronRight size={11} className={expanded ? "is-rotated" : ""} />
                </button>
              )}
            </div>
          )}

          {expanded && (
            <div className="rf-expanded-trace">
              <ToolGroup
                step={item.step}
                trace={trace}
                narration={item.activity.narration}
                workspaceChanges={item.activity.workspaceChanges}
                defaultOpen={true}
              />
            </div>
          )}
        </div>
      </div>
    </article>
  );
}

function DecisionNodeCard({ item }: { item: FlowDecisionItem }) {
  const t = useT();
  const isPending = item.status === "pending";
  const showChoice = !isPending && item.source === "human_decision" && Boolean(item.chosenLabel);
  const toneClass = isPending
    ? "is-pending"
    : item.isAdjustment
      ? "is-pivot"
      : item.verdictTone === "success"
        ? "is-pass"
        : "is-decision";

  return (
    <article className={`rf-node rf-node-decision ${toneClass}`} data-flow-id={item.id}>
      <div className="rf-gutter" aria-hidden="true">
        <span className={`rf-marker rf-marker-diamond ${toneClass}`} />
      </div>

      <div className="rf-body">
        <div className={`rf-decision-card ${toneClass}`}>
          <div className="rf-card-head">
            <div className="rf-card-title-group">
              {item.source === "user_interject" ? (
                <GitBranch size={12} className="rf-decision-ico" />
              ) : item.source === "research_state_verdict" ? (
                <Compass size={12} className="rf-decision-ico" />
              ) : (
                <Sparkles size={12} className="rf-decision-ico" />
              )}
              <strong className="rf-decision-title">{item.title}</strong>
            </div>
            <span className={`rf-pill ${toneClass}`}>
              {isPending
                ? t({ zh: "等你拍板", en: "Needs decision" })
                : !showChoice && item.chosenLabel ? item.chosenLabel : t({ zh: "已确认", en: "Decided" })}
            </span>
          </div>

          <p className="rf-decision-question">{item.question}</p>

          {showChoice && (
            <div className="rf-decision-outcome">
              <span className="rf-decision-choice-label">{t({ zh: "决定", en: "Choice" })}</span>
              <strong>{item.chosenLabel}</strong>
              {item.followedRecommendation === true && (
                <span className="rf-micro-tag">{t({ zh: "采纳推荐", en: "Recommended" })}</span>
              )}
              {item.followedRecommendation === false && (
                <span className="rf-micro-tag is-custom">{t({ zh: "自定方向", en: "Custom" })}</span>
              )}
            </div>
          )}

          {item.hypothesisChanges && item.hypothesisChanges.length > 0 && (
            <div className="rf-hyp-deltas">
              {item.hypothesisChanges.map((delta) => (
                <span key={delta.id} className={`rf-hyp-delta is-${delta.to}`}>
                  <code>{delta.id}</code>
                  <ArrowRight size={9} />
                  <span>{delta.toLabel}</span>
                </span>
              ))}
            </div>
          )}

          {item.rationale && (
            <p className="rf-decision-rationale">{item.rationale}</p>
          )}
        </div>
      </div>
    </article>
  );
}

export function ResearchFlowView({
  model,
  filter,
  onFilter,
  loading,
  trace,
  expandedStepIds,
  onToggleStepExpand,
  onOpenFile,
  onJumpToId,
}: {
  model: ResearchFlowModel;
  filter: FlowFilterMode;
  onFilter: (filter: FlowFilterMode) => void;
  loading: boolean;
  trace: boolean;
  expandedStepIds: ReadonlySet<string>;
  onToggleStepExpand: (stepId: string) => void;
  onOpenFile?: (path: string) => void;
  onJumpToId?: (id: string) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const [hypOpen, setHypOpen] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  const selected = typeof filter === "object" ? filter : null;
  const setFilter = (next: FlowFilterMode) => {
    onFilter(next);
    scrollRef.current?.scrollTo({top: 0});
  };

  const byId = useMemo(() => new Map(model.calls.map(c => [c.stepId, c])), [model.calls]);
  const selectedCaller = selected?.callerStepId ? byId.get(selected.callerStepId) : undefined;
  const maxRoundByType = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of model.calls) map.set(item.nodeType, item.round);
    return map;
  }, [model.calls]);

  const visibleItems = useMemo(() => {
    if (typeof filter === "object") {
      return model.calls.filter(item => matchesMapTarget(item, filter)).reverse();
    }
    if (filter === "pivots") {
      return model.items.filter(
        (item) => (item.kind === "decision") || (item.kind === "step" && item.hasIssue),
      );
    }
    if (filter === "active") {
      return [
        ...model.calls.filter(item => item.status === "running" || item.reviewingNow),
        ...model.items.filter(item => item.kind === "decision" && item.status === "pending"),
      ].sort((a, b) => a.sequence - b.sequence);
    }
    return model.items;
  }, [model.items, model.calls, filter]);

  const { liveFocus, stages, hypothesisSummary, counts } = model;

  return (
    <div className="rf-root">
      {/* ── 1. 顶部固定：现状 + 阶段进度 + 假说摘要 + 筛选 ── */}
      <div className="rf-pinned">
        <div className={`rf-focus is-${liveFocus.status}`}>
          <div className="rf-focus-head">
            <span className={`rf-focus-dot is-${liveFocus.status}`} aria-hidden="true">
              {liveFocus.status === "parked" && <PauseCircle size={11} />}
            </span>
            <strong className="rf-focus-title">{liveFocus.headline}</strong>
            {liveFocus.activeStepId && onJumpToId && (
              <button
                type="button"
                className="rf-focus-jump"
                onClick={() => onJumpToId(liveFocus.activeStepId!)}
              >
                <Crosshair size={13} aria-hidden />
                {t({ zh: "定位", en: "Locate" })}
              </button>
            )}
          </div>
          <p className="rf-focus-detail">{liveFocus.detail}</p>
        </div>

        {/* 4 阶段里程碑轨道 */}
        <ol className="rf-stages" aria-label={t({ zh: "研究阶段", en: "Research stages" })}>
          {stages.map((stage) => (
            <li key={stage.key} className={`rf-stage is-${stage.status}`}>
              {stage.status === "done" ? (
                <span className="rf-stage-check" aria-hidden="true"><Check size={9} strokeWidth={2.8} /></span>
              ) : (
                <span className="rf-stage-dot" aria-hidden="true" />
              )}
              <span className="rf-stage-label">{stage.label}</span>
              {stage.visitCount > 1 && <span className="rf-stage-count">×{stage.visitCount}</span>}
            </li>
          ))}
        </ol>

        <ResearchMap model={model.map} selected={selected} onSelect={target => setFilter(target ?? "all")} />

        {/* 内联研究状态 / 假说总览条（有 research_state 时出现，免切 Tab） */}
        {hypothesisSummary && (
          <div className="rf-hyp-wrap">
            <button
              type="button"
              className="rf-hyp-toggle"
              onClick={() => setHypOpen((v) => !v)}
              aria-expanded={hypOpen}
            >
              <span className={`rf-verdict-dot is-${hypothesisSummary.verdictTone}`} />
              <span className="rf-hyp-summary-text">
                <strong>{hypothesisSummary.verdictLabel}</strong>
                <span className="rf-hyp-meta">
                  v{hypothesisSummary.version}
                  {hypothesisSummary.total > 0 && (
                    <>
                      {" · "}
                      {t(
                        { zh: "假说 {done}/{total} 已判定", en: "{done}/{total} hypotheses resolved" },
                        { done: hypothesisSummary.resolved, total: hypothesisSummary.total },
                      )}
                    </>
                  )}
                </span>
              </span>
              <ChevronDown size={12} className={hypOpen ? "is-open" : ""} />
            </button>

            {hypOpen && (
              <div className="rf-hyp-body">
                {hypothesisSummary.changeReason && (
                  <p className="rf-hyp-reason">{hypothesisSummary.changeReason}</p>
                )}
                {hypothesisSummary.hypotheses.length > 0 && (
                  <div className="rf-hyp-list">
                    {hypothesisSummary.hypotheses.map((h) => (
                      <div key={h.id} className="rf-hyp-row">
                        <code>{h.id}</code>
                        <span className={`rf-hyp-status is-${h.status}`}>{h.statusLabel}</span>
                        {h.note && <span className="rf-hyp-note">{h.note}</span>}
                      </div>
                    ))}
                  </div>
                )}
                {hypothesisSummary.nextSteps.length > 0 && (
                  <p className="rf-hyp-next">
                    <strong>{t({ zh: "下一步：", en: "Next: " })}</strong>
                    {hypothesisSummary.nextSteps[0]}
                  </p>
                )}
              </div>
            )}
          </div>
        )}
      </div>
      {selected ? (
        <div className="rf-map-filter">
          <button type="button" onClick={() => setFilter("all")}>
            <ArrowLeft size={13} />
            {t({zh: "完整流程", en: "Full flow"})}
          </button>
          <strong>
            {selected.callerType !== undefined && (
              <>{selected.callerType === null ? t({zh: "来源未知", en: "Unknown caller"})
                : nodeDisplayName(selected.callerType, lang)}
                {selectedCaller && t({zh: " 第 {n} 轮", en: " round {n}"}, {n: selectedCaller.round})} → </>
            )}
            {nodeDisplayName(selected.nodeType, lang)}
          </strong>
          <span>×{visibleItems.length}</span>
        </div>
      ) : (
        <div className="rf-filters" role="tablist" aria-label={t({ zh: "流程视图筛选", en: "Flow filter" })}>
          <button
            type="button"
            role="tab"
            aria-selected={filter === "all"}
            className={filter === "all" ? "is-active" : ""}
            onClick={() => setFilter("all")}
          >
            {t({ zh: "完整流程", en: "Full flow" })}
            {model.items.length > 0 && <span>{model.items.length}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={filter === "pivots"}
            className={filter === "pivots" ? "is-active" : ""}
            onClick={() => setFilter("pivots")}
          >
            {t({ zh: "决策与调整", en: "Decisions & pivots" })}
            {(counts.decisions + counts.issuesAndAdjustments) > 0 && (
              <span>{model.items.filter((i) => i.kind === "decision" || (i.kind === "step" && i.hasIssue)).length}</span>
            )}
          </button>
          {counts.activeSteps > 0 && (
            <button
              type="button"
              role="tab"
              aria-selected={filter === "active"}
              className={filter === "active" ? "is-active" : ""}
              onClick={() => setFilter("active")}
            >
              {t({ zh: "进行中", en: "Active" })}
              <span className="is-live-count">{counts.activeSteps}</span>
            </button>
          )}
        </div>
      )}

      {/* ── 2. 主体画布：竖向因果研究流程图 ── */}
      <div className="rf-scroll" ref={scrollRef}>
        {loading && model.items.length === 0 ? (
          <p className="rf-empty">{t({ zh: "正在加载研究脉络…", en: "Loading research flow…" })}</p>
        ) : visibleItems.length === 0 ? (
          <div className="rf-empty-box">
            <p className="rf-empty">
              {filter === "pivots"
                ? t({ zh: "目前还没有记录到关键决策或问题调整。", en: "No decisions or adjustments recorded yet." })
                : filter === "active"
                  ? t({ zh: "当前没有进行中的步骤。", en: "No active steps right now." })
                  : t({ zh: "还没有运行过的研究步骤。发起研究后，这里会按因果顺序呈现完整流程、决策与调整。", en: "No research steps yet. Once started, the full causal flow, decisions, and adjustments will appear here." })}
            </p>
          </div>
        ) : (
          <div className="rf-timeline">
            {visibleItems.map((item) =>
              item.kind === "step" ? (
                <StepNodeCard
                  key={item.id}
                  item={item}
                  onSelectService={setFilter}
                  caller={(selected || filter === "active") && item.callerStepId ? byId.get(item.callerStepId) : undefined}
                  showRound={(maxRoundByType.get(item.nodeType) ?? 1) > 1}
                  trace={trace}
                  expanded={expandedStepIds.has(item.stepId)}
                  onToggleExpand={() => onToggleStepExpand(item.stepId)}
                  onOpenFile={onOpenFile}
                  onJumpToId={onJumpToId}
                />
              ) : (
                <DecisionNodeCard key={item.id} item={item} />
              ),
            )}
          </div>
        )}
      </div>
    </div>
  );
}
