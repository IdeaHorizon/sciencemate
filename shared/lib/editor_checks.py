"""Compare a candidate with the selected TeX sources, without opening or running them.

Protect literal non-prose and the inventory of printed estimates. A preserved
inventory says nothing about which group a value describes, the interpretation
of a formula, or the strength of a claim. Return actual passages to the author.
This is deliberately a restricted source comparison, not a TeX interpreter.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from itertools import zip_longest
from os.path import commonprefix

# Skip escaped control symbols before recognizing comments. Preserve offsets.
_COMMENTS = re.compile(r"\\verb\*?([^\sA-Za-z@])[^\r\n]*?\1|\\[^\r\n]|%[^\r\n]*")
_SPECIAL = re.compile(r"\\(?:[A-Za-z@]+\*?|[\s\S]?)|\$\$?|[{}^_#&]")
_ENV = re.compile(r"\\(begin|end)\s*\{([^{}\\]+)\}")
_SPACE = re.compile(r"\s*")
_TEXT_ENV = set(
    "document abstract frontmatter keywords keyword highlights figure figure* table table* "
    "center flushleft flushright itemize enumerate description quote quotation proof "
    "theorem lemma proposition definition corollary remark example discussion "
    "acknowledgments acknowledgements appendix appendices".split()
)
_TEXT = set(
    "title subtitle abstract keywords section subsection subsubsection chapter part paragraph "
    "subparagraph caption subcaption footnote emph textit textbf textnormal textrm textsc "
    "textsf underline mbox".split()
)
_REFERENCE = re.compile(r"(?:auto|eq|page|name|c|cpage|v)?refs?", re.I)
_MATH_END = {"$": "$", "$$": "$$", r"\(": r"\)", r"\[": r"\]"}
_INPUT = re.compile(r"\\(?:input|include|subfile)(?![A-Za-z@])\s*(?:\{([^{}]+)\}|([^\s{}]+))")
# Count signed decimals (including exponents), percentages and thousands.
# The hyphen in F-1, 2-3 or 2--3 is not a minus sign.
_NUMBER = re.compile(
    r"(?:(?<![A-Za-z0-9-])-|[+−])?(?:\d{1,3}(?:,\d{3})+(?!\d)|\d+)"
    r"(?:\.\d+)?(?:[eE][+−-]?\d+)?(?:[ \t~]*\\%|％|‰)?"
    r"|[+−-]?\.\d+(?:[eE][+−-]?\d+)?(?:[ \t~]*\\%|％|‰)?"
)
_PATH = re.compile(
    r"(?:\b[a-z]+://|(?<!\w)(?:\.{0,2}|~)/)[^\s{}\\<>]+"
    r"|(?<![\w./-])(?:[\w.-]+/)*[\w.-]+\.(?:tex|bib|cls|sty|pdf|e?ps|png|jpe?g|svg|"
    r"csv|tsv|json|ya?ml|txt|md|zip|dat|py|sh|exe|r)\b", re.I
)
_FORBIDDEN = re.compile(r"\^\^|[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def _end(text, start):
    """Return the position after a balanced brace group, ignoring escapes."""
    depth = 0
    for token in _SPECIAL.finditer(text, start + 1):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            if not depth:
                return token.end()
            depth -= 1
    raise ValueError("unclosed TeX argument")


def _args(text, start, *, prose=False, options_only=False):
    pos = start
    while True:
        i = _SPACE.match(text, pos).end()
        if text.startswith("[", i):
            pos = i + 1
            while pos < len(text) and text[pos] != "]":
                if text[pos] == "{":
                    pos = _end(text, pos)
                else:
                    pos += 2 if text[pos] == "\\" else 1
            if pos >= len(text):
                raise ValueError("unclosed TeX option")
            pos += 1
        elif not options_only and text.startswith("{", i):
            if prose:
                return i + 1
            pos = _end(text, i)
        else:
            return pos


def _opaque_end(text, start, closing):
    depth = 1
    for item in _SPECIAL.finditer(text, start):
        if item[0] == closing:
            return item.end()
        if item[0] in (r"\begin", r"\end"):
            env = _ENV.match(text, item.start())
            if env and env[2] == closing:
                depth += 1 if env[1] == "begin" else -1
                if not depth:
                    return env.end()
    raise ValueError("unclosed formula or protected TeX environment")


def _profile(raw):
    comments, verbatim = [], {}
    totals = defaultdict(Counter)

    def mask(m):
        if m[1]:
            verbatim[m.start()] = m.end()
            return r"\verb" + " " * (len(m[0]) - 5)
        if m[0].startswith("%"):
            comments.append(m[0])
            return " " * len(m[0])
        return m[0]

    text = _COMMENTS.sub(mask, raw)
    fixed, inline = [], []
    prose = list(text)

    def protect(i, j, kind="TeX command or argument"):
        fixed.append((kind, raw[i:j]))
        prose[i:j] = re.sub(r"[^\r\n]", " ", text[i:j])
        # A table, formula or preamble can live in a referenced .tex file.
        for match in _INPUT.finditer(text, i, j):
            name = (match[1] or match[2]).strip().split("/")[-1]
            key = "protected include" if locked or match.start() != i else "include"
            totals[key][name if name.lower().endswith(".tex") else name + ".tex"] += 1

    # Freeze the preamble except for literal title text, and table contents
    # except for captions. Unknown environments (including tabular, equations,
    # listings and manual bibliographies) are opaque.
    locked = "preamble" if re.search(r"\\begin\s*\{document\}", text) else ""
    groups = []
    row_end = -1
    i = 0
    while i < len(text):
        token = _SPECIAL.search(text, i)
        a = token.start() if token else len(text)
        if locked and text[i:a].strip():
            protect(i, a, locked)
        if not token:
            break
        cmd = token[0]
        i = token.end()
        name = cmd[1:].rstrip("*")
        if a in verbatim:
            i = verbatim[a]
            protect(a, i, "verbatim text")
        elif cmd in _MATH_END:
            i = _opaque_end(text, i, _MATH_END[cmd])
            if locked or cmd in ("$$", r"\[") or _INPUT.search(text, a, i):
                protect(a, i, "display formula or protected content")
            else:
                totals["inline formula"][raw[a:i]] += 1
                inline.append((a, i))
        elif cmd in (r"\)", r"\]"):
            raise ValueError("unmatched formula delimiter")
        elif env := _ENV.match(text, a):
            i = env.end()
            if env[1] == "begin" and env[2] not in _TEXT_ENV:
                i = _opaque_end(text, i, env[2])
                protect(a, i, "table, equation or protected environment")
            else:
                if env[1] == "begin" and env[2] in ("figure", "figure*", "table", "table*"):
                    i = _args(text, i, options_only=True)
                protect(a, i, "environment")
                if env[2] == "document":
                    locked = "" if env[1] == "begin" else "after document"
                elif env[2] in {"table", "table*"}:
                    locked = "table" if env[1] == "begin" else ""
        elif cmd == "}":
            if not groups:
                raise ValueError("unmatched closing brace")
            locked = groups.pop()
            protect(a, i)
        elif cmd == "&":
            # A referenced .tex file can be just rows, with its tabular
            # environment in the entry. Preserve text cells as well as numbers.
            if a >= row_end:
                j = text.find("\n", i)
                row_end = len(text) if j < 0 else j
                protect(text.rfind("\n", 0, a) + 1, row_end, "table row")
        elif cmd == "{" or name in _TEXT:
            if cmd != "{":
                i = _args(text, i, prose=True)
                if text[i - 1] != "{":
                    raise ValueError("expected a braced text argument")
            groups.append(locked)
            if (locked == "preamble" and name in {"title", "subtitle", "abstract", "keywords"}
                    or locked == "table" and name in {"caption", "subcaption"}):
                locked = ""
            protect(a, i)
        elif not locked and cmd in (r"\%", r"\&", r"\$", r"\_", r"\#", r"\,", r"\ "):
            continue  # Ordinary escaped punctuation, not a new control word.
        elif not locked and ("cite" in name.lower() or _REFERENCE.fullmatch(name)):
            i = _args(text, i)
            if not text[a:i].endswith("}"):
                raise ValueError("expected a braced reference")
            totals["citation or reference"][raw[a:i]] += 1
            inline.append((a, i))
        else:
            if name in {"input", "include", "subfile"}:
                pos = _SPACE.match(text, i).end()
                if not text.startswith("{", pos):
                    i = text.find("\n", pos)
                    i = len(text) if i == -1 else i
            elif name in {"def", "edef", "xdef", "gdef"}:
                body = text.find("{", i)
                if body < 0:
                    raise ValueError("unsupported TeX definition")
                i = _end(text, body)
            elif not locked and name in {
                "let", "catcode", "csname", "write",
                "openin", "openout", "read", "directlua", "special", "verb",
            }:
                raise ValueError("dynamic TeX in editable text")
            if name and name[0].isalpha():
                i = _args(text, i)
            if name in ("label", "bibitem", "includegraphics", "url", "href") and text[i-1] != "}":
                raise ValueError(f"expected a braced {name} argument")
            protect(a, i, f"TeX command {cmd[:36]}")
    if groups:
        raise ValueError("unclosed TeX text argument")

    visible = "".join(prose)
    # Do not make citation keys or formula literals available for reuse as
    # ordinary prose estimates. Keep them visible in the sentence excerpts.
    for a, i in inline:
        prose[a:i] = " " * (i - a)
    totals["number"].update(
        re.sub(r"[ \t~,]", "", m[0]).replace("−", "-") for m in _NUMBER.finditer("".join(prose))
    )
    totals["path"].update(m[0].rstrip(".,;:)") for m in _PATH.finditer(visible))
    return fixed, comments, visible, totals


# Find passages for review, never rate or accept an edit by word choice.
_QUALIFIER = re.compile(
    r"\b(?:no|not|never|only|unless|if|without|except|cannot|may|might|could|"
    r"limited|uncertain\w*|conditional\w*|under|within)\b|n['’]t\b"
    r"|不|未|无|仅|除非|可能|条件|局限|限制|若|尚|缺少", re.I
)
_BOUNDARY = re.compile(r"[。！？!?]|\.(?=\s|$)|\n[ \t\r]*\n")


def _sentences(text):
    start, line = 0, 1
    for boundary in _BOUNDARY.finditer(text + "\n\n"):
        raw = text[start:boundary.end()]
        if raw.strip():
            lead = raw[:len(raw) - len(raw.lstrip())]
            yield " ".join(raw.split()), line + lead.count("\n")
        line += raw.count("\n")
        start = boundary.end()


def _changes(path, before, after):
    old, new = list(_sentences(before)), list(_sentences(after))
    # Bound sequence alignment even for pathological repeated one-word rows.
    if max(len(old), len(new)) <= 800:
        diff = SequenceMatcher(None, [x[0] for x in old], [x[0] for x in new])
        spans = diff.get_opcodes()
    else:
        spans = [("replace", 0, len(old), 0, len(new))]
    for op, a, b, c, d in spans:
        if op == "equal":
            continue
        for (left, ln), (right, rn) in zip_longest(old[a:b], new[c:d], fillvalue=("", None)):
            if left == right:
                continue
            review = []
            if _QUALIFIER.findall(left.casefold()) != _QUALIFIER.findall(right.casefold()):
                review.append("qualification")
            if re.search(r"\d|\$|\\\(", left + right):
                review.append("quantity or formula")
            if "\\" in left + right:
                review.append("source context")
            if not left or not right:
                review.append("addition" if right else "omission")
            width = max(len(left), len(right))
            start = min(max(0, width - 230), max(0, len(commonprefix([left, right])) - 75))
            yield dict(
                path=path, before_line=ln, after_line=rn, review=review or ["meaning"],
                before=left[start:start + 230], after=right[start:start + 230],
                excerpted=width > 230,
            )


def compare(original: dict[str, str], candidate: dict[str, str], *, mode: str) -> dict:
    """Return bounded literal conflicts and review excerpts, never a factual verdict."""
    report = dict(blocked=[], concerns=[], changes=[], change_count=0, truncated=False)
    blocked, concerns = report["blocked"], report["concerns"]
    if mode not in ("copyedit", "substantive", "developmental"):
        blocked.append("Unsupported editing mode")
        return report
    if (not isinstance(original, dict) or not isinstance(candidate, dict)
            or not 0 < len(original) <= 256 or original.keys() != candidate.keys()):
        blocked.append("Use the exact set of original TeX files")
        return report
    for files in (original, candidate):
        size = 0
        for path, text in files.items():
            if (not isinstance(path, str) or len(path) > 512 or not path.lower().endswith(".tex")
                    or any(p in ("", ".", "..") for p in path.split("/"))
                    or re.search(r"[\\:\x00-\x1f]", path) or _FORBIDDEN.search(path)
                    or not isinstance(text, str)):
                blocked.append("Expected relative TeX file names and UTF-8 source text")
                return report
            size += len(text)
            if size > 240_000 or _FORBIDDEN.search(text):
                blocked.append("Source exceeds the comparison limit or contains unsafe control characters")
                return report

    old, new = defaultdict(Counter), defaultdict(Counter)
    samples, includes = defaultdict(list), defaultdict(set)
    if original == candidate:
        return report
    for path in sorted(original):
        if not candidate[path].strip() and original[path].strip():
            blocked.append(f"{path[:100]} was emptied")
            continue
        try:
            fixed, comments, before, source = _profile(original[path])
            if candidate[path] == original[path]:
                revision = source
            else:
                edited, notes, after, revision = _profile(candidate[path])
        except ValueError as error:
            blocked.append(f"{path[:100]} has {error}")
            continue
        for kind in source:
            old[kind].update(source[kind])
        for kind in revision:
            new[kind].update(revision[kind])
        includes[path.split("/")[-1]].update(source.get("include", ()))
        if candidate[path] == original[path]:
            continue
        if comments != notes:
            blocked.append(f"{path[:100]} changed TeX comments")
        if fixed != edited:
            x, y = next((x, y) for x, y in zip_longest(fixed, edited) if x != y)
            blocked.append(f"{path[:100]} changed protected {(y or x)[0]}")
        for row in _changes(path, before, after):
            report["change_count"] += 1
            key = row["review"][0]
            if len(samples[key]) < 16:
                samples[key].append(row)

    protected = set(old["protected include"])
    pending = list(protected)
    while pending:
        nested = includes[pending.pop()] - protected
        protected.update(nested)
        pending.extend(nested)
    for path in sorted(original):
        if candidate[path] != original[path] and path.split("/")[-1] in protected:
            blocked.append(f"{path[:100]} supplies protected TeX content")
    for kind in ("citation or reference", "inline formula", "number", "path"):
        added, removed = new[kind] - old[kind], old[kind] - new[kind]
        unknown = next((value for value in added if value not in old[kind]), None)
        if unknown or (added and (removed or mode == "copyedit" or kind in ("citation or reference", "path"))):
            value = unknown or next(iter(added))
            blocked.append(f"New or substituted {kind} {value[:80]}")
        elif added:
            concerns.append(f"Check repeated uses of an existing {kind} against its original context.")
        if not removed:
            continue
        lost = None
        if mode == "copyedit" or kind == "citation or reference":
            lost = next(iter(removed))
        elif kind == "inline formula":
            lost = next((value for value in removed if value not in new[kind]
                         and re.search(r"[=<>]|\\(?:frac|sum|int|prod|le|ge|ne)", value)), None)
        if lost:
            blocked.append(f"Removed protected {kind} {lost[:80]}")
        else:
            concerns.append(f"Check {sum(removed.values())} omitted {kind} occurrence(s) for lost evidence.")
    if "qualification" in samples:
        concerns.append("Check changed conditions, negation, uncertainty and scope against the source.")
    if "quantity or formula" in samples:
        concerns.append("Verify value-to-group assignments, units, directions and denominators in context.")
    if report["change_count"]:
        concerns.append("Compare the full draft for factual support, omitted limits and changes to the inference.")
    if len(blocked) > 8:
        report["truncated"] = True
        del blocked[8:]
    while len(json.dumps(report)) > 9600:
        report["truncated"] = True
        blocked.pop()
    # Budget even JSON-escaped Chinese excerpts. Keep examples of distinct
    # concerns first, then use remaining space for additional changed passages.
    order = ("qualification", "quantity or formula", "omission", "addition", "source context", "meaning")
    remaining = 9600 - len(json.dumps(report))
    for group in zip_longest(*(samples[key] for key in order)):
        for row in group:
            if row is not None and (cost := len(json.dumps(row)) + 2) <= remaining:
                report["changes"].append(row)
                remaining -= cost
    report["truncated"] |= len(report["changes"]) < report["change_count"]
    return report
