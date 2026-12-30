"use client";

import { useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  ArrowLeft,
  BarChart3,
  Bot,
  BookOpen,
  Database,
  Info,
  Search,
  Server,
  SlidersHorizontal,
  Sparkles,
  UserRound,
  type LucideIcon,
} from "lucide-react";
import { useHasCapability } from "@/features/capabilities";
import { cn } from "@/shared/ui";
import { SettingsNavPanel } from "./SettingsNavPanel";
import { useT, type Phrase } from "@/shared/i18n";

type SettingsNavigationItem = {
  href: string;
  label: Phrase;
  description: Phrase;
  keywords: string;
  Icon: LucideIcon;
  exact?: boolean;
  alsoMatch?: readonly string[];
};

const RESEARCH_ITEMS: SettingsNavigationItem[] = [
  { href: "/settings/models", label: { zh: "模型与密钥", en: "Models & keys" }, description: { zh: "默认模型、并发上限、地址与密钥", en: "Default model, concurrency limits, endpoints and keys" }, keywords: "llm api key provider gateway model concurrency parallel 模型 密钥 角色 并发 并行", Icon: Bot },
  { href: "/settings/runtimes", label: { zh: "算力与环境", en: "Compute & runtimes" }, description: { zh: "本机算力与远程服务器", en: "Local compute and remote servers" }, keywords: "ssh server runtime remote backend update compute gpu cpu 服务器 远程 算力 环境 节点 后端更新 检查更新", Icon: Server },
  { href: "/settings/research", label: { zh: "个人指令", en: "Instructions" }, description: { zh: "回答偏好与长期指令", en: "Response style and standing instructions" }, keywords: "agent citation language instructions reproducibility profile 指令 偏好 引用", Icon: Sparkles },
  { href: "/settings/knowledge", label: { zh: "知识库", en: "Knowledge base" }, description: { zh: "后台整理项目知识库", en: "Curate project knowledge in the background" }, keywords: "curator curation kb evidence index 后台整理 项目知识库 证据 索引 分歧", Icon: Database },
  { href: "/settings/skills", label: { zh: "技能库", en: "Skills" }, description: { zh: "导入与管理研究技能", en: "Import and manage research skills" }, keywords: "skill skills import 技能 导入", Icon: BookOpen },
];

const PREFERENCE_ITEMS: SettingsNavigationItem[] = [
  {
    href: "/settings",
    label: { zh: "通用与外观", en: "General & appearance" },
    description: { zh: "主题、语言、显示与提醒", en: "Theme, language, display and alerts" },
    keywords: "general appearance theme light dark system font motion density language landing session notification alert 通用 外观 主题 深色 浅色 语言 启动 会话 通知 提醒",
    Icon: SlidersHorizontal,
    exact: true,
    alsoMatch: ["/settings/appearance", "/settings/notifications"],
  },
  { href: "/settings/usage", label: { zh: "用量统计", en: "Usage" }, description: { zh: "token 与费用", en: "Tokens and cost" }, keywords: "tokens runs retries heatmap billing 用量 花费 统计", Icon: BarChart3 },
];

const ACCOUNT_ITEM: SettingsNavigationItem = {
  href: "/settings/profile",
  label: { zh: "账户与安全", en: "Account & security" },
  description: { zh: "名字与密码", en: "Name and password" },
  keywords: "name email account security password 账号 密码 账户",
  Icon: UserRound,
};

const ABOUT_ITEM: SettingsNavigationItem = {
  href: "/settings/about",
  label: { zh: "关于与更新", en: "About & updates" },
  description: { zh: "版本与更新", en: "Version and updates" },
  keywords: "version update release about 版本 更新 升级 关于",
  Icon: Info,
};

function SettingsNavigationLink({ item, pathname }: { item: SettingsNavigationItem; pathname: string }) {
  const t = useT();
  const active = item.exact
    ? pathname === item.href || Boolean(item.alsoMatch?.some((prefix) => pathname.startsWith(prefix)))
    : pathname.startsWith(item.href);
  return (
    <Link className={cn("settings-nav-link", active && "is-active")} href={item.href} aria-current={active ? "page" : undefined}>
      <item.Icon size={15} aria-hidden="true" />
      <span><strong>{t(item.label)}</strong></span>
    </Link>
  );
}

export function SettingsShell({ children }: { children: React.ReactNode }) {
  const t = useT();
  const pathname = usePathname() ?? "/settings";
  const hasAuth = useHasCapability("auth") === true;
  const [query, setQuery] = useState("");
  const normalizedQuery = query.trim().toLowerCase();
  const filter = (items: SettingsNavigationItem[]) => !normalizedQuery
    ? items
    : items.filter((item) => `${item.label.zh} ${item.label.en} ${item.description.zh} ${item.description.en} ${item.keywords}`.toLowerCase().includes(normalizedQuery));
  const research = filter(RESEARCH_ITEMS);
  const preferences = filter(PREFERENCE_ITEMS);
  const system = filter(hasAuth ? [ACCOUNT_ITEM, ABOUT_ITEM] : [ABOUT_ITEM]);

  return (
    <main className="settings-center-shell">
      <aside className="settings-center-sidebar">
        <Link className="settings-back-link" href="/projects"><ArrowLeft size={14} />{t({ zh: "回到工作区", en: "Back to app" })}</Link>
        <div className="settings-center-title"><strong>{t({ zh: "设置", en: "Settings" })}</strong></div>
        <SettingsNavPanel>
          <label className="settings-search">
            <Search size={14} aria-hidden="true" />
            <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t({ zh: "搜索设置", en: "Search settings" })} aria-label={t({ zh: "搜索设置", en: "Search settings" })} />
          </label>
          <nav aria-label={t({ zh: "设置导航", en: "Settings navigation" })}>
            {research.length > 0 && <span className="settings-nav-heading">{t({ zh: "研究配置", en: "Research" })}</span>}
            {research.map((item) => <SettingsNavigationLink key={item.href} item={item} pathname={pathname} />)}
            {preferences.length > 0 && <span className="settings-nav-heading settings-section-nav-heading">{t({ zh: "应用与偏好", en: "Preferences" })}</span>}
            {preferences.map((item) => <SettingsNavigationLink key={item.href} item={item} pathname={pathname} />)}
            {system.length > 0 && <span className="settings-nav-heading settings-section-nav-heading">{t({ zh: "系统", en: "System" })}</span>}
            {system.map((item) => <SettingsNavigationLink key={item.href} item={item} pathname={pathname} />)}
            {research.length === 0 && preferences.length === 0 && system.length === 0 && <p className="settings-search-empty">{t({ zh: "没有匹配的设置项。", en: "No matching settings." })}</p>}
          </nav>
        </SettingsNavPanel>
      </aside>
      <section className="settings-center-main">{children}</section>
    </main>
  );
}
