"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Check } from "lucide-react";
import { useInterfaceSettings } from "@/features/settings/InterfaceSettingsProvider";
import { useNotificationSettings } from "@/features/settings/useNotificationSettings";
import { LANDING_OPTIONS } from "@/features/settings/lib/landing-options";
import { EXECUTION_DETAIL_LEVELS } from "@/features/execution/lib/execution-detail-levels";
import {
  api,
  type DefaultLanding,
  type InterfaceDensity,
  type InterfaceFontScale,
  type InterfaceSettings,
  type InterfaceTheme,
  type NotificationSettingsPayload,
} from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { Skeleton, cn } from "@/shared/ui";
import { pushError } from "@/stores/notification";
import { LANGUAGES, LANGUAGE_LABELS, isLanguage, useT, type Phrase } from "@/shared/i18n";

const THEMES: Array<{ value: InterfaceTheme; label: Phrase }> = [
  { value: "system", label: { zh: "跟随系统", en: "System" } },
  { value: "light", label: { zh: "浅色", en: "Light" } },
  { value: "dark", label: { zh: "深色", en: "Dark" } },
];

type EditableNotificationKey = "decision_required" | "run_failed";

export default function GeneralSettingsPage() {
  const t = useT();
  const queryClient = useQueryClient();
  const { settings, ready, saving, error, save } = useInterfaceSettings();
  const notifications = useNotificationSettings();

  const saveNotifications = useMutation({
    mutationFn: (payload: NotificationSettingsPayload) => api.saveNotificationSettings(payload),
    onSuccess: (saved) => {
      queryClient.setQueryData(qk.notificationSettings(), saved);
    },
    onError: (caught) => pushError(caught instanceof Error ? caught.message : t({ zh: "提醒设置保存失败", en: "Notification preference could not be saved" })),
  });

  // 存好了不弹提示：开关/下拉自己就是结果（见 stores/notification 里那条判据）。
  const persist = async (next: InterfaceSettings) => {
    try {
      await save(next);
    } catch (caught) {
      pushError(caught instanceof Error ? caught.message : t({ zh: "设置保存失败", en: "Couldn't save settings" }));
    }
  };

  const updateNotification = (key: EditableNotificationKey, checked: boolean) => {
    if (!notifications.data) return;
    saveNotifications.mutate({
      decision_required: notifications.data.decision_required,
      run_failed: notifications.data.run_failed,
      budget_warning: notifications.data.budget_warning,
      [key]: checked,
    });
  };

  const hasInApp = notifications.data?.delivery_capabilities.includes("in_app") ?? false;

  return (
    <div className="settings-page">
      <header className="settings-page-header">
        <h1>{t({ zh: "通用与外观", en: "General & appearance" })}</h1>
        <p>{t({ zh: "调整主题、排版、界面语言、会话显示与应用内提醒。", en: "Customize theme, layout, language, session display, and in-app alerts." })}</p>
      </header>

      {!ready && <div className="settings-page-loading"><Skeleton height={110} /><Skeleton height={180} /><Skeleton height={180} /></div>}
      {ready && (
        <>
          <section className="settings-compact-section">
            <div className="settings-compact-heading">
              <div><h2>{t({ zh: "外观与排版", en: "Appearance" })}</h2></div>
              {saving && <small>{t({ zh: "保存中…", en: "Saving…" })}</small>}
            </div>
            <div className="appearance-theme-options" role="radiogroup" aria-label={t({ zh: "配色主题", en: "Color theme" })}>
              {THEMES.map((theme) => (
                <button
                  type="button"
                  role="radio"
                  aria-checked={settings.theme === theme.value}
                  className={cn("appearance-theme-option", `theme-${theme.value}`, settings.theme === theme.value && "is-selected")}
                  disabled={saving}
                  key={theme.value}
                  onClick={() => void persist({ ...settings, theme: theme.value })}
                >
                  <span className="appearance-theme-preview" aria-hidden="true"><i /><i /><i /><i /></span>
                  <span><strong>{t(theme.label)}</strong></span>
                  {settings.theme === theme.value && <Check size={14} />}
                </button>
              ))}
            </div>
            <div className="settings-row-group settings-sub-group">
              <label className="settings-row">
                <span><strong>{t({ zh: "界面密度", en: "Density" })}</strong><small>{t({ zh: "紧凑模式下一屏能显示更多内容。", en: "Compact fits more on screen." })}</small></span>
                <select value={settings.density} disabled={saving} onChange={(event) => void persist({ ...settings, density: event.target.value as InterfaceDensity })}>
                  <option value="comfortable">{t({ zh: "宽松", en: "Comfortable" })}</option>
                  <option value="compact">{t({ zh: "紧凑", en: "Compact" })}</option>
                </select>
              </label>
              <label className="settings-row">
                <span><strong>{t({ zh: "文字大小", en: "Text size" })}</strong></span>
                <select value={settings.font_scale} disabled={saving} onChange={(event) => void persist({ ...settings, font_scale: Number(event.target.value) as InterfaceFontScale })}>
                  <option value={90}>90%</option>
                  <option value={100}>{t({ zh: "100%（默认）", en: "100% (default)" })}</option>
                  <option value={110}>110%</option>
                  <option value={120}>120%</option>
                </select>
              </label>
              <label className="settings-row settings-toggle-row">
                <span><strong>{t({ zh: "减少动态效果", en: "Reduce motion" })}</strong><small>{t({ zh: "关闭不必要的过渡动画。", en: "Turns off nonessential transitions." })}</small></span>
                <input type="checkbox" checked={settings.reduce_motion} disabled={saving} onChange={(event) => void persist({ ...settings, reduce_motion: event.target.checked })} />
              </label>
            </div>
          </section>

          <section className="settings-compact-section">
            <div className="settings-compact-heading"><div><h2>{t({ zh: "语言与启动", en: "Language & startup" })}</h2></div></div>
            <div className="settings-row-group">
              <label className="settings-row">
                <span><strong>{t({ zh: "界面语言", en: "Language" })}</strong></span>
                <select
                  aria-label={t({ zh: "界面语言", en: "Language" })}
                  value={settings.language}
                  disabled={saving}
                  onChange={(event) => {
                    const next = event.target.value;
                    if (isLanguage(next)) void persist({ ...settings, language: next });
                  }}
                >
                  {LANGUAGES.map((code) => (
                    <option key={code} value={code}>{LANGUAGE_LABELS[code]}</option>
                  ))}
                </select>
              </label>
              <label className="settings-row">
                <span><strong>{t({ zh: "启动时显示", en: "Open on startup" })}</strong></span>
                <select
                  aria-label={t({ zh: "启动时显示", en: "Open on startup" })}
                  value={settings.default_landing}
                  disabled={saving}
                  onChange={(event) => void persist(
                    { ...settings, default_landing: event.target.value as DefaultLanding },
                  )}
                >
                  {LANDING_OPTIONS.map((option) => <option key={option.value} value={option.value}>{t(option.label)}</option>)}
                </select>
              </label>
              <div className="settings-row">
                <span><strong>{t({ zh: "新手引导", en: "Onboarding" })}</strong><small>{t({ zh: "重新查看首次使用时的设置和功能介绍，已有设置不受影响。", en: "See the first-run setup and feature tour again. Your current settings are kept." })}</small></span>
                <div className="settings-row-end">
                  <button type="button" className="settings-secondary-action" disabled={!settings.onboarding_done}
                    onClick={() => void persist({ ...settings, onboarding_done: false, project_guide_done: false })}>
                    {settings.onboarding_done ? t({ zh: "重新查看", en: "Show again" }) : t({ zh: "尚未完成", en: "Not finished" })}
                  </button>
                </div>
              </div>
            </div>
          </section>

          <section className="settings-compact-section">
            <div className="settings-compact-heading"><div><h2>{t({ zh: "会话显示", en: "Session display" })}</h2></div></div>
            <div className="settings-row-group">
              <label className="settings-row">
                <span><strong>{t({ zh: "执行过程详细程度", en: "Execution detail" })}</strong><small>{t({ zh: "简要只显示步骤；标准再显示每步用了哪些工具；完整再列出全部原始事件。", en: "Summary shows steps only; Standard adds tools; Full lists every raw event." })}</small></span>
                <select value={settings.execution_detail} disabled={saving} onChange={(event) => void persist({ ...settings, execution_detail: event.target.value as InterfaceSettings["execution_detail"] })}>
                  {EXECUTION_DETAIL_LEVELS.map((level) => <option key={level.value} value={level.value}>{t(level.label)}</option>)}
                </select>
              </label>
              <label className="settings-row settings-toggle-row"><span><strong>{t({ zh: "自动折叠已完成的工具调用", en: "Collapse finished tool calls" })}</strong><small>{t({ zh: "运行中、重试中和失败的不会折叠。", en: "Running, retrying and failed calls stay open." })}</small></span><input type="checkbox" checked={settings.auto_collapse_completed_tools} disabled={saving} onChange={(event) => void persist({ ...settings, auto_collapse_completed_tools: event.target.checked })} /></label>
              <label className="settings-row settings-toggle-row"><span><strong>{t({ zh: "自动折叠已完成的步骤", en: "Collapse finished steps" })}</strong><small>{t({ zh: "进行中和等你决定的步骤不会折叠。", en: "Steps in progress or waiting for your decision stay open." })}</small></span><input type="checkbox" checked={settings.auto_collapse_completed_steps} disabled={saving} onChange={(event) => void persist({ ...settings, auto_collapse_completed_steps: event.target.checked })} /></label>
              <label className="settings-row settings-toggle-row"><span><strong>{t({ zh: "自动滚动到最新消息", en: "Auto-scroll to new messages" })}</strong></span><input type="checkbox" checked={settings.follow_active_run} disabled={saving} onChange={(event) => void persist({ ...settings, follow_active_run: event.target.checked })} /></label>
              <label className="settings-row settings-toggle-row">
                <span><strong>{t({ zh: "在会话列表中显示用量", en: "Show usage in session list" })}</strong><small>{t({ zh: "在每个会话下显示 token 数、费用和重试次数。", en: "Shows tokens, cost and retries under each session." })}</small></span>
                <input
                  type="checkbox"
                  checked={settings.show_run_usage}
                  disabled={saving}
                  onChange={(event) => void persist(
                    { ...settings, show_run_usage: event.target.checked },
                  )}
                />
              </label>
            </div>
          </section>

          {notifications.data && (
            <section className="settings-compact-section">
              <div className="settings-compact-heading">
                <div><h2>{t({ zh: "应用内提醒", en: "In-app alerts" })}</h2></div>
                <small>{hasInApp ? t({ zh: "已启用", en: "Available" }) : t({ zh: "暂不可用", en: "Unavailable" })}</small>
              </div>
              <div className="settings-row-group">
                <label className="settings-row settings-toggle-row">
                  <span><strong>{t({ zh: "需要你做决定", en: "Decision required" })}</strong><small>{t({ zh: "会话暂停、等你决定时提醒你。", en: "Alert when a session pauses for your decision." })}</small></span>
                  <input type="checkbox" checked={notifications.data.decision_required} disabled={!hasInApp || saveNotifications.isPending} onChange={(event) => updateNotification("decision_required", event.target.checked)} />
                </label>
                <label className="settings-row settings-toggle-row">
                  <span><strong>{t({ zh: "执行失败", en: "Run failed" })}</strong><small>{t({ zh: "执行出错或中断时提醒你。", en: "Alert when a run fails or is interrupted." })}</small></span>
                  <input type="checkbox" checked={notifications.data.run_failed} disabled={!hasInApp || saveNotifications.isPending} onChange={(event) => updateNotification("run_failed", event.target.checked)} />
                </label>
              </div>
              <p className="settings-readonly-note">{t({ zh: "需要你决定的事项和执行失败的记录，始终会显示在对应会话里，不受这些开关影响。", en: "Decisions waiting for you and failed runs always appear in their session, whatever these switches are set to." })}</p>
            </section>
          )}

          {error && <p className="settings-inline-error" role="alert">{error}</p>}
        </>
      )}
    </div>
  );
}
