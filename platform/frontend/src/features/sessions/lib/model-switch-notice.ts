import { say, type Language } from "../../../shared/i18n/language.ts";

/** The current provider request finishes with its original binding. */
export function modelSwitchNotice({ modelLabel }: {
  /** 换成了哪个 —— 换完不说换成了什么，人只能回头再看一眼 chip。 */
  modelLabel: string | null;
}, lang: Language) {
  const label = modelLabel?.trim();
  const target = label
    ? say({ zh: "已切换到 {label}", en: "Switched to {label}" }, lang, { label })
    : say({ zh: "已切换模型", en: "Model switched" }, lang);
  return say({
    zh: "{target}。当前模型请求完成后，下一次模型请求使用新模型。",
    en: "{target}. The current model request finishes first; the next model request uses the new model.",
  }, lang, { target });
}
