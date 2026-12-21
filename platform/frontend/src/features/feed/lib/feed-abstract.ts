import katex from "katex";
import { characterEntities } from "character-entities";
import { createElement, type ReactNode } from "react";

function decodeReferences(text: string): string {
  if (!text.includes("&")) return text;
  return text.replace(/&(#(?:[xX][\da-fA-F]{1,6}|\d{1,7})|[a-zA-Z]\w{1,31});/g, (raw, name: string) => {
    if (name[0] !== "#") return Object.hasOwn(characterEntities, name) ? characterEntities[name] : raw;
    const n = Number(name.slice(1).replace(/^x/i, "0x"));
    if (n === 9 || n === 10 || n === 13) return " ";
    return n >= 32 && n <= 0x10ffff && !(n >= 0xd800 && n <= 0xdfff) ? String.fromCodePoint(n) : raw;
  });
}

function paperMarkup(text: string) {
  if (text.includes("\\documentclass")) {
    // Some abstracts embed a minimal, self-contained document per equation.
    // Unwrap only the known preamble and a body consisting of a single formula.
    text = text.replace(/\\documentclass(?:\[\d+pt\])?\{minimal\}(?:\s*\\(?:usepackage\{\w+\}|setlength\{\\\w+\}\{-?[\d.]+pt\}))*\s*\\begin\{document\}\s*(\$\$[^$]{1,2048}\$\$)\s*\\end\{document\}/g, "$1");
  }
  if (text.includes("\\text")) {
    text = text.replace(/\\text(super|sub)script\{(?:\\textit\{([a-zA-Z]+)\}|([a-zA-Z0-9+−()\-]+))\}/g,
      (_, script: string, italic: string, bare: string) => {
        const value = italic || bare;
        return script === "super" ? "<sup>" + value + "</sup>" : "<sub>" + value + "</sub>";
      });
  }
  if (text.includes("\\unicode")) {
    // A pasted mathematical glyph often precedes an identical encoded copy.
    text = text.replace(/([\u{1d400}-\u{1d7ff}]?)([ \t]*)\$\\unicode\{x(1[Dd][4-7][\dA-Fa-f]{2})\}\$/gu,
      (_, previous: string, spaces: string, hex: string) => {
        const glyph = String.fromCodePoint(parseInt(hex, 16));
        return previous === glyph ? glyph : previous + spaces + glyph;
      });
  }
  // Interpret only known presentation fragments, never parse a publisher's HTML into the DOM.
  if (text.includes("<")) {
    text = text.replace(/<(?:jats:)?(sub|sup)>\s*([0-9+−=()\-]+)\s*<\/(?:jats:)?\1>/gi,
      (_, tag: string, digits: string) => {
        const table = tag.toLowerCase() === "sub" ? "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎" : "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾";
        return digits.replace(/./g, c => table["0123456789+−-=()".indexOf(c)]);
      })
      .replace(/<\/?(?:jats:)?(?:div|p|br)(?:\s+[^<>]{0,160})?\/?>/gi, " ")
      .replace(/<\/?(?:jats:)?(?:span|i|em|b|strong|italic|bold)(?:\s+[^<>]{0,160})?>/gi, "");
  }
  if (/^#\s/.test(text) && text.includes(" ## ")) {
    text = text.replace(/(^| )#{1,6} /g, "$1").replace(/\*\*([^*]+)\*\*/g, "$1");
  }
  // Translations occasionally separate delimiters from a script or accent.
  // Do not loosen the dollar rule for other text, especially prices.
  if (!text.includes("$")) return text;
  return text.replace(/(?<![\\$])\$[ \t]*([_^])[ \t]*(\{[A-Za-z0-9+−. \-]{1,30}\}|[0-9])[ \t]*\$(?!\$)/g,
    (_, op: string, script: string) => "$" + op + script + "$")
    .replace(/(?<![\\$])\$[ \t]*\\[ \t]+(bar|hat|vec|dot)(\{\w+\})[ \t]*\$(?!\$)/g,
      (_, accent: string, arg: string) => "$\\" + accent + arg + "$");
}

// Some indexes flatten <sup>/<sub> to separate words. Only repair unambiguous
// isotope and straight-chain hydrocarbon notation, never arbitrary letter/number pairs.
function formatProse(text: string) {
  const prose = text
    .replace(/\\[ \t]*textbf[ \t]*\{([\d.]+)[ \t]*\\[ \t]*%\}/g, "$1%")
    .replace(/\\[ \t]*(?:textbf|textit|textsc|texttt|mathrm)[ \t]*\{([^{}$\\\n]{1,120})\}/g, "$1")
    .replace(/\{\\textdegree\}|\\textdegree\b/g, "°").replace(/\\[ \t]*thinsp\b/g, " ")
    .replace(/δ[ \t]+(\d{1,3})[ \t]+([A-Z][a-z]?)(?![a-zA-Z0-9])/g,
      (_, mass: string, symbol: string) => "δ" + mass.replace(/\d/g, d => "⁰¹²³⁴⁵⁶⁷⁸⁹"[Number(d)]) + symbol)
    .replace(/\bn[ \t]+C[ \t]+(\d{1,3})(?=[ \t]+n[‐‑-])/g,
      (_, count: string) => "nC" + count.replace(/\d/g, d => "₀₁₂₃₄₅₆₇₈₉"[Number(d)]))
    .replace(/\bn[ \t]*([‐‑-])[ \t]*(?=alk[a-z])/g, "n$1");
  if (!prose.includes("<")) return prose;
  const parts: ReactNode[] = [];
  let offset = 0;
  for (const m of prose.matchAll(/<(sub|sup)>([^<>]{1,64})<\/\1>/gi)) {
    parts.push(prose.slice(offset, m.index), createElement(m[1].toLowerCase(), { key: m.index }, m[2]));
    offset = m.index + m[0].length;
  }
  return offset ? [...parts, prose.slice(offset)] : prose;
}

// JATS alternatives can arrive as TeX followed by the same MathML text, e.g.
// "Ps $$^-$$ -" or "$$n=2$$ n = 2". Only consume a complete matching copy.
function duplicateLength(tex: string, after: string): number {
  if (!/[_^=]/.test(tex)) return 0;
  const plain = tex.replace(/\\(?:textrm|textit|mathrm|mathit|text)\{([a-zA-Z0-9]+)\}/g, "$1")
    .replace(/\\lesssim\b/g, "≲").replace(/\\gtrsim\b/g, "≳").replace(/\\approx\b/g, "≈")
    .replace(/[{}^_\s]/g, "").replaceAll("−", "-");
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
  /(?<![\\$])\$([ \t]*[+\-]?[ \t]*\\[A-Za-z]+[^$\n]{0,512})\$(?!\$)/.source,
  /\\begin\{equation\*?\}[\s\S]{1,4096}?\\end\{equation\*?\}/.source,
  // Bare compact expressions must contain both an operator and a known
  // command. Leave prose, file paths and isolated identifiers alone.
  /(?<!\S)[\da-zA-Z(](?=[^$\s]{0,220}(?:=|\\[lg]eq?))(?=[^$\s]{0,220}\\(?:alpha|beta|nabla|tau|pi|[lg]eq?)(?![a-zA-Z]))[\da-zA-Z\\{}_^();,+*/=\-]{1,240}(?=[.\s]|$)/.source,
  /(?<![\\\w:$])\\(?:frac\{[^{}$\n]+\}\{[^{}$\n]+\}|sqrt\{[^{}$\n]+\})/.source,
  /(?<![\\\w:$])\\(?:alpha|beta|gamma|delta|epsilon|zeta|eta|theta|iota|kappa|lambda|mu|nu|xi|pi|rho|sigma|tau|upsilon|phi|chi|psi|omega|Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Upsilon|Phi|Psi|Omega)\b(?![\\/])/.source,
  /\b\d+\^\{[-+]?\d+\}/.source,
].join("|"), "g");

// A translation can turn the '+' in a reaction into whitespace. Only restore
// the source when the reactions agree in order, including all numbers.
function restoreReactions(text: string, original: string): string {
  if (!original.includes("\\rightarrow") || !text.includes("rightarrow")) return text;
  const token = /(?<![\\$])\$([^$\n]{1,512})\$(?!\$)/g;
  const before = [...original.matchAll(token)].filter(m => m[1].includes("\\rightarrow"));
  const after = [...text.matchAll(token)].filter(m => /\\\s*rightarrow/.test(m[1]));
  if (before.length !== after.length || !before.length) return text;
  const canonical = (s: string) => s.replace(/\s/g, "");
  const same = before.every(([, source], i) => {
    const expected = canonical(source), actual = canonical(after[i][1]);
    return expected === actual || (expected.includes("\\rightarrow")
      && expected.includes("+") && expected.replaceAll("+", "") === actual);
  });
  if (!same) return text;
  let i = 0;
  return text.replace(token, (value, body: string) => /\\\s*rightarrow/.test(body) ? before[i++][0] : value);
}

// Old translations occasionally insert words into a chemical formula or
// turn the delimiters around charge numbers and inequalities into prices.
export function hasBrokenMathTranslation(original?: string | null, translated?: string | null): boolean {
  if (!original || !translated || original === translated || !original.includes("$")) return false;
  if (/\\\s*mathrm\s*\{[^$]{0,120}[\u4e00-\u9fff]/.test(translated)
      && !/[\u4e00-\u9fff]/.test(original)) return true;
  if (!/美元/.test(translated) || /\b(?:USD|dollars?|costs?|prices?)\b|US\$/i.test(original)) return false;
  const numbers = new Set<string>();
  if (/\$[A-Za-z]\s*=/.test(original)) {
    for (const [, n] of original.matchAll(/\$([\d.]+)\$/g)) numbers.add(n);
  }
  for (const [, a, b] of original.matchAll(/\$(\d+)\s*[<>≤≥][^$]{1,80}[<>≤≥]\s*(\d+)\$/g)) {
    numbers.add(a);
    numbers.add(b);
  }
  return [...translated.matchAll(/([\d.]+)\s*美元/g)].some(([, n]) => numbers.has(n));
}

// Align each translated formula with its own source, independently of prose
// order. Never assign by position or replace a different number or variable.
function restoreTranslatedMath(text: string, original: string): string {
  if (!original.includes("$") || !text.includes("$")) return text;
  const token = /(?<![\\$])\$([^$\n]{1,512})\$(?!\$)/g;
  function compact(expression: string) {
    return expression.replace(/\s/g, "").replaceAll("，", ",")
      .replace(/\\乘以/g, "\\times").replace(/\\大?约/g, "\\approx");
  }
  const expressions = new Map<string, string | null>();
  for (const [delimited, expression] of original.matchAll(token)) {
    if (/^\s|\s$/.test(expression)) continue;
    const key = compact(expression);
    const existing = expressions.get(key);
    expressions.set(key, existing === undefined || existing === delimited ? delimited : null);
  }
  const approximate = new Set([...original.matchAll(/\$\\approx\$\s*(\d+(?:[.\-–]\d+)*)/g)].map(m => m[1]));
  const aligned = restoreReactions(text, original).replace(/(?<![\\$])\$\s*\\\s*大?约\s*(\d+(?:[.\-–]\d+)*)/g,
    (full, number: string) => approximate.has(number) ? "$\\approx$" + number : full);
  // Losing a literal '+' can leave an empty superscript. Require the same
  // element with one unambiguous charge, not just any ion in the abstract.
  const charges = new Map<string, string | null>();
  for (const [, element, charge] of original.matchAll(/(?<![A-Za-z])([A-Z][a-z]?)\s*(\$\^\{?[0-9]*[+−\-]\}?\$)/g)) {
    const previous = charges.get(element);
    charges.set(element, previous === undefined || previous === charge ? charge : null);
  }
  const withCharges = aligned.replace(/(?<![A-Za-z])([A-Z][a-z]?)\s*\$\s*\^\s*(?:\{\s*\})?\s*\$/g,
    (full, element: string) => {
      const charge = charges.get(element);
      return charge && /^\$\^\{?\+\}?\$$/.test(charge) ? element + charge : full;
    });
  return withCharges.replace(token, (full, expression: string) => expressions.get(compact(expression)) ?? full);
}

/** Only the typesetter emits HTML. Titles and abstracts otherwise remain React text. */
export function renderFeedAbstract(source: string, paper = true, original?: string): ReactNode {
  if (paper && original && hasBrokenMathTranslation(original, source)) source = original;
  let decoded = decodeReferences(source);
  if (!paper) return decoded;
  if (source.includes("&amp;")) decoded = decodeReferences(decoded);
  const text = paperMarkup(original && original !== source ? restoreTranslatedMath(decoded, original) : decoded);
  if (!/[\\$^]/.test(text)) return formatProse(text);
  const parts: ReactNode[] = [];
  let cursor = 0;
  for (const match of text.matchAll(formulas)) {
    const tex = (match[1] || match[2] || match[3] || match[4] || match[5] || match[0]).trim()
      .replace(/\\unicode\{x0*(2007|201[0-5])\}/g,
        (_, code: string) => code === "2007" ? " " : String.fromCodePoint(parseInt(code, 16)));
    if (!tex) continue;
    let before = text.slice(cursor, match.index);
    let end = match.index + match[0].length;
    const after = text.slice(end);
    // Publishers also put $$ around inline TeX in JATS abstracts.
    const displayMode = Boolean(match[2] || match[0].startsWith("\\begin{equation") || (match[1] && (
      match[1].includes("\n") || /(?:^|\n)[ \t]*$/.test(before) && /^[ \t]*(?:\n|$)/.test(after)
    )));
    if ((match[1] || match[4]) && !displayMode) {
      if (match[1]) end += duplicateLength(tex, after);
      // A leading state label (¹S) attaches on the opposite side from Ps⁻ and CO₂.
      const label = /^\^\{?\d+\}?$/.test(tex) && text.slice(end).match(/^[ \t]+(?=[A-Z]\b)/);
      if (label) end += label[0].length;
      else if (/^[_^]/.test(tex)) before = before.replace(/[ \t]+$/, "");
    }
    let html: string;
    try {
      html = katex.renderToString(tex, {
        displayMode, trust: false, strict: "ignore", maxExpand: 1000, maxSize: 20,
        macros: { "\\ensuremath": "{#1}", "\\varvec": "\\boldsymbol{#1}", "\\upmu": "\\mu" },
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
