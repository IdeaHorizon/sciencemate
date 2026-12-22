"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { api, type InterfaceSettings } from "@/lib/api";
import { queryClient } from "@/lib/query/client";
import { useAuth } from "@/features/auth";
import { languageToSettleOnFirstOpen } from "@/features/settings/lib/first-language";
import { hasLocalizedContent } from "@/features/settings/lib/localized-queries";
import { isLanguage, languageForASystem, say, type Language } from "@/shared/i18n";

export const INTERFACE_SETTINGS_CACHE_KEY = "atrium.interface_settings";
/** 登录页上点过的语言 —— 那时还没有账号可存，登录后若账号没选过语言，就用这一个。 */
export const LANGUAGE_BEFORE_SIGN_IN_KEY = "atrium.language_before_sign_in";

export const DEFAULT_INTERFACE_SETTINGS: InterfaceSettings = {
  theme: "system",
  density: "comfortable",
  font_scale: 100,
  reduce_motion: false,
  language: "zh",
  default_landing: "feed",
  show_run_usage: true,
  onboarding_done: false,
  project_guide_done: false,
  execution_detail: "standard",
  auto_collapse_completed_tools: true,
  auto_collapse_completed_steps: true,
  follow_active_run: true,
};

type InterfaceSettingsState = {
  settings: InterfaceSettings;
  ready: boolean;
  saving: boolean;
  error: string | null;
  save: (settings: InterfaceSettings) => Promise<InterfaceSettings>;
  refresh: () => Promise<InterfaceSettings | null>;
  /** 换界面语言。登录前也能点（登录页）：那时只记在这台浏览器上，登录后再存进账号。 */
  chooseLanguage: (language: Language) => Promise<void>;
};

const InterfaceSettingsContext = createContext<InterfaceSettingsState | null>(null);

export function normalizeInterfaceSettings(value: unknown): InterfaceSettings | null {
  if (!value || typeof value !== "object") return null;
  const item = value as Partial<InterfaceSettings>;
  const validLegacyFields = ["system", "light", "dark"].includes(item.theme ?? "")
    && ["comfortable", "compact"].includes(item.density ?? "")
    && [90, 100, 110, 120].includes(item.font_scale ?? 0)
    && typeof item.reduce_motion === "boolean"
    && ["feed", "last_session", "projects", "new_research"].includes(item.default_landing ?? "")
    && typeof item.show_run_usage === "boolean";
  if (!validLegacyFields) return null;
  return {
    ...DEFAULT_INTERFACE_SETTINGS,
    ...item,
    execution_detail: ["summary", "standard", "trace"].includes(item.execution_detail ?? "")
      ? item.execution_detail as InterfaceSettings["execution_detail"]
      : DEFAULT_INTERFACE_SETTINGS.execution_detail,
    auto_collapse_completed_tools: typeof item.auto_collapse_completed_tools === "boolean"
      ? item.auto_collapse_completed_tools
      : DEFAULT_INTERFACE_SETTINGS.auto_collapse_completed_tools,
    auto_collapse_completed_steps: typeof item.auto_collapse_completed_steps === "boolean"
      ? item.auto_collapse_completed_steps
      : DEFAULT_INTERFACE_SETTINGS.auto_collapse_completed_steps,
    follow_active_run: typeof item.follow_active_run === "boolean"
      ? item.follow_active_run
      : DEFAULT_INTERFACE_SETTINGS.follow_active_run,
    // 同上：认得就用、认不得退默认，不进那道全有全无的闸。老缓存里没有这个
    // 字段是常态（0.5.0 之前存的每一份都没有），它不该把整份偏好判成无效。
    onboarding_done: typeof item.onboarding_done === "boolean"
      ? item.onboarding_done
      : DEFAULT_INTERFACE_SETTINGS.onboarding_done,
    project_guide_done: typeof item.project_guide_done === "boolean"
      ? item.project_guide_done
      : DEFAULT_INTERFACE_SETTINGS.project_guide_done,
    // 语言和上面几个一样走"认得就用、认不得退默认"，而**不**进
    // `validLegacyFields` 那道全有全无的闸：那道闸不认识的字段会让整份
    // 偏好被判无效、退回全部默认 —— 一个老缓存就能把用户的主题、密度、
    // 落地页一起复位。
    language: isLanguage(item.language)
      ? item.language
      : DEFAULT_INTERFACE_SETTINGS.language,
  } as InterfaceSettings;
}

