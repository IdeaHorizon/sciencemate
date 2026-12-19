"""Bounded character offsets for finding evidence beyond a report's first window."""

from __future__ import annotations

import re
from collections import deque

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+([^\r\n]{1,32})", re.MULTILINE)
# Writing's reading copy concatenates the entry point and then its sources.
# An \input in the first window may point to prose much later in that copy.
_TEX_SOURCE = re.compile(r"^% === source: ([^\r\n]+\.tex) ===\r?$", re.MULTILINE)
_TEX_SECTION = re.compile(
    r"^[ \t]*\\(?:section\*?(?:\[[^]\r\n]*\])?\{([^}\r\n]{1,32})|begin\{(abstract)\})",
    re.MULTILINE,
)
_SIGNAL = re.compile(
    r"(?<![a-z0-9_])(?:not[ _-]run|failed|missing|skipped|unverified"
    r"|limitations?|gaps?)(?![a-z0-9_])"
    r"|未执行|未运行|未核验|失败|缺失|缺口|局限|跳过",
    re.IGNORECASE,
)


def _sample(entries):
    """Keep the beginning and end even for reports with thousands of matching rows."""
    first = []
    last = deque(maxlen=4)
    count = 0
    for entry in entries:
        count += 1
        if count <= 4:
            first.append(entry)
        else:
            last.append(entry)
    return [*first, *last], count


def _section_index(text, kind):
    if kind == "manuscript":
        files, count = _sample(
            {"offset": m.start(), "title": m[1].rsplit("/", 1)[-1][-32:]}
            for m in _TEX_SOURCE.finditer(text)
        )
        if count > 1:
            return files, count
        sections, count = _sample(
            {"offset": m.start(), "title": (m[1] or m[2]).strip()}
            for m in _TEX_SECTION.finditer(text)
        )
        if count:
            return sections, count
    return _sample({"offset": m.start(), "title": m[1].strip()} for m in _HEADING.finditer(text))


def report_index(text: str, kind: str | None, end: int) -> dict | None:
    # Tables already have their own extraction path. Never copy rows into the index.
    if kind in {"raw_results", "clean_results", "review_critique"} or re.match(
        r'^\ufeff?\s*(?:\{|\[\s*(?:[\[{"\d-]|true|false|null))', text
    ):
        return None
    sections, section_count = _section_index(text, kind)

    def signals():
        # Include matches straddling the cutoff. Start at the row when short,
        # otherwise just before the keyword so that the next window contains it.
        for match in _SIGNAL.finditer(text, max(0, end - 16)):
            if match.end() <= end:
                continue
            start = max(0, match.start() - 200)
            offset = max(start, text.rfind("\n", start, match.start()) + 1)
            yield {"offset": offset, "marker": match[0]}

    markers, marker_count = _sample(signals())
    if not sections and not markers and kind != "experiment_log":
        return None
    return {
        "sections": sections,
        "section_count": section_count,
        "markers": markers,
        "marker_count": marker_count,
        "outside_window": [end, len(text)],
        "sampled": section_count > len(sections) or marker_count > len(markers),
    }
