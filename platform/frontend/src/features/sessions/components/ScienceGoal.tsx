"use client";

import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChevronRight, FlaskConical, Loader2, X } from "lucide-react";
import { formatBytes } from "@/shared/format/numbers";
import { useLanguage, useT } from "@/shared/i18n";
import type { ScienceGoalControls } from "../hooks/useScienceGoal";
import { SCIENCE_DECISIONS, SCIENCE_LABEL, SCIENCE_STATUS, dragDestination, hasOpenGoal, toggleScienceGoal } from "../lib/science-goal";

type Props = { science: ScienceGoalControls };

export function ScienceGoalSwitch({ science }: Props) {
  const t = useT();
  const { goal, canManage, busy, update } = science;
  const hintId = useId();
  const track = useRef<HTMLSpanElement>(null);
  const pointer = useRef<{ id: number; start: number } | null>(null);
  const dragged = useRef(false);
  const [offset, setOffset] = useState<number | null>(null);
  const setEnabled = (next: boolean) => {
    const patch = toggleScienceGoal(goal, next);
    if (patch && canManage && !busy) update(patch);
  };
  const hint = goal.status === "running"
    ? t({ zh: "仅本会话。关闭后暂停新任务，已提交作业可能继续计费。", en: "This session only. Pausing stops new work. Submitted jobs may still incur costs." })
    : hasOpenGoal(goal)
      ? t({ zh: "仅本会话。打开后恢复原研究目标。", en: "Resume the current research goal in this session." })
      : t({ zh: "仅本会话。围绕研究目标持续迭代，争取达到顶刊投稿水平。", en: "Iterate toward a top-journal manuscript in this session only." });

  return (
    <div className="science-goal-switch">
      <button
        type="button" className="composer-popover-item"
        role="switch" aria-checked={goal.enabled} aria-label={t(SCIENCE_LABEL)} aria-describedby={hintId}
        disabled={!canManage} aria-disabled={!canManage || busy} aria-busy={busy}
        onPointerDown={(e) => {
          dragged.current = false;
          if (!e.isPrimary || e.button !== 0 || busy || !track.current?.contains(e.target as Node)) return;
          pointer.current = { id: e.pointerId, start: e.clientX };
          e.currentTarget.setPointerCapture(e.pointerId);
        }}
        onPointerMove={(e) => {
          if (pointer.current?.id === e.pointerId) setOffset(e.clientX - pointer.current.start);
        }}
        onPointerUp={(e) => {
          if (pointer.current?.id !== e.pointerId) return;
          const destination = dragDestination(e.clientX - pointer.current.start);
          pointer.current = null;
          setOffset(null);
          // Pointer capture also generates a click after a drag. Only consume that click.
          dragged.current = destination !== null;
          if (destination !== null) setEnabled(destination);
        }}
        onLostPointerCapture={() => { pointer.current = null; setOffset(null); }}
        onClick={(e) => {
          if (!dragged.current || e.detail === 0) setEnabled(!goal.enabled);
          dragged.current = false;
        }}
        onKeyDown={(e) => {
          if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
            e.preventDefault();
            setEnabled(e.key === "ArrowRight");
          }
        }}
      >
        <span>
          <strong>{t(SCIENCE_LABEL)} {busy && <Loader2 size={12} className="spin" />}</strong>
          <small id={hintId}>{canManage ? hint : t({ zh: "当前会话仅可查看。", en: "Read-only in this session." })}</small>
        </span>
        <span ref={track} aria-hidden="true" className="science-goal-track">
          <i style={offset === null ? undefined : { left: `clamp(3px, ${goal.enabled ? 19 : 3}px + ${offset}px, 19px)`, transition: "none" }} />
        </span>
      </button>
      {goal.status === "ready" && <p className="composer-popover-foot">{t(SCIENCE_STATUS.ready)}</p>}
    </div>
  );
}

export function ScienceGoalProgress({ science }: Props) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const { goal } = science;
  return (
    <>
      <button
        type="button" className="science-goal-progress" data-active={goal.enabled}
        aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(true)}
      >
        <FlaskConical size={14} aria-hidden />
        <strong>{t(SCIENCE_LABEL)}</strong>
        <span className="science-goal-status" aria-live="polite">{t(SCIENCE_STATUS[goal.status])}</span>
        <span className="science-goal-summary">{goal.enabled ? goal.nextStep : goal.reason}</span>
        <span>{t({ zh: "查看详情", en: "Details" })}</span><ChevronRight size={13} aria-hidden />
      </button>
      {open && createPortal(
        <ScienceGoalDrawer key={goal.goalId} science={science} onClose={() => setOpen(false)} />,
        document.body,
      )}
    </>
  );
}

