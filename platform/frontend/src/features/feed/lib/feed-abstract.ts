import katex from "katex";
import { createElement, type ReactNode } from "react";

// Some indexes flatten <sup>/<sub> to separate words. Only repair unambiguous
// isotope and straight-chain hydrocarbon notation, never arbitrary letter/number pairs.
function formatProse(text: string) {
  return text
    .replace(/δ[ \t]+(\d{1,3})[ \t]+([A-Z][a-z]?)(?![a-zA-Z0-9])/g,
      (_, mass: string, symbol: string) => "δ" + mass.replace(/\d/g, d => "⁰¹²³⁴⁵⁶⁷⁸⁹"[Number(d)]) + symbol)
    .replace(/\bn[ \t]+C[ \t]+(\d{1,3})(?=[ \t]+n[‐‑-])/g,
      (_, count: string) => "nC" + count.replace(/\d/g, d => "₀₁₂₃₄₅₆₇₈₉"[Number(d)]))
    .replace(/\bn[ \t]*([‐‑-])[ \t]*(?=alk[a-z])/g, "n$1");
}

// JATS alternatives can arrive as TeX followed by the same MathML text, e.g.
// "Ps $$^-$$ -" or "$$n=2$$ n = 2". Only consume a complete matching copy.
function duplicateLength(tex: string, after: string): number {
  if (!/[_^=]/.test(tex)) return 0;
  const plain = tex.replace(/[{}^_\s]/g, "").replaceAll("−", "-");
  if (!plain || plain.includes("\\") || !/^[ \t]/.test(after)) return 0;
  let i = 0;
  for (const c of plain) {
    while (after[i] === " " || after[i] === "\t") i++;
    if ((after[i] === "−" ? "-" : after[i]) !== c) return 0;
    i++;
  }
  const rest = after.slice(i);
  if (/^(?:[\p{L}\p{N}]|[.,]\d)/u.test(rest)) return 0;
  if (/^[+-]$/.test(plain) && /^[ \t]+(?:\d|[A-Z]|[a-z]\b|[\u0370-\u03ff])/.test(rest)) return 0;
  return i;
}

// Match marked-up math first. A single dollar next to whitespace often denotes
// a price. Only accept a few well-defined TeX forms without math delimiters.
const formulas = new RegExp([
  /(?<!\\)\$\$([\s\S]+?)\$\$/.source,
  /\\\[([\s\S]+?)\\\]/.source,
  /\\\((.+?)\\\)/.source,
  /(?<!\\)\$(?![\s$])((?:\\.|[^$\\\n])+)(?<!\s)\$/.source,
  /(?<![\\\w:$])\\(?:frac\{[^{}$\n]+\}\{[^{}$\n]+\}|sqrt\{[^{}$\n]+\})/.source,
  /(?<![\\\w:$])\\(?:alpha|beta|gamma|delta|epsilon|zeta|eta|theta|iota|kappa|lambda|mu|nu|xi|pi|rho|sigma|tau|upsilon|phi|chi|psi|omega|Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Upsilon|Phi|Psi|Omega)\b(?![\\/])/.source,
  /\b\d+\^\{[-+]?\d+\}/.source,
].join("|"), "g");

/** Only the typesetter emits markup. Abstract prose is always plain React text. */
export function renderFeedAbstract(text: string): ReactNode {
  const parts: ReactNode[] = [];
  let cursor = 0;
  for (const match of text.matchAll(formulas)) {
    const tex = (match[1] || match[2] || match[3] || match[4] || match[0]).trim();
    if (!tex) continue;
    let before = text.slice(cursor, match.index);
    let end = match.index + match[0].length;
    const after = text.slice(end);
    // Publishers also put $$ around inline TeX in JATS abstracts.
    const displayMode = Boolean(match[2] || (match[1] && (
      match[1].includes("\n") || /(?:^|\n)[ \t]*$/.test(before) && /^[ \t]*(?:\n|$)/.test(after)
    )));
    if (match[1] && !displayMode) {
      end += duplicateLength(tex, after);
      // A leading state label (¹S) attaches on the opposite side from Ps⁻ and CO₂.
      const label = /^\^\{?\d+\}?$/.test(tex) && text.slice(end).match(/^[ \t]+(?=[A-Z]\b)/);
      if (label) end += label[0].length;
      else if (/^[_^]/.test(tex)) before = before.replace(/[ \t]+$/, "");
    }
    let html: string;
    try {
      html = katex.renderToString(tex, {
        displayMode, trust: false, strict: "ignore", maxExpand: 1000, maxSize: 20,
      });
    } catch {
      // Abstracts may be truncated or depend on macros from the full paper.
      // Leave this part in the original text and still render the next equation.
      continue;
    }
    parts.push(formatProse(before), createElement("span", {
      key: match.index,
      className: displayMode ? "feed-math-block" : "feed-math-inline",
      dangerouslySetInnerHTML: { __html: html },
    }));
    cursor = end;
  }
  if (!cursor) return formatProse(text);
  parts.push(formatProse(text.slice(cursor)));
  return parts;
}
