"use client";

import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import {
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
  X,
  type LucideIcon,
} from "lucide-react";
import { useHasCapability } from "@/features/capabilities";
import { cn } from "@/shared/ui";
import { SettingsNavPanel } from "./SettingsNavPanel";
import { useT, type Phrase } from "@/shared/i18n";
import { useSettingsModal, type SettingsSectionId } from "@/stores/settings-modal";

import GeneralSettingsPage from "@/app/(workspace)/settings/page";
import ModelSettingsPage from "@/app/(workspace)/settings/models/page";
import RuntimesSettingsPage from "@/app/(workspace)/settings/runtimes/page";
import ResearchSettingsPage from "@/app/(workspace)/settings/research/page";
import KnowledgeSettingsPage from "@/app/(workspace)/settings/knowledge/page";
import SkillsSettingsPage from "@/app/(workspace)/settings/skills/page";
import UsageSettingsPage from "@/app/(workspace)/settings/usage/page";
import ProfileSettingsPage from "@/app/(workspace)/settings/profile/page";
import AboutSettingsPage from "@/app/(workspace)/settings/about/page";

type ModalNavItem = {
  id: SettingsSectionId;
  label: Phrase;
  description: Phrase;
  keywords: string;
  Icon: LucideIcon;
};

const RESEARCH_ITEMS: ModalNavItem[] = [
  { id: "models", label: { zh: "模型与密钥", en: "Models & keys" }, description: { zh: "默认模型、并发上限、地址与密钥", en: "Default model, concurrency limits, endpoints and keys" }, keywords: "llm api key provider gateway model concurrency parallel 模型 密钥 角色 并发 并行", Icon: Bot },
  { id: "runtimes", label: { zh: "算力与环境", en: "Compute & runtimes" }, description: { zh: "本机算力与远程服务器", en: "Local compute and remote servers" }, keywords: "ssh server runtime remote backend update compute gpu cpu 服务器 远程 算力 环境 节点 后端更新 检查更新", Icon: Server },
  { id: "research", label: { zh: "个人指令", en: "Instructions" }, description: { zh: "回答偏好与长期指令", en: "Response style and standing instructions" }, keywords: "agent citation language instructions reproducibility profile 指令 偏好 引用", Icon: Sparkles },
  { id: "knowledge", label: { zh: "知识库", en: "Knowledge base" }, description: { zh: "后台整理项目知识库", en: "Curate project knowledge in the background" }, keywords: "curator curation kb evidence index 后台整理 项目知识库 证据 索引 分歧", Icon: Database },
  { id: "skills", label: { zh: "技能库", en: "Skills" }, description: { zh: "导入与管理研究技能", en: "Import and manage research skills" }, keywords: "skill skills import 技能 导入", Icon: BookOpen },
];

const PREFERENCE_ITEMS: ModalNavItem[] = [
  { id: "general", label: { zh: "通用与外观", en: "General & appearance" }, description: { zh: "主题、语言、显示与提醒", en: "Theme, language, display and alerts" }, keywords: "general appearance theme light dark system font motion density language landing session notification alert 通用 外观 主题 深色 浅色 语言 启动 会话 通知 提醒", Icon: SlidersHorizontal },
  { id: "usage", label: { zh: "用量统计", en: "Usage" }, description: { zh: "token 与费用", en: "Tokens and cost" }, keywords: "tokens runs retries heatmap billing 用量 花费 统计", Icon: BarChart3 },
];

const ACCOUNT_ITEM: ModalNavItem = {
  id: "profile",
  label: { zh: "账户与安全", en: "Account & security" },
  description: { zh: "名字与密码", en: "Name and password" },
  keywords: "name email account security password 账号 密码 账户",
  Icon: UserRound,
};

const ABOUT_ITEM: ModalNavItem = {
  id: "about",
  label: { zh: "关于与更新", en: "About & updates" },
  description: { zh: "版本与更新", en: "Version and updates" },
  keywords: "version update release about 版本 更新 升级 关于",
  Icon: Info,
};