let languageInQueries: Language | null = null;

export function applyInterfaceSettings(settings: InterfaceSettings, committed = true) {
  // 后端的报错照这一屏的语言说：每一问都带上它（见 `api.speaking`）。
  api.speaking(settings.language);
  // 导航状态和部分资讯读账号里已保存的语言，乐观切换时不要提前按旧语言重取。
  if (committed && languageInQueries !== null && languageInQueries !== settings.language) {
    const localized = {
      predicate: (query: { queryKey: readonly unknown[]; state: { data: unknown } }) =>
        hasLocalizedContent(query.queryKey, query.state.data),
    };
    // Initial reads without cached data would otherwise be joined by invalidateQueries.
    void queryClient.cancelQueries(localized);
    void queryClient.invalidateQueries(localized);
  }
  if (committed) languageInQueries = settings.language;
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  root.lang = settings.language === "zh" ? "zh-CN" : "en";
  root.dataset.theme = settings.theme;
  root.dataset.density = settings.density;
  root.dataset.reduceMotion = String(settings.reduce_motion);
  root.style.setProperty("--interface-font-scale", String(settings.font_scale / 100));
  root.style.colorScheme = settings.theme === "system" ? "light dark" : settings.theme;
}

function readCachedSettings() {
  if (typeof localStorage === "undefined") return null;
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(INTERFACE_SETTINGS_CACHE_KEY) ?? "null");
    return normalizeInterfaceSettings(parsed);
  } catch {
    return null;
  }
}

/** 浏览器给的语言（桌面版的 WKWebView 只给第一项 —— 整张表由后端读，见 refresh）。 */
function browserLanguages(): string[] {
  if (typeof navigator === "undefined") return [];
  return navigator.languages?.length ? [...navigator.languages] : navigator.language ? [navigator.language] : [];
}

function readLanguageBeforeSignIn(): Language | null {
  try {
    const value = typeof localStorage === "undefined" ? null : localStorage.getItem(LANGUAGE_BEFORE_SIGN_IN_KEY);
    return isLanguage(value) ? value : null;
  } catch {
    return null;
  }
}

function forgetLanguageBeforeSignIn() {
  try {
    if (typeof localStorage !== "undefined") localStorage.removeItem(LANGUAGE_BEFORE_SIGN_IN_KEY);
  } catch {
    // 存储被禁用：本来也没记下什么。
  }
}

function cacheAndApply(settings: InterfaceSettings, committed = true) {
  try {
    localStorage.setItem(INTERFACE_SETTINGS_CACHE_KEY, JSON.stringify(settings));
  } catch {
    // Private browsing may disallow storage. The account remains authoritative.
  }
  applyInterfaceSettings(settings, committed);
}

