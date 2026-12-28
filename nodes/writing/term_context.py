"""Locate paired definitions for a human or model to interpret in the actual paper."""

from __future__ import annotations

import re
from collections import defaultdict

_LABEL = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9-]{1,11}(?![A-Za-z0-9_-])")
_HEADING = re.compile(r"\\(?:title|(?:sub)*section|paragraph|caption)\*?\s*\{[^{}]{0,90}$")


def definition_passages(sources):
    """Juxtapose independent uses of the same label. No automatic equivalence verdict."""
    found = defaultdict(dict)
    for path, source in sources:
        for match in _LABEL.finditer(source):
            if "--" in match[0] or match[0].endswith("-"):
                continue
            start, end = match.span()
            before = source[max(0, start - 120) : start]
            after = source[end : end + 200]
            if _HEADING.search(before):
                kind = "heading_or_caption"
            elif before.rstrip().endswith(("(", "（")) and after.lstrip().startswith((")", "）")):
                kind = "parenthetical_label"
            elif after.lstrip().startswith(("(", "（", "=", ":", "：")):
                kind = "definition_candidate"
            else:
                continue
            # Include the actual steps after a heading, not just its title.
            places = found[match[0]]
            if len(places) < 8:
                left = 36 if kind == "heading_or_caption" else 105
                prefix = before[-left:].rsplit("\n\n", 1)[-1]
                suffix = after[:185].split("\n\n", 1)[0]
                excerpt = " ".join((prefix + match[0] + suffix).split())
                places.setdefault(excerpt, dict(source=path, offset=start, use=kind, excerpt=excerpt))

    def rank(places):
        kinds = {p["use"] for p in places}
        return ("heading_or_caption" in kinds, len(kinds), len({p["source"] for p in places}))

    groups = []
    for label, places in found.items():
        if len(places) < 2:
            continue
        first = {}
        for place in places.values():
            first.setdefault(place["use"], place)
        rest = [p for p in places.values() if p not in first.values()]
        samples = [*first.values(), *rest][:3]
        groups.append({"label": label, "passages": samples})
    return sorted(groups, key=lambda g: rank(g["passages"]), reverse=True)[:4]
