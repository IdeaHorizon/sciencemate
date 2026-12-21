import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { renderFeedAbstract } from "./feed-abstract.ts";

const render = (text: string) => renderToStaticMarkup(renderFeedAbstract(text));

test("double-encoded comparisons are readable, without executing the decoded markup", () => {
  assert.equal(render("P &amp;lt; .001, A &amp;amp; B"), "P &lt; .001, A &amp; B");
  assert.doesNotMatch(render("&amp;lt;img src=x onerror=alert(1)&amp;gt;"), /<img/);
});

test("compact mathematical expressions remain intact and unknown macros are not guessed", () => {
  const html = render(String.raw`Use V(r)=-\alpha/r-\beta/r^{2} and E_{1}(u,\nabla;B_{R})\leq(1+\tau(n))\cdot2\pi\omega_{n-2}R^{n-2}.`);
  assert.equal(html.match(/<math\b/g)?.length, 2);
  assert.match(html, /<msup>/);
  assert.ok(html.endsWith("</span>."));
  assert.equal(render(String.raw`C:\alpha and file_1, v2.3 and $\vv=u\,\nn$.`), String.raw`C:\alpha and file_1, v2.3 and $\vv=u\,\nn$.`);
  assert.equal(render(String.raw`Na\textsubscript{\textit{x}}CoO₂, \textbf{47.9\%}`), "Na<sub>x</sub>CoO₂, 47.9%");
  assert.equal(render(String.raw`𝙌 $\unicode{x1D64C}$`), "𝙌");
  assert.equal(render(String.raw`n\leq4 or n\ge2 and $\upmu$s`).match(/<math\b/g)?.length, 3);
});

test("publisher macros, equation environments and a minimal wrapper typeset as math", () => {
  const source = String.raw`$N\ensuremath{\ge}5$ and $$ {\varvec{p}} \varvec{<} {\textbf {0.001}}$$.
    \begin{equation*} a_{2}Y^{\prime \prime }=Ar_{1}(x)\text{,} \end{equation*}
    \documentclass[12pt]{minimal} \usepackage{amsmath} \setlength{\oddsidemargin}{-69pt} \begin{document}$$(10^6)$$\end{document}`;
  const html = render(source);
  assert.equal(html.match(/<math\b/g)?.length, 4);
  assert.doesNotMatch(html, /\\documentclass|\\usepackage|\\setlength|\\begin\{document\}/);
  assert.ok(render(String.raw`$\vv=u\,\nn$`).includes(String.raw`\vv`));
});

test("bare typesetting commands in titles and padded inline math do not consume adjacent money", () => {
  const html = render(String.raw`Tm\textsuperscript{3+} and \textit{ab initio}, 1500{\textdegree}C.
    $ \textit{Re}_{\tau }=5200$ and $\theta $, $ - \theta $. US$10 to $20.`);
  assert.match(html, /Tm(?:³⁺|<sup>3\+<\/sup>) and ab initio, 1500°C/);
  assert.equal(html.match(/<math\b/g)?.length, 3);
  assert.ok(html.endsWith("US$10 to $20."));
});

test("copy only verifiable symbols from the original and do not present a charge number as dollars", () => {
  const translate = (source: string, text: string) => renderToStaticMarkup(renderFeedAbstract(text, true, source));
  const fluence = String.raw`Flux $2.5 \times 10^{15}$`;
  assert.match(translate(fluence, "通量为$2.5 \\乘以10^{15}$"), /<msup>/);
  assert.doesNotMatch(translate(fluence, "通量为$3.5 \\乘以10^{15}$"), /2\.5/);
  const charges = "Charges $Z=30$, $70$ and $92$.";
  assert.doesNotMatch(translate(charges, "核电荷 $ Z = 30 $，$70 $和92美元。"), /美元/);
  assert.equal(translate("The price rose by $92.", "价格上涨了92美元。"), "价格上涨了92美元。");
  assert.doesNotMatch(translate("Range $98 < Re_\\text{p} < 2904$.", "范围为98美元 &lt;re_ \\ text{p} &lt;2904美元。"), /美元/);
  const repeated = translate("Doc-$V^*$ and $\\sqrt{D/γ}$", "Doc-$ V ^ * $，\\ textbf {研究}。$ \\ sqrt{D/γ}$");
  assert.match(repeated, /<msup>/);
  assert.match(repeated, /<msqrt>/);
  assert.match(repeated, /研究/);
  assert.doesNotMatch(repeated, /textbf|\$/);
  const broken = translate("Measured $\\mathrm{Na_2O}$.", "测量 $ \\ mathrm{Na_ 的结果 2O}$。");
  assert.match(broken, /Measured/);
  assert.doesNotMatch(broken, /的结果/);
  assert.match(translate("In Li$^+$ solutions", "在Li$^ $溶液中"), /<mo>\+<\/mo>/);
  assert.match(translate("Li$^+$ and PF$_6^-$", "Li$^ $与PF$_6^-$"), /<mo>\+<\/mo>/);
  assert.doesNotMatch(translate("Li$^+$", "在Na$^ $中"), /<mo>\+<\/mo>/);
  assert.doesNotMatch(translate("Li$^+$ or Li$^-$", "在Li$^ $中"), /<mo>\+<\/mo>/);
  assert.equal(translate("At $\\mu$m", "压力3美元"), "压力3美元");
  const missing = translate("After $\\approx$1-5 cycles, thickness $μ$m.", "$ \\ 大约1-5个周期，厚度 $ μ $ m。");
  assert.match(missing, /≈/);
  assert.ok(missing.includes("1-5个周期，厚度"));
  assert.doesNotMatch(missing, /\$|大约/);
  assert.doesNotMatch(translate("After $\\approx$1-50 cycles.", "$ \\ 大约1-5个周期。"), /≈/);
});

