"use client";

import { Archive } from "lucide-react";
import { useEffect, useState } from "react";
import { create } from "zustand";
import { useLanguage, useT } from "@/shared/i18n";
import type { DiagnosticsScope } from "../lib/diagnostics";
import { completionEstimate, elapsedLabel, type ExportProgress } from "../lib/diagnostics-stream";
import styles from "./DiagnosticsProgress.module.css";

type Task = {
  id: number;
  session: string;
  scope: DiagnosticsScope;
  start: number;
  sampled: number;
  phaseStart: number;
  progress: ExportProgress;
  cancel: () => void;
};

// Owned by the operation rather than the menu. Closing a menu or navigating
// to a different session must not lose the button for an in-flight export.
const useExports = create<{ tasks: Task[] }>(() => ({ tasks: [] }));
let sequence = 0;

export function beginDiagnostics(scope: DiagnosticsScope, sessionId: string) {
  const id = ++sequence;
  const controller = new AbortController();
  const start = Date.now();
  const task: Task = {
    id, scope, session: sessionId.slice(0, 8), start, phaseStart: start, sampled: start,
    progress: { stage: "preparing", percent: 0 }, cancel: () => controller.abort(),
  };
  useExports.setState(({ tasks }) => ({ tasks: [...tasks, task] }));
  return {
    signal: controller.signal,
    update(progress: ExportProgress) {
      const sampled = Date.now();
      useExports.setState(({ tasks }) => ({
        tasks: tasks.map(item => {
          if (item.id !== id) return item;
          const previous = item.progress;
          const transfer = progress.stage === "downloading";
          if (previous.stage === progress.stage && !transfer && previous.stage !== "downloading"
              && progress.percent === previous.percent) return item; // Keepalive, not new work.
          const entered = (transfer && previous.stage !== "downloading")
            || (previous.stage === "preparing" && progress.stage !== "preparing");
          return { ...item, progress, sampled, phaseStart: entered ? sampled : item.phaseStart };
        }),
      }));
    },
    close() {
      useExports.setState(({ tasks }) => ({ tasks: tasks.filter(item => item.id !== id) }));
    },
  };
}

const stages = {
  preparing: { zh: "正在准备", en: "Preparing" },
  scanning: { zh: "正在统计文件", en: "Checking files" },
  reading: { zh: "正在读取运行记录", en: "Reading run records" },
  redacting: { zh: "正在脱敏", en: "Removing secrets" },
  compressing: { zh: "正在压缩", en: "Compressing" },
  logs: { zh: "正在筛选日志", en: "Filtering logs" },
  finalizing: { zh: "正在生成清单", en: "Finalizing archive" },
  downloading: { zh: "正在下载", en: "Downloading" },
};

function Card({ task, multiple }: { task: Task; multiple: boolean }) {
  const t = useT();
  const lang = useLanguage();
  const [now, setNow] = useState(task.start);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const { progress, start, sampled, phaseStart } = task;
  const transfer = progress.stage === "downloading";
  const pending = progress.stage === "preparing" || progress.stage === "scanning";
  // Keep a single monotonic progress bar across the build and byte transfer.
  const percent = transfer ? 95 + 5 * progress.received / progress.total : progress.percent * 0.95;
  const finish = completionEstimate(progress, phaseStart, sampled);
  const clock = Math.max(now, sampled);
  const estimate = finish && finish > clock
    ? new Date(finish).toLocaleTimeString(lang === "zh" ? "zh-CN" : "en-GB", { hour12: false })
    : null;
  const title = task.scope === "summary" ? t({ zh: "诊断摘要", en: "Diagnostics summary" })
    : t({ zh: "诊断包", en: "Diagnostics archive" });

  return (
    <section className={`ui-toast ${styles.card}`} aria-label={title} aria-live="off">
      <div className={styles.row}>
        <span className={styles.heading}>
          <Archive size={16} aria-hidden="true" />{title}{multiple && " · " + task.session}
        </span>
        <button className={styles.cancel} type="button" onClick={task.cancel}>
          {t({ zh: "取消", en: "Cancel" })}
        </button>
      </div>
      <div className={styles.row}>
        <span>{t(stages[progress.stage])}</span>
        {!pending && <strong>{Math.floor(percent)}%</strong>}
      </div>
      <progress className={styles.bar} aria-label={title} max={100} value={pending ? undefined : percent} />
      <div className={`${styles.row} ${styles.times}`}>
        <span>{t({ zh: "已用时 {time}", en: "Elapsed {time}" }, { time: elapsedLabel((clock - start) / 1000) })}</span>
        {estimate && finish && <span>{t(
          { zh: "约剩 {time}", en: "~{time} left" },
          { time: elapsedLabel(Math.ceil((finish - clock) / 1000)) },
        )}</span>}
        <span>{estimate
          ? t({ zh: "预计 {time} 完成", en: "ETA {time}" }, { time: estimate })
          : t({ zh: "完成时间估算中…", en: "Estimating finish…" })}</span>
      </div>
    </section>
  );
}

export function DiagnosticsProgress() {
  const tasks = useExports(state => state.tasks);
  return tasks.map(task => <Card task={task} key={task.id} multiple={tasks.length > 1} />);
}
