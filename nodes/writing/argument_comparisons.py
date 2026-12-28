"""Find passages an editor should read together in the selected manuscript.

The matches are navigation, never a scientific verdict. No rewriting, reading
unselected files, dating a claim from a section name or deciding significance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

# Keep nonstandard headings in the search. Role labels only help choose which
# contrasts to show in a finite context.
_ROLES = {
    "abstract": r"abstract|summary|摘要|概要",
    "opening": r"intro(?:duction)?|background|motivation|question|引言|背景|问题|绪论",
    "closing": r"conclusions?|discussion|implications?|结论|讨论|展望",
    "limits": r"limitations?|caveats?|局限|不足|限制",
    "design": r"methods?|materials?|data|design|protocol|方法|数据|设计|材料",
    "results": r"results?|findings?|observations?|结果|发现|观测",
}
_HEAD = re.compile(
    r"\\(?:begin\{(abstract|document)\}|end\{(?:abstract|document)\}|"
    r"(?:sub)*section\*?\s*\{([^{}]{0,140})\})|\n[ \t]*\n"
)
_TERM = re.compile(r"[a-z]{4,}|(?=([\u3400-\u9fff]{2}))")
_NUMBER = re.compile(r"(?<![A-Za-z0-9.])([+−-]?\d{1,7}(?:\.\d{1,8})?)(?![A-Za-z0-9]|\.\d)")
# An assertion about a change needs a comparison that identifies that change.
# An assertion about all members of a set needs a check of its exceptions.
# These are search queries, not a list of words to remove.
_QUERIES = {
    "effect_or_equivalence": (
        r"\b(?:as (?:much|little|many) as|equally|equivalent|identical|independent of|"
        r"caus(?:es?|ed)|suppress(?:ed|es)|prevent(?:ed|s)|eliminat(?:ed|es))\b"
        r"|因果|导致|造成|相同程度|同等|一样|等效|独立于"
    ),
    "part_and_whole": (
        r"\b(?:attributable to|driven by|due to|comes? from|entirely|solely|explained by)\b"
        r"|归因|全部来自|全由|完全由"
    ),
    "extent_and_exceptions": (
        r"\b(?:only (?:one|positive|negative|significant|group|condition)|the only|"
        r"all|every|none of|always|never|highest|lowest|largest)\b"
        r"|唯一|全部|所有|均为|完全|始终|最高|最低|最大"
    ),
    "estimate_and_uncertainty": (
        r"\b(?:non[- ]?significant|significant(?:ly)?|indistinguishable|"
        r"no (?:effect|change|difference)|"
        r"consistent with zero|positive|negative)\b|显著|没有差异|无差别|为正|为负"
    ),
}
_QUERIES = {name: re.compile(pattern, re.I) for name, pattern in _QUERIES.items()}
_LIMIT = re.compile(
    r"\b(?:cannot|missing|absent|without|unavailable|no|lack\w*)\b|无法|缺少|缺失|未能|没有", re.I
)
_SUMMARIES = {"abstract", "opening", "closing"}


def _value(m):
    number = m[1].replace("−", "-").lstrip("+")
    return number.rstrip("0").rstrip(".") if "." in number else number


def _role(title):
    return next(
        (role for role, pattern in _ROLES.items() if re.search(pattern, title, re.I)), "body"
    )


@dataclass
class _Paragraph:
    source: str
    line: int
    role: str
    text: str
    terms: set[str]
    numbers: set[str]

    def passage(self, anchor=0):
        start = max(0, anchor - 94)
        return dict(
            source=self.source,
            line=self.line,
            role=self.role,
            excerpt=self.text[start : start + 260],
        )


def _paragraphs(rows):
    left = 240_000
    for source, body in rows:
        if left <= 0:
            break
        body = body[:left]
        left -= len(body)
        path_role = _role(Path(source).stem)
        role, start, line = path_role, 0, 1
        for heading in chain(_HEAD.finditer(body), [None]):
            end = heading.start() if heading else len(body)
            raw = body[start:end]
            text = " ".join(raw.split())
            if len(text) >= 12 and not text.startswith(
                (r"\documentclass", r"\begin{thebibliography}")
            ):
                lead = raw[: len(raw) - len(raw.lstrip())]
                terms = {
                    m[1] or m[0] for m in _TERM.finditer(re.sub(r"\\[A-Za-z]+", "", text.lower()))
                }
                numbers = {_value(m) for m in _NUMBER.finditer(text)}
                yield _Paragraph(source, line + lead.count("\n"), role, text, terms, numbers)
            if heading:
                line += raw.count("\n") + heading[0].count("\n")
                start = heading.end()
                if heading[0].startswith("\\"):
                    title = heading[1] or heading[2]
                    role = _role(title) if title else path_role


def _overlap(a, b):
    terms, numbers = a.terms & b.terms, a.numbers & b.numbers
    return len(numbers), len(terms) / max(1, min(len(a.terms), len(b.terms))), len(terms)


def _anchor(p, values):
    return next(
        (m.start() for m in _NUMBER.finditer(p.text) if "." in m[1] and _value(m) in values), 0
    )


def _repeated(paragraphs):
    # Look both for retold series (different words, same estimates) and
    # repeated argument vocabulary (e.g. the conclusion drops the estimates).
    groups = {role: [] for role in _SUMMARIES}
    for p in paragraphs:
        if p.role in groups and len(groups[p.role]) < 24:
            groups[p.role].append(p)
    found = []
    for a, b in (("abstract", "opening"), ("abstract", "closing"), ("opening", "closing")):
        best = None
        for first in groups[a]:
            for second in groups[b]:
                n, fraction, count = _overlap(first, second)
                if n < 2 and (count < 4 or fraction < 0.32):
                    continue
                score = n, fraction, count
                if not best or score > best[0]:
                    best = score, first, second
        if best:
            _, first, second = best
            values = sorted(first.numbers & second.numbers)[:12]
            found.append(
                dict(
                    shared_values=values,
                    passages=[p.passage(_anchor(p, values)) for p in (first, second)],
                )
            )
    return found


def _candidate(paragraphs, name, query):
    selected = None
    for p in paragraphs:
        if p.role in {"limits", "design"} or "&" in p.text:
            continue
        matches = list(query.finditer(p.text))
        if not matches:
            continue
        strongest = max(matches, key=lambda m: len(m[0]))
        rank = (
            name == "effect_or_equivalence" and p.role == "results",
            p.role in _SUMMARIES,
            bool(p.numbers),
            min(len(matches), 3),
            len(strongest[0]),
        )
        if not selected or rank > selected[0]:
            selected = rank, p, strongest.start()
    return selected


def _counterpart(paragraphs, claim, name, excerpt):
    evidence = [p for p in paragraphs if p is not claim and p.role not in _SUMMARIES]
    if not evidence:
        return
    effect = name == "effect_or_equivalence"
    if effect:
        candidates = [
            p for p in evidence if p.role in {"limits", "design"} and _LIMIT.search(p.text)
        ]
    else:
        candidates = [p for p in evidence if p.role in {"results", "body"} and p.numbers]
    local = {_value(m) for m in _NUMBER.finditer(excerpt)}

    def rank(p):
        n, fraction, _ = _overlap(claim, p)
        return (effect and p.role == "limits", len(p.numbers & local), n, fraction)

    other = max(candidates or evidence, key=rank)
    if effect and (limit := _LIMIT.search(other.text)):
        return other.passage(limit.start())
    if not any(_overlap(claim, other)):
        return  # No shared terms or values. Do not attach an arbitrary result.
    return other.passage(_anchor(other, local or claim.numbers))


def _questions(paragraphs):
    probes = []
    # One example per question keeps the number of reverse lookups linear.
    for name, query in _QUERIES.items():
        candidate = _candidate(paragraphs, name, query)
        if not candidate:
            continue
        _, claim, anchor = candidate
        passages = [claim.passage(anchor)]
        other = _counterpart(paragraphs, claim, name, passages[0]["excerpt"])
        if other:
            passages.append(other)
        probes.append(dict(question=name, passages=passages))
    return probes


def argument_comparisons(rows):
    """Compare masked, authorized source excerpts. Callers retain their source revision."""
    paragraphs = list(_paragraphs(rows))
    return dict(shared_results=_repeated(paragraphs), inference_checks=_questions(paragraphs))
