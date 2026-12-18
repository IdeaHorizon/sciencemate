"use client";

import { useEffect, useId, useMemo, useState } from "react";
import { ArrowRight, Check, CircleHelp, ShieldAlert } from "lucide-react";
import type { ChatPause } from "../types";
import { extractPauseBrief, summarizePauseFacts } from "../lib/pause-facts";
import { decisionChoiceText, decisionQuestion } from "../lib/decision-package";
import { composeAnswer, type Answer } from "../lib/answer";
import { nodeDisplayName } from "@/features/execution/lib/display-names";
import { useLanguage, useT, type Language, type Phrase } from "@/shared/i18n";
import { RichText } from "./RichText";

function nodeLabel(value: string | undefined, t: (p: Phrase) => string, lang: Language) {
  return value ? nodeDisplayName(value, lang) : t({ zh: "研究助手", en: "Research assistant" });
}

/** One editable reply surface, the conversation composer. Never attach unsubmitted
 * text to an action, particularly a permission grant. */
export function HumanInputPrompt({
  pause,
  submitting = false,
  hasDraft = false,
  onAnswer,
}: {
  pause: ChatPause;
  submitting?: boolean;
  hasDraft?: boolean;
  onAnswer: (answer: Answer) => void;
}) {
  const t = useT();
  const lang = useLanguage();
  const titleId = useId();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  useEffect(() => {
    setSelectedId(null);
  }, [pause.askingRunId, pause.offerId, pause.question, hasDraft]);
  const permission = pause.kind === "permission";
  // Research packages include ending or redirecting the research. Confirm them
  // explicitly. Ordinary questions have no separate select/submit step.
  const requiresConfirmation = pause.kind !== "human_input";
  const interactive = !submitting && !hasDraft;
  const selected = pause.options.find(option => option.id === selectedId);
  const answer = composeAnswer({ selected, note: "", offerId: pause.offerId });
  const canContinue = interactive && answer !== null;
  const facts = useMemo(() => summarizePauseFacts(pause.facts, lang), [pause.facts, lang]);
  const header = pause.header || (typeof pause.facts?.header === "string" ? pause.facts.header : "");
  // User-facing context is already authored for the researcher. Only clean the
  // machine-formatted package. A permission's literal payload stays visible.
  const context = pause.kind === "human_input" ? pause.context : extractPauseBrief(pause.context, pause.kind);
  const background = permission ? pause.context :
    [context !== pause.context ? pause.context : "", ...facts.technical].filter(Boolean).join("\n");
  const Icon = permission ? ShieldAlert : CircleHelp;
  const confirmLabel = selected && decisionChoiceText(selected.choiceId, selected, lang, pause.facts).label;

  return (
    <section className={`human-input-prompt kind-${pause.kind}`} aria-labelledby={titleId}>
      <header>
        <Icon size={16} aria-hidden="true" />
        <strong id={titleId}>{decisionQuestion(pause, lang).replace(/^⚠️?\s*/u, "")}</strong>
        <span className="human-input-from">
          {permission ? <mark>{t({ zh: "需要授权", en: "Permission required" })}</mark>
            : header && <mark>{header}</mark>}
          {nodeLabel(pause.askingNodeType, t, lang)}
        </span>
      </header>
      {facts.forPeople.length > 0 && (
        <ul className="human-input-facts">
          {facts.forPeople.map(fact => (
            <li key={fact.key} className={`is-${fact.tone}`}>
              <b>{fact.label}</b>{fact.value && <span>{fact.value}</span>}
            </li>
          ))}
        </ul>
      )}
      {context && <div className="human-input-context"><RichText text={context} /></div>}

      {pause.options.length > 0 && (
        <div className="human-input-options" role="group" aria-labelledby={titleId}>
          {pause.options.map((option, index) => {
            const checked = selectedId === option.id;
            const said = decisionChoiceText(option.choiceId, option, lang, pause.facts);
            const shortcut = composeAnswer({ selected: option, note: "", offerId: pause.offerId });
            return (
              <button
                key={option.id}
                type="button"
                aria-pressed={requiresConfirmation ? checked : undefined}
                disabled={!interactive || shortcut === null}
                className={checked ? "selected" : undefined}
                onClick={() => {
                  if (requiresConfirmation) setSelectedId(checked ? null : option.id);
                  else if (shortcut) onAnswer(shortcut);
                }}
              >
                {requiresConfirmation
                  ? <i aria-hidden="true">{checked && <Check size={13} />}</i>
                  : <b className="human-input-ordinal">{index + 1}</b>}
                <span>
                  <strong>{said.label}{option.recommended && <em>{t({ zh: "推荐", en: "Recommended" })}</em>}</strong>
                  {said.description && <small>{said.description}</small>}
                  {pause.kind === "decision" && option.description && option.description !== said.description &&
                    <small>{option.description}</small>}
                </span>
                {!requiresConfirmation && <ArrowRight size={15} aria-hidden="true" />}
              </button>
            );
          })}
        </div>
      )}

      {background && (
        <details className="human-input-detail" open={pause.kind === "permission"}>
          <summary>{pause.kind === "permission"
            ? t({ zh: "将要执行的内容", en: "What will run" })
            : t({ zh: "背景", en: "Context" })}</summary>
          <pre>{background}</pre>
        </details>
      )}

      {(requiresConfirmation || (hasDraft && pause.options.length > 0)) && (
        <footer>
          <small aria-live="polite">{hasDraft
            ? t({ zh: "请在下方直接发送你的回答或追问。若要点选，请先清空草稿。", en: "Send your reply or question below, or clear the draft to use a shortcut." })
            : permission
              ? t({ zh: "请核对操作和范围。可以先在下方追问，序号不会授权。", en: "Check the action and scope. Ask below if needed. A number cannot grant permission." })
              : t({ zh: "选择后确认，或在下方说明决定、补充条件或追问。", en: "Select and confirm, or describe your decision, conditions or questions below." })}</small>
          {requiresConfirmation && !hasDraft && selected && (
            <button type="button" disabled={!canContinue} onClick={() => { if (answer) onAnswer(answer); }}>
              {t({ zh: "确认{choice}", en: "Confirm: {choice}" }, { choice: confirmLabel ?? "" })}
            </button>
          )}
        </footer>
      )}
    </section>
  );
}