test("paper titles and cached translations keep inline subscripts and superscripts", () => {
  const title = render("Na$_{0.5}$CoO$_2$ at low $$\\textit{Re}_\\textrm{P}$$");
  assert.equal(title.match(/<msub>/g)?.length, 3);
  assert.doesNotMatch(title, /\$|katex-display/);
  const translated = render("正极 Na $_4 $ NiCr(PO $_4 $)$ _3 $，空间群 r $ \\ bar{3}$ c");
  assert.equal(translated.match(/<msub>/g)?.length, 3);
  assert.match(translated, /<mover/);
  assert.doesNotMatch(translated, /\$/);
});

test("a duplicated comparison is consumed only if the entire value matches", () => {
  const source = "Re $$_\\textrm{P}\\lesssim 0.1$$";
  assert.ok(render(source + " P ≲ 0.1 下").endsWith("</span> 下"));
  assert.ok(render(source + " P ≲ 0.15 下").endsWith("</span> P ≲ 0.15 下"));
  assert.ok(render(source + " P ≳ 0.1 下").endsWith("</span> P ≳ 0.1 下"));
});

test("presentation tags and escaped references are text, never executable HTML", () => {
  const html = render("FeS-VS&lt;sub&gt;2&lt;/sub&gt; and δ<sup>2</sup>H. <span lang=\"en\">A &amp; B</span> &#62; 3.");
  assert.match(html, /FeS-VS(?:₂|<sub>2<\/sub>)/);
  assert.match(html, /δ(?:²|<sup>2<\/sup>)H/);
  assert.ok(html.endsWith("A &amp; B &gt; 3."));
  const attack = render("&lt;img src=x onerror=alert(1)&gt; &lt;script&gt;alert(1)&lt;/script&gt;");
  assert.doesNotMatch(attack, /<(?:img|script)\b/i);
  assert.equal(render("C/C++ and a &lt; b &gt; 0"), "C/C++ and a &lt; b &gt; 0");
});

test("news decodes publisher punctuation without typesetting prices or TeX as paper math", () => {
  assert.equal(renderToStaticMarkup(renderFeedAbstract(
    "Research&#8217;s cost&#x2026; $50 and $60, $x$ &amp; co.", false,
  )), "Research’s cost… $50 and $60, $x$ &amp; co.");
});

test("invalid character references, unknown names and literal backslashes are safe", () => {
  assert.equal(render("&#x110000; &#0; &madeup;"), "&amp;#x110000; &amp;#0; &amp;madeup;");
  assert.equal(render("Price $ 20 and $ 30. C:\\bin"), "Price $ 20 and $ 30. C:\\bin");
});

test("only a matching original equation can recover operators dropped during translation", () => {
  const original = "In LiBO$_2$ at $^6$Li: $^{6}\\mathrm{Li}+n\\rightarrow\\,^{3}\\mathrm{H}+α$.";
  const translated = "在 $ ^ 6 $ Li 与 LiBO $_2 $ 中，$^{ 6}\\ mathrm{Li} n \\ rightarrow \\,^{ 3}\\ mathrm{H} α $。";
  const html = renderToStaticMarkup(renderFeedAbstract(translated, true, original));
  assert.equal(html.match(/<math\b/g)?.length, 3);
  assert.equal(html.match(/<mo>\+<\/mo>/g)?.length, 2);
  assert.doesNotMatch(html, /\$/);
  for (const unrelated of ["$x-y$", "$x+y$ and $z$", "$a+b$"]) {
    assert.equal(renderToStaticMarkup(renderFeedAbstract("译文 $xy$", true, unrelated)), render("译文 $xy$"));
  }
});

test("superscript references and plain comparisons in old abstracts remain legible", () => {
  const text = render("Works<sup>[1][2]</sup>, speed <i>v</i> &lt; 10, <sub>max</sub>.");
  assert.match(text, /Works<sup>\[1\]\[2\]<\/sup>/);
  assert.match(text, /speed v &lt; 10, <sub>max<\/sub>/);
});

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
