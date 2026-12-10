"use client";

import { useState } from "react";
import { useT, useLanguage } from "@/shared/i18n";
import { budgetEndTime, formatBudgetTime, parseTimeBudget, type BudgetMode, type ResearchTimeBudget } from "../lib/research-time-budget";

function localInput(date: Date) {
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

export function ResearchTimeBudgetEditor({ value, onSave }: {
  value: ResearchTimeBudget | null;
  onSave: (value: ResearchTimeBudget | null) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const deadline = value && "deadline_at" in value ? value.deadline_at : null;
  const duration = value && "duration_minutes" in value ? value.duration_minutes : null;
  const [mode, setMode] = useState<BudgetMode>(deadline ? "deadline" : "duration");
  const [minutes, setMinutes] = useState(String(duration ?? ""));
  const [local, setLocal] = useState(deadline ? localInput(new Date(deadline)) : "");
  const now = Date.now();
  const budget = parseTimeBudget(mode, mode === "duration" ? minutes : local, now);
  return <div className="research-time-budget">
    <select aria-label={t({ zh: "设置本次研究时限", en: "Set this task’s time limit" })}
      value={mode} onChange={(event) => setMode(event.target.value as BudgetMode)}>
      <option value="duration">{t({ zh: "从发送时起", en: "Duration from send" })}</option>
      <option value="deadline">{t({ zh: "指定截止时间", en: "Specific deadline" })}</option>
    </select>
    {mode === "duration" ? <label>
      {t({ zh: "分钟", en: "Minutes" })}
      <input type="number" min="1" step="1" value={minutes} onChange={(e) => setMinutes(e.target.value)} />
    </label> : <label>
      {t({ zh: "本地日期和时间", en: "Local date and time" })}
      <input type="datetime-local" value={local} onChange={(e) => setLocal(e.target.value)} />
    </label>}
    {budget && <p className="composer-popover-foot">{t({
      zh: "现在发送，预计截止于 {time}", en: "If sent now, the deadline is {time}",
    }, { time: formatBudgetTime(budgetEndTime(budget, now), lang) })}</p>}
    <div className="research-time-budget-actions">
      {value && <button type="button" onClick={() => onSave(null)}>{t({ zh: "移除时限", en: "Remove limit" })}</button>}
      <button type="button" disabled={!budget} onClick={() => budget && onSave(budget)}>{t({ zh: "应用", en: "Apply" })}</button>
    </div>
  </div>;
}
