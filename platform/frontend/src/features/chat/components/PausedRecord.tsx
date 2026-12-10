"use client";

import { useMemo } from "react";
import { CircleHelp, ShieldAlert } from "lucide-react";
import type { ChatPause } from "../types";
import { decisionChoiceText, decisionQuestion } from "../lib/decision-package";
import { extractPauseBrief } from "../lib/pause-facts";
import { nodeDisplayName } from "@/features/execution/lib/display-names";
import { useLanguage, useT } from "@/shared/i18n";
import { RichText } from "./RichText";

/**
 * 「这条 run 当时停在这个问题上」—— **记录**，不是入口。
 *
 * 一个还没人回答的问题，不会因为问它的进程死了或模式切换失效就不存在了：
 * `summary.pause` 里 question / context / options 一样不少。这里把问题、
 * 当时情况与完整备选方案（含推荐标记与利弊说明）清晰地以只读记录呈现，
 * 让用户一眼看清先前待决的选项，再直接在输入框回复或重述选择即可继续。
 *
 * 这里**没有** `onAnswer` 这个 prop，选项是 `<li>` 不是按钮 —— 构造上不可能
 * 出现「看起来能点其实点不了」的状态。
 */
export function PausedRecord({ pause }: { pause: ChatPause }) {
  const t = useT();
  const lang = useLanguage();
  const Icon = pause.kind === "permission" ? ShieldAlert : CircleHelp;
  const brief = useMemo(() => extractPauseBrief(pause.context, pause.kind), [pause.context, pause.kind]);
  const fromLabel = pause.askingNodeType
    ? nodeDisplayName(pause.askingNodeType, lang)
    : t({ zh: "研究助手", en: "Research assistant" });
  const sortedOptions = useMemo(
    () => [...pause.options].sort((a, b) => Number(b.recommended) - Number(a.recommended)),
    [pause.options],
  );
  return (
    <section className="human-input-prompt is-readonly kind-record" aria-label={t({ zh: "已记录的问题", en: "Recorded question" })}>
      <header>
        <Icon size={15} aria-hidden="true" />
        <strong>{t({ zh: "此前等待决策的问题", en: "Previous pending decision" })}</strong>
        <span className="human-input-from">
          {pause.header && <mark>{pause.header}</mark>}
          {fromLabel}
        </span>
      </header>
      <p className="human-input-question">{decisionQuestion(pause, lang)}</p>
      {brief && (
        <div className="human-input-brief">
          <span className="human-input-section-label">{t({ zh: "当时情况", en: "Situation" })}</span>
          <RichText text={brief} />
        </div>
      )}
      {sortedOptions.length > 0 && (
        <div className="human-input-choices-block">
          <span className="human-input-section-label">{t({ zh: "原备选方案", en: "Previous options" })}</span>
          <ul className="human-input-record-options">
            {sortedOptions.map((option) => {
              const said = decisionChoiceText(option.choiceId, option, lang, pause.facts);
              return (
                <li key={option.id} className={option.recommended ? "is-recommended" : undefined}>
                  <div className="human-input-record-option-head">
                    <strong>{said.label}</strong>
                    {option.recommended && <em>{t({ zh: "推荐", en: "Recommended" })}</em>}
                  </div>
                  {said.description && <small>{said.description}</small>}
                </li>
              );
            })}
          </ul>
        </div>
      )}
      <footer>
        <small>{t({
          zh: "该暂停已因中断或运行模式变更失效，无法直接点击提交。在下方输入框直接回复你的选择（如选项名）即可从此处继续。",
          en: "This pause expired after an interruption or mode change and can no longer be clicked directly. Reply in the message box below with your choice to continue from here.",
        })}</small>
      </footer>
    </section>
  );
}
