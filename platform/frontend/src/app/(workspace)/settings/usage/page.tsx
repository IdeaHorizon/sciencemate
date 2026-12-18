"use client";

import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { qk } from "@/lib/query/keys";
import { buildUsageSeries, formatKnownCost, formatTokenCount, usageIntensity } from "@/features/settings/lib/usage-presentation";
import { Empty, Skeleton } from "@/shared/ui";
import { useT } from "@/shared/i18n";

export default function UsageSettingsPage() {
  const t = useT();
  const usage = useQuery({ queryKey: qk.usageSettings(), queryFn: () => api.getUsageSettings() });
  const heatmap = useMemo(() => buildUsageSeries(usage.data?.daily ?? [], 365), [usage.data?.daily]);
  const recent = heatmap.slice(-90);
  const heatmapMax = Math.max(0, ...heatmap.map((day) => day.total_tokens));
  const recentMax = Math.max(0, ...recent.map((day) => day.total_tokens));
  const cost = usage.data ? formatKnownCost(usage.data.known_cost, usage.data.cost_currency) : null;

  return (
    <div className="settings-page usage-settings-page">
      <header className="settings-page-header"><h1>{t({ zh: "用量", en: "Usage" })}</h1><p>{t({ zh: "你的会话用了多少 token、花了多少钱。", en: "How many tokens your sessions used and what they cost." })}</p></header>

      {usage.isLoading && !usage.data && <div className="settings-page-loading"><Skeleton height={110} /><Skeleton height={180} /><Skeleton height={220} /></div>}
      {usage.isError && <Empty title={t({ zh: "无法加载用量", en: "Couldn't load usage" })} hint={t({ zh: "请稍后重试。", en: "Please try again later." })} />}

      {usage.data && (
        <>
          <section className="usage-kpi-strip" aria-label={t({ zh: "用量概览", en: "Usage summary" })}>
            <div><strong>{usage.data.session_count.toLocaleString()}</strong><span>{t({ zh: "会话", en: "Sessions" })}</span></div>
            <div><strong>{usage.data.run_count.toLocaleString()}</strong><span>{t({ zh: "执行", en: "Runs" })}</span></div>
            <div><strong>{formatTokenCount(usage.data.total_tokens)}</strong><span>{t({ zh: "token 总数", en: "Total tokens" })}</span></div>
            <div><strong>{usage.data.retry_count.toLocaleString()}</strong><span>{t({ zh: "重试", en: "Retries" })}</span></div>
            <div><strong>{usage.data.active_days.toLocaleString()}</strong><span>{t({ zh: "活跃天数", en: "Active days" })}</span></div>
            <div><strong>{usage.data.current_streak.toLocaleString()}</strong><span>{t({ zh: "连续天数", en: "Current streak" })}</span></div>
          </section>

          <section className="settings-compact-section">
            <div className="settings-compact-heading">
              <div>
                <h2>{t({ zh: "近 365 天", en: "365-day activity" })}</h2>
                <p>{t({ zh: "每格代表一天。蓝色越深，当天的 token 用量越多。", en: "Each square represents one day. Darker blue means more tokens." })}</p>
              </div>
              <small>{t({ zh: "最长连续 {count} 天", en: "{count} day longest streak" }, { count: usage.data.longest_streak })}</small>
            </div>
            <div className="usage-heatmap-wrap">
              <div className="usage-heatmap" aria-label={t({ zh: "近 365 天 token 活动", en: "365-day token activity" })}>
                {heatmap.map((day) => <span key={day.date} className={`level-${usageIntensity(day.total_tokens, heatmapMax)}`} title={t({ zh: "{date} · {tokens} token · {runs} 次执行", en: "{date} · {tokens} tokens · {runs} Runs" }, { date: day.date, tokens: day.total_tokens.toLocaleString(), runs: day.run_count })} />)}
              </div>
              <div className="usage-legend">
                <span className="usage-legend-zero"><i className="level-0" />{t({ zh: "0 token", en: "0 tokens" })}</span>
                <span>{t({ zh: "少", en: "Less" })}</span>
                {[1, 2, 3, 4].map((level) => <i key={level} className={`level-${level}`} />)}
                <span>{t({ zh: "多", en: "More" })}</span>
              </div>
            </div>
          </section>

          <section className="settings-compact-section">
            <div className="settings-compact-heading"><div><h2>{t({ zh: "近 90 天", en: "Recent 90 days" })}</h2><p>{t({ zh: "每天的 token 用量，鼠标悬停可看具体数值。", en: "Daily token usage; hover a bar for exact values." })}</p></div></div>
            <div className="usage-bar-chart" aria-label={t({ zh: "近 90 天 token 历史", en: "90-day token history" })}>
              {recent.map((day) => <span key={day.date} title={t({ zh: "{date} · {tokens} token · {runs} 次执行", en: "{date} · {tokens} tokens · {runs} Runs" }, { date: day.date, tokens: day.total_tokens.toLocaleString(), runs: day.run_count })} style={{ height: `${recentMax && day.total_tokens ? Math.max(2, (day.total_tokens / recentMax) * 100) : 0}%` }} />)}
            </div>
          </section>

          <section className="settings-compact-section">
            <div className="settings-compact-heading"><div><h2>{t({ zh: "token 与费用", en: "Tokens and cost" })}</h2><p>{t({ zh: "费用只统计记录了金额的执行。", en: "Cost counts only runs that recorded an amount." })}</p></div></div>
            <dl className="settings-row-group settings-account-group">
              <div className="settings-row"><dt><strong>{t({ zh: "输入 token", en: "Prompt tokens" })}</strong></dt><dd>{usage.data.prompt_tokens.toLocaleString()}</dd></div>
              <div className="settings-row"><dt><strong>{t({ zh: "输出 token", en: "Completion tokens" })}</strong></dt><dd>{usage.data.completion_tokens.toLocaleString()}</dd></div>
              <div className="settings-row"><dt><strong>{t({ zh: "已知费用", en: "Known cost" })}</strong><small>{t({ zh: "{known} 次执行有费用记录，{unknown} 次没有。", en: "{known} Runs include cost; {unknown} do not." }, { known: usage.data.cost_known_runs, unknown: usage.data.cost_unknown_runs })}</small></dt><dd>{cost ?? t({ zh: "无数据（未记录币种）", en: "No data (currency not recorded)" })}</dd></div>
            </dl>
          </section>
        </>
      )}
    </div>
  );
}
