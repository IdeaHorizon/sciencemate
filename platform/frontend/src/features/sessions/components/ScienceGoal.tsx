"use client";

import { useId, useRef, useState } from "react";
import { Loader2 } from "lucide-react";
import { useT } from "@/shared/i18n";
import type { ScienceGoalControls } from "../hooks/useScienceGoal";
import { SCIENCE_LABEL, dragDestination, toggleScienceGoal } from "../lib/science-goal";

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
  const hint = t({
    zh: "仅对本会话生效。持续核验证据，改进研究方案和论文。",
    en: "Check evidence and refine the research plan and paper in this session.",
  });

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
    </div>
  );
}
