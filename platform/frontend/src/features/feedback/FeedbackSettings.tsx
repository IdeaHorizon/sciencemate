"use client";

import { useState, useSyncExternalStore } from "react";
import { PRODUCT_NAME } from "@/shared/brand";
import { useT } from "@/shared/i18n";
import { saveBlobAs } from "@/shared/save-file";
import { DiagnosticsDownloads } from "./QuickDownload";
import { FeedbackButton } from "./FeedbackButton";
import { destination, disableMetrics, enableMetrics, metricsView, sendCounts, subscribe } from "./metrics";

export function FeedbackSettings({ version }: { version?: string | null }) {
  const t = useT();
  const view = useSyncExternalStore(subscribe, metricsView, () => undefined);
  const [failed, setFailed] = useState(false);
  const text = JSON.stringify(view?.snapshot, null, 2);
  return <section className="settings-compact-section feedback-stats">
    <div className="settings-compact-heading">
      <h2>{t({ zh: "问题反馈与故障统计", en: "Feedback and reliability" })}</h2>
      <FeedbackButton version={version} />
    </div>
    <DiagnosticsDownloads version={version} />
    <div className="settings-row-group">
      <label className="settings-row">
        <span>
          <strong>{t({ zh: "允许在本窗口统计故障", en: "Allow reliability counts in this window" })}</strong>
          <small>{t({
            zh: "统计功能、结果码和次数，附版本、系统、开始日期和随机编号。不记录账号、正文或文件。刷新、退出登录或关闭开关会清空本地计数。",
            en: "Counts operations by result code, with version, OS, start date and a random ID. No accounts, text or files. Refresh, sign out or switch off to clear local counts.",
          })}</small>
          <small>{destination ? t({
            zh: "开启即同意自动发送计数到 {url}。关闭后停止发送，已发送的数据无法撤回。",
            en: "Enabling automatically sends counts to {url}. Switching off stops future sends. Previously sent counts cannot be recalled.",
          }, { url: destination }) : t({
            zh: "未配置接收服务。计数只留在本窗口，需自行导出并分享。",
            en: "No receiver configured. Counts stay in this window until you export and share them.",
          })}</small>
        </span>
        <input type="checkbox" checked={!!view} onChange={event => {
          setFailed(false);
          if (event.target.checked) enableMetrics(version, navigator.userAgent);
          else disableMetrics();
        }} />
      </label>
    </div>
    {view && <>
      <details className="settings-technical">
        <summary>{t({ zh: "查看计数内容", en: "Inspect counts" })}</summary>
        <textarea readOnly rows={9} value={text} aria-label={t({ zh: "故障统计", en: "Reliability counts" })} />
      </details>
      <div className="feedback-buttons">
        <span role="status">
          {view.delivery === "pending" && t({ zh: "等待发送", en: "Pending" })}
          {view.delivery === "sent" && t({ zh: "已送达", en: "Delivered" })}
          {view.delivery === "failed" && t({ zh: "未送达，可重试或导出", en: "Delivery failed. Retry or export." })}
          {failed && t({ zh: "请展开上方内容手动复制。", en: "Expand and copy the counts above." })}
        </span>
        {view.delivery === "failed" && <button type="button" className="settings-secondary-action"
          onClick={() => void sendCounts()}>{t({ zh: "重试", en: "Retry" })}</button>}
        <button type="button" className="settings-secondary-action" disabled={!view.snapshot.counts.length} onClick={() => {
          try {
            saveBlobAs(new Blob([text], { type: "application/json" }), PRODUCT_NAME + "-counts-" + view.snapshot.sample_id.slice(0, 12) + ".json");
            setFailed(false);
          } catch { setFailed(true); }
        }}>{t({ zh: "导出统计", en: "Export counts" })}</button>
      </div>
    </>}
  </section>;
}