function GoalActions({ science }: Props) {
  const t = useT();
  const { goal, update, busy } = science;
  const [draft, setDraft] = useState<{ action: "revise" | "end"; revision: number; text: string } | null>(null);
  const stale = draft && draft.revision !== goal.revision;
  const cancel = () => setDraft(null);
  const submit = () => {
    if (!draft || stale) return;
    const expectedRevision = draft.revision;
    update(draft.action === "end" ? { action: "end", expectedRevision }
      : { action: "revise", expectedRevision, goal: draft.text.trim() }, { onSuccess: cancel });
  };
  return (
    <div className="science-goal-actions">
      {draft ? <>
        {draft.action === "revise" ? (
          <label>
            {t({ zh: "追加目标修订", en: "Amend the goal" })}
            <textarea rows={4} maxLength={12000} value={draft.text}
              disabled={busy} onChange={(e) => setDraft({ ...draft, text: e.target.value })}
              placeholder={t({ zh: "补充研究问题、限制或需要复查的部分。原目标会保留。", en: "Add questions, constraints or checks. The original goal is preserved." })} />
          </label>
        ) : <p>{t({
          zh: "结束后保留研究记录，重新开启时需发送新目标。请核对在途作业是否已停止。",
          en: "Records are kept. Reopening starts a new goal. Check whether submitted jobs have stopped.",
        })}</p>}
        {stale && <p role="alert">{t({ zh: "目标已更新，请核对最新内容后重新操作。", en: "The goal changed. Review the latest version before trying again." })}</p>}
        <div>
          <button type="button" className="btn-secondary" disabled={busy} onClick={cancel}>{t({ zh: "取消", en: "Cancel" })}</button>
          <button type="button" className={draft.action === "end" ? "btn-danger" : "btn-primary"}
            disabled={busy || stale || (draft.action === "revise" && !draft.text.trim())} onClick={submit}>
            {draft.action === "end" ? t({ zh: "确认结束", en: "Confirm end" }) : t({ zh: "保存修订", en: "Save amendment" })}
          </button>
        </div>
      </> : (
        <div>
          <button type="button" className="btn-secondary" disabled={busy}
            onClick={() => update({ action: goal.enabled ? "pause" : "enable", expectedRevision: goal.revision })}>
            {goal.enabled ? t({ zh: "暂停", en: "Pause" }) : t({ zh: "恢复", en: "Resume" })}
          </button>
          <button type="button" className="btn-secondary" disabled={busy}
            onClick={() => setDraft({ action: "revise", revision: goal.revision, text: "" })}>
            {t({ zh: "修改目标", en: "Amend goal" })}
          </button>
          <button type="button" className="btn-secondary" disabled={busy}
            onClick={() => setDraft({ action: "end", revision: goal.revision, text: "" })}>
            {t({ zh: "结束目标", en: "End goal" })}
          </button>
        </div>
      )}
    </div>
  );
}