function renderSection(section: SettingsSectionId) {
  switch (section) {
    case "models":
      return <ModelSettingsPage />;
    case "runtimes":
      return <RuntimesSettingsPage />;
    case "research":
      return <ResearchSettingsPage />;
    case "knowledge":
      return <KnowledgeSettingsPage />;
    case "skills":
      return <SkillsSettingsPage />;
    case "usage":
      return <UsageSettingsPage />;
    case "profile":
      return <ProfileSettingsPage />;
    case "about":
      return <AboutSettingsPage />;
    case "general":
    default:
      return <GeneralSettingsPage />;
  }
}

export function SettingsModal() {
  const t = useT();
  const open = useSettingsModal((s) => s.open);
  const section = useSettingsModal((s) => s.section);
  const setSection = useSettingsModal((s) => s.setSection);
  const close = useSettingsModal((s) => s.closeSettings);
  const hasAuth = useHasCapability("auth") === true;
  const [query, setQuery] = useState("");
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      // 若设置弹窗内部打开了子弹窗（如“添加模型”），先让子弹窗响应 Esc。
      const nestedDialogs = document.querySelectorAll(".settings-dialog-backdrop");
      if (nestedDialogs.length > 0) return;
      event.preventDefault();
      close();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, close]);

  if (!mounted || !open) return null;

  const normalizedQuery = query.trim().toLowerCase();
  const filter = (items: ModalNavItem[]) =>
    !normalizedQuery
      ? items
      : items.filter((item) =>
          `${item.label.zh} ${item.label.en} ${item.description.zh} ${item.description.en} ${item.keywords}`
            .toLowerCase()
            .includes(normalizedQuery),
        );

  const research = filter(RESEARCH_ITEMS);
  const preferences = filter(PREFERENCE_ITEMS);
  const system = filter(hasAuth ? [ACCOUNT_ITEM, ABOUT_ITEM] : [ABOUT_ITEM]);

  const navButton = (item: ModalNavItem) => (
    <button
      key={item.id}
      type="button"
      className={cn("settings-nav-link", section === item.id && "is-active")}
      aria-current={section === item.id ? "page" : undefined}
      onClick={() => setSection(item.id)}
    >
      <item.Icon size={15} aria-hidden="true" />
      <span><strong>{t(item.label)}</strong></span>
    </button>
  );

  return createPortal(
    <div
      className="settings-modal-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) close();
      }}
    >
      <div
        className="settings-modal-dialog"
        role="dialog"
        aria-modal="true"
        aria-label={t({ zh: "设置", en: "Settings" })}
      >
        <aside className="settings-modal-sidebar">
          <div className="settings-modal-sidebar-head">
            <strong>{t({ zh: "设置", en: "Settings" })}</strong>
          </div>
          <SettingsNavPanel>
            <label className="settings-search">
              <Search size={14} aria-hidden="true" />
              <input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder={t({ zh: "搜索设置", en: "Search settings" })}
                aria-label={t({ zh: "搜索设置", en: "Search settings" })}
              />
            </label>
            <nav aria-label={t({ zh: "设置导航", en: "Settings navigation" })}>
              {research.length > 0 && <span className="settings-nav-heading">{t({ zh: "研究配置", en: "Research" })}</span>}
              {research.map(navButton)}
              {preferences.length > 0 && <span className="settings-nav-heading settings-section-nav-heading">{t({ zh: "应用与偏好", en: "Preferences" })}</span>}
              {preferences.map(navButton)}
              {system.length > 0 && <span className="settings-nav-heading settings-section-nav-heading">{t({ zh: "系统", en: "System" })}</span>}
              {system.map(navButton)}
              {research.length === 0 && preferences.length === 0 && system.length === 0 && (
                <p className="settings-search-empty">{t({ zh: "没有匹配的设置项。", en: "No matching settings." })}</p>
              )}
            </nav>
          </SettingsNavPanel>
        </aside>
        <section className="settings-modal-main">
          <button
            type="button"
            className="settings-modal-close"
            onClick={close}
            aria-label={t({ zh: "关闭设置", en: "Close settings" })}
            title={t({ zh: "关闭（Esc）", en: "Close (Esc)" })}
          >
            <X size={16} />
          </button>
          <div className="settings-modal-body" key={section}>
            {renderSection(section)}
          </div>
        </section>
      </div>
    </div>,
    document.body,
  );
}