export function InterfaceSettingsProvider({ children }: { children: React.ReactNode }) {
  const { authenticated, ready: authReady, user } = useAuth();
  const account = user?.id ?? null;
  const [settings, setSettings] = useState(DEFAULT_INTERFACE_SETTINGS);
  const [readyFor, setReadyFor] = useState<string | null>();
  const ready = authReady && account === readyFor;
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const revision = useRef(0);
  const reading = useRef<AbortController | null>(null);
  const pendingWrite = useRef<Promise<InterfaceSettings | null> | null>(null);

  useEffect(() => {
    const cached = readCachedSettings();
    if (cached) {
      setSettings(cached);
      applyInterfaceSettings(cached);
    } else {
      // 这台浏览器上从没存过：账号那份还没到（或者还没登录），先按浏览器给的语言摆，
      // 别让一个不懂中文的人在登录页上先看见一屏中文。账号到了之后以 refresh 为准。
      const guessed = {
        ...DEFAULT_INTERFACE_SETTINGS,
        language: readLanguageBeforeSignIn() ?? languageForASystem(browserLanguages()),
      };
      setSettings(guessed);
      applyInterfaceSettings(guessed);
    }
  }, []);

  const refresh = useCallback(async () => {
    const request = ++revision.current;
    reading.current?.abort();
    setSaving(false);
    if (!account) {
      setReadyFor(null);
      return null;
    }
    const controller = new AbortController();
    reading.current = controller;
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    try {
      const preferences = api.getInterfaceSettings(controller.signal);
      const languageHint = api.getInterfaceLanguageHint(controller.signal).catch(() => null);
      const current = normalizeInterfaceSettings(await preferences) ?? DEFAULT_INTERFACE_SETTINGS;
      if (request !== revision.current) return null;
      setSettings(current);
      cacheAndApply(current);
      setError(null);
      // 账号已经给出了启动页。系统语言探测和首次写回不能挡住工作区。
      setReadyFor(account);
      const hint = await languageHint;
      if (request !== revision.current) return null;
      const language = hint && languageToSettleOnFirstOpen(hint, readLanguageBeforeSignIn(), browserLanguages());
      if (!language) return current;
      const selected = { ...current, language };
      setSettings(selected);
      cacheAndApply(selected, false);
      // Give this write the remaining startup budget. A manual save queues behind it.
      reading.current = null;
      const write = api.saveInterfaceSettings({ ...current, language }, controller.signal).catch(() => null);
      pendingWrite.current = write;
      const saved = await write;
      if (pendingWrite.current === write) pendingWrite.current = null;
      if (request !== revision.current) return null;
      const settled = normalizeInterfaceSettings(saved) ?? selected;
      setSettings(settled);
      cacheAndApply(settled);
      if (saved) forgetLanguageBeforeSignIn();
      return settled;
    } catch (caught) {
      if (request !== revision.current) return null;
      setError(!controller.signal.aborted && caught instanceof Error ? caught.message : say(
        { zh: "无法加载界面设置", en: "Interface settings could not be loaded" },
        languageInQueries ?? "zh",
      ));
      setReadyFor(account);
      return null;
    } finally {
      window.clearTimeout(timeout);
      if (reading.current === controller) reading.current = null;
    }
  }, [account]);

  const abandon = useCallback(() => {
    ++revision.current;
    reading.current?.abort();
    pendingWrite.current = null;
  }, []);

  useEffect(() => {
    if (!authReady) return;
    void refresh();
    return abandon;
  }, [authReady, refresh, abandon]);

  const save = useCallback(async (next: InterfaceSettings) => {
    const request = ++revision.current;
    reading.current?.abort();
    const previous = settings;
    setSettings(next);
    cacheAndApply(next, false);
    setSaving(true);
    setError(null);
    try {
      // 首次自动选择可能已开始写入，完整的偏好对象必须按先后顺序保存。
      if (pendingWrite.current) await pendingWrite.current;
      if (request !== revision.current) return next;
      const write = api.saveInterfaceSettings(next);
      pendingWrite.current = write.catch(() => null);
      const response = await write;
      const saved = normalizeInterfaceSettings(response) ?? next;
      if (request !== revision.current) return saved;
      setSettings(saved);
      cacheAndApply(saved);
      return saved;
    } catch (caught) {
      if (request !== revision.current) throw caught;
      setSettings(previous);
      cacheAndApply(previous);
      setError(caught instanceof Error ? caught.message : say(
        { zh: "界面设置保存失败", en: "Interface settings could not be saved" },
        isLanguage(settings.language) ? settings.language : "zh",
      ));
      throw caught;
    } finally {
      if (request === revision.current) {
        pendingWrite.current = null;
        setSaving(false);
        setReadyFor(account);
      }
    }
  }, [settings, account]);

  const chooseLanguage = useCallback(async (language: Language) => {
    if (authenticated) {
      forgetLanguageBeforeSignIn();
      await save({ ...settings, language });
      return;
    }
    // 还没登录（登录页 / 注册页）：没有账号可存。先在这台浏览器上换过来、记一笔，
    // 登录后账号要是没选过语言，就用这一笔（见 refresh）。
    const next = { ...settings, language };
    setSettings(next);
    cacheAndApply(next);
    try {
      localStorage.setItem(LANGUAGE_BEFORE_SIGN_IN_KEY, language);
    } catch {
      // 存储被禁用：这一屏照样换了，只是记不住。
    }
  }, [authenticated, save, settings]);

  const value = useMemo<InterfaceSettingsState>(() => ({
    settings,
    ready,
    saving,
    error,
    save,
    refresh,
    chooseLanguage,
  }), [settings, ready, saving, error, save, refresh, chooseLanguage]);

  return <InterfaceSettingsContext.Provider value={value}>{children}</InterfaceSettingsContext.Provider>;
}

export function useInterfaceSettings() {
  const value = useContext(InterfaceSettingsContext);
  if (!value) throw new Error("useInterfaceSettings must be used within InterfaceSettingsProvider");
  return value;
}