function ScienceGoalDrawer({ science, onClose }: Props & { onClose: () => void }) {
  const t = useT();
  const lang = useLanguage();
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useId();
  const { goal } = science;
  const date = (at: string) => Number.isFinite(Date.parse(at)) ? new Date(at).toLocaleString(lang) : "";
  const seconds = goal.remainingSeconds == null ? null : Math.max(0, Math.floor(goal.remainingSeconds));
  const proposal = t({ zh: "研究方案", en: "Proposal" });
  const plan = t({ zh: "研究计划", en: "Plan" });
  const reason = t({ zh: "判断依据", en: "Rationale" });
  const manuscript = t({ zh: "稿件版本", en: "Manuscript" });
  const gaps = t({ zh: "待解决问题", en: "Open questions" });
  const usage = goal.resourceUsage;
  const nextStep = t({ zh: "下一步", en: "Next step" });
  useEffect(() => {
    const panel = dialog.current;
    panel?.showModal();
    return () => panel?.close();
  }, []);
  const field = (label: string, text: string) =>
    text && <div><dt>{label}</dt><dd>{text}</dd></div>;
  return (
    <dialog ref={dialog} aria-labelledby={title} className="session-about-drawer science-goal-drawer" onCancel={onClose}>
      <header>
        <h2 id={title}><FlaskConical size={16} />{t(SCIENCE_LABEL)}</h2>
        <button type="button" aria-label={t({ zh: "关闭", en: "Close" })} onClick={onClose}><X size={15} /></button>
      </header>
      <div className="session-about-content">
        <p className="science-goal-meta">
          <strong>{t(SCIENCE_STATUS[goal.status])}</strong>
          {goal.round > 0 && <span>{t({ zh: "第 {round} 轮", en: "Round {round}" }, { round: goal.round })}</span>}
          {seconds != null && <span>{t({
            zh: "剩余 {minutes} 分 {seconds} 秒", en: "{minutes} min {seconds} sec remaining",
          }, { minutes: Math.floor(seconds / 60), seconds: seconds % 60 })}</span>}
        </p>
        {science.error && <p role="alert">{science.error}</p>}
        {goal.status === "ready" && <p>{t({
          zh: "在输入框中发送明确的研究问题、约束和期望贡献。简单任务照常完成，已有消息不会被当成新目标。",
          en: "Send a research question, constraints and intended contribution in the chat. Short tasks stay separate. Previous messages won’t start a goal.",
        })}</p>}
        {goal.goal && <>
          <h3>{t({ zh: "原始目标", en: "Original goal" })}</h3>
          <p>{goal.goal}</p>
        </>}
        {goal.amendments.map((amendment, index) => (
          <div key={index}>
            <h3>{t({ zh: "目标修订", en: "Amendment" })} · {date(amendment.at)}</h3>
            <p>{amendment.text}</p>
          </div>
        ))}
        {hasOpenGoal(goal) && <>
          <p>{t({ zh: "暂停后不再派发新任务，已提交的作业可能继续运行并产生费用。", en: "Pausing prevents new tasks. Submitted jobs may continue running and incur costs." })}</p>
          {science.canManage && <GoalActions science={science} />}
        </>}
        <dl>
          {field(nextStep, goal.nextStep)}
          {field(reason, goal.reason)}
          {field(gaps, goal.gaps.join("\n"))}
          {field(manuscript, goal.manuscriptId)}
          {field(`${proposal} · v${goal.proposalVersion}`, goal.proposal)}
          {field(`${plan} · v${goal.planVersion}`, goal.plan)}
        </dl>
        {usage && <>
          <h3>{t({ zh: "资源用量", en: "Resource usage" })}</h3>
          <p>{t({
            zh: "在途 {active} 项，已完成 {finished} 项。已用 {hours} 核时、{disk} 存储。",
            en: "{active} active jobs, {finished} completed. Used {hours} core-hours and {disk} storage.",
          }, {
            active: usage.activeJobs, finished: usage.completedJobs,
            hours: usage.usedCoreHours, disk: formatBytes(usage.usedDiskBytes),
          })}</p>
          <dl>
            {usage.limits.core_hours != null && field(t({ zh: "剩余核时", en: "Core-hours remaining" }),
              Math.max(0, usage.limits.core_hours - usage.usedCoreHours).toLocaleString(lang, { maximumFractionDigits: 6 }))}
            {usage.limits.disk_bytes != null && field(t({ zh: "剩余存储", en: "Storage remaining" }),
              formatBytes(Math.max(0, usage.limits.disk_bytes - usage.usedDiskBytes)))}
            {field(goal.status === "ended"
              ? t({ zh: "尚未确认停止的作业", en: "Jobs without a confirmed stop" })
              : t({ zh: "在途作业", en: "Active jobs" }), usage.activeJobKeys.join("\n"))}
          </dl>
        </>}
        {goal.history.length > 0 && <>
          <h3>{t({ zh: "迭代记录", en: "Research iterations" })}</h3>
          {[...goal.history].reverse().map((entry) => (
            <details key={`${entry.round}-${entry.at}`}>
              <summary>
                {t({ zh: "第 {round} 轮", en: "Round {round}" }, { round: entry.round })}
                {SCIENCE_DECISIONS[entry.decision] && ` · ${t(SCIENCE_DECISIONS[entry.decision])}`}
                {date(entry.at) && ` · ${date(entry.at)}`}
              </summary>
              <dl>
                {field(t({ zh: "证据", en: "Evidence" }), entry.evidence)}
                {field(reason, entry.reason)}
                {field(gaps, entry.gaps?.join("\n"))}
                {field(manuscript, entry.manuscriptId)}
                {field(t({ zh: "独立审稿记录", en: "Independent review" }), entry.reviewId)}
                {field(nextStep, entry.nextStep)}
                {field(`${proposal} · v${entry.proposalVersion}`, entry.proposal)}
                {field(`${plan} · v${entry.planVersion}`, entry.plan)}
              </dl>
            </details>
          ))}
        </>}
        {goal.updatedAt && <p>{t({ zh: "更新于 {date}", en: "Updated {date}" }, { date: date(goal.updatedAt) })}</p>}
      </div>
    </dialog>
  );
}
