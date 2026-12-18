import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { renderFeedAbstract } from "./feed-abstract.ts";

const render = (text: string) => renderToStaticMarkup(renderFeedAbstract(text));

test("an expanded abstract displays a fraction and subscript inside the original sentence", () => {
  const html = render("比值 $\\frac{u_1}{u_2}$ 随时间变化。");
  assert.match(html, /^比值 <span/);
  assert.match(html, /<mfrac><msub>/);
  assert.match(html, /<\/span> 随时间变化。$/);
});

test("inline and display delimiters can be mixed without changing paragraph breaks", () => {
  const html = render("On \\(L\\times L\\), $m$ satisfies\n\\[a^2=b\\]\n$$\n\\sqrt{x}=y\n$$");
  assert.equal(html.match(/<math\b/g)?.length, 4);
  assert.equal(html.match(/display="block"/g)?.length, 2);
  assert.match(html, /<\/span>\n<span/);
});

test("a broken formula stays readable and does not hide later equations or truncated text", () => {
  const html = render("Missing $\\frac{x}{$, valid $y^2$, truncated $x+…");
  assert.ok(html.startsWith("Missing $\\frac{x}{$, valid "));
  assert.match(html, /<msup>/);
  assert.ok(html.endsWith(", truncated $x+…"));
});

test("prices and escaped dollars stay plain even before a real formula", () => {
  const prices = "US$10 to $20, \\$5 and \\$6. ";
  const html = render(prices + "We used $k=2$.");
  assert.ok(html.startsWith(prices + "We used "));
  assert.equal(html.match(/<math\b/g)?.length, 1);
});

test("a journal's inline charge is attached to the ion once, including the plain-text copy", () => {
  for (const source of ["(Ps $$^-$$ -)", "（PS $$^{-}$$ −）", "Ps $$^-$$ - binding energy"]) {
    const html = render(source);
    assert.equal(html.match(/<msup>/g)?.length, 1);
    assert.doesNotMatch(html, /katex-display/);
    assert.match(html, /P[sS]<span/);
    assert.match(html, /<\/span>(?:[)）]| binding energy)$/);
  }
});

test("inline JATS alternatives for thresholds, left superscripts and chemical subscripts appear once", () => {
  const html = render("Ps($$n=2$$ n = 2), the $$^1$$ 1 S and $$^1$$ 1 D states. CO $$_{2}$$ 2.");
  assert.equal(html.match(/<math\b/g)?.length, 4);
  assert.match(html, /<\/span>\), the <span/);
  assert.match(html, /<\/span>S and <span/);
  assert.match(html, /<\/span>D states\. CO<span/);
  assert.ok(html.endsWith("</span>."));
});

test("non-duplicates keep negative quantities, subtraction, hyphenated terms and whole numbers", () => {
  for (const tail of [" - 2 eV", " -3 eV", " -dependent", " − x", " - ΔE"]) {
    assert.ok(render("X $$^-$$" + tail).endsWith("</span>" + tail), tail);
  }
  for (const tail of [" n = 20", " n = 2.5", " n = 2x"]) {
    assert.ok(render("case $$n=2$$" + tail).endsWith("</span>" + tail), tail);
  }
});

test("flattened isotope notation in cached translations is legible without numbering ordinary text", () => {
  const html = render("有 29 组。较重的 n C 29 n‐ alkane δ 2 H 值与 n C 31 n‐alkane δ 13 C 值。");
  assert.equal(html, "有 29 组。较重的 nC₂₉ n‐alkane δ²H 值与 nC₃₁ n‐alkane δ¹³C 值。");
  assert.equal(render("X 2 + Y 2 in C 29, n = 3, δ 2 hours"), "X 2 + Y 2 in C 29, n = 3, δ 2 hours");
});

test("plain repeated words, quantities and independent equations are retained", () => {
  assert.ok(render("At $$x$$ x changes.").endsWith("</span> x changes."));
  assert.ok(render("At $$2$$ 2 samples failed.").endsWith("</span> 2 samples failed."));
});

test("papers cannot insert active HTML, links or images from text or math", () => {
  const html = render("<img src=x> $\\href{https://example.org}{x}$ $\\includegraphics{file}$ $x^2$");
  assert.ok(html.startsWith("&lt;img src=x&gt;"));
  assert.doesNotMatch(html, /<(?:a|img|script|iframe)\b/i);
  assert.match(html, /<msup>/);
});

test("standalone TeX from preprints supports Greek letters, powers, roots and simple ratios", () => {
  const html = render("Delay \\tau, O(\\sqrt{N}), \\frac{a}{b} and 10^{-6} s. C:\\alpha, \\cite{ref} and file_1.");
  assert.equal(html.match(/<math\b/g)?.length, 4);
  assert.match(html, /<msqrt>/);
  assert.match(html, /<mfrac>/);
  assert.match(html, /<msup>/);
  assert.ok(html.endsWith(" s. C:\\alpha, \\cite{ref} and file_1."));
});
