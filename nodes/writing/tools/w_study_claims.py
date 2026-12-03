"""Locate statements about study conduct across the actual output. Reviewers judge their scope."""
from __future__ import annotations

import re
from pathlib import Path

_TOPICS = {
    "registration_and_timing": re.compile(
        r"\b(?:pre[\s‐‑-]*(?:regist(?:er(?:ed|ing)?|ration)|specifi(?:ed|cation))|registered report|"
        r"(?:frozen|locked|time[ -]?stamped) (?:protocol|plan)|design draft|(?:protocol|plan) (?:was |is )?"
        r"(?:frozen|locked|a draft)|not (?:formally )?frozen)\b|预注册|预先(?:登记|指定)|方案草案|(?:未|已)冻结", re.I),
    "independent_validation": re.compile(
        r"\bindependent(?:ly)? (?:replicat\w*|validat\w*|reproduc\w*)|held[ -]out (?:data|set|test)|独立(?:复现|验证)|留出(?:数据|测试)", re.I),
}


def topics(text: str) -> list[str]:
    return [key for key, pattern in _TOPICS.items() if pattern.search(text)]


def study_passages(pages: list[str]) -> dict:
    groups = {}
    for number, page in enumerate(pages, 1):
        text = " ".join(page.split())
        for key, pattern in _TOPICS.items():
            for match in pattern.finditer(text):
                start, end = max(0, match.start()-100), min(len(text), match.end()+145)
                entries = groups.setdefault(key, [])
                if entries and entries[-1]["page"] == number and start <= entries[-1]["end"]:
                    start = entries[-1]["start"]
                    entries.pop()
                entries.append({"page": number, "start": start, "end": end, "text": text[start:end]})
    return groups


def protocol_source_candidates(root):
    """Navigation among supplied study records; a filename never establishes registration."""
    import os
    from core.secrets import is_sensitive_path

    candidates = []
    for directory in ("sources", "plan"):
        base = root / directory
        if not base.is_dir() or base.is_symlink():
            continue
        for current, children, files in os.walk(base):
            children[:] = [name for name in children if not name.startswith(".")
                           and name not in {"node_modules", "__pycache__"}]
            for name in files:
                path = Path(current) / name
                if (path.suffix.lower() not in {".md", ".txt", ".pdf", ".json", ".yaml", ".yml", ".tex"}
                        or not re.search(r"prereg|pre[-_]reg|registration|protocol|analysis[-_ ]plan|预注册|研究方案", name, re.I)):
                    continue
                if path.is_file() and path.resolve().is_relative_to(root) and not is_sensitive_path(path):
                    candidates.append(path.relative_to(root).as_posix())
    return sorted(candidates)


def protocol_openings(root, candidates, files_read):
    """Give the author the original scope and qualifications beside the source path."""
    consulted = {str(path) for path in files_read}
    openings = []
    for relative in sorted(candidates, key=lambda name: str(root / name) not in consulted):
        path = root / relative
        if path.suffix.lower() not in {".md", ".txt", ".tex", ".yaml", ".yml", ".json"}:
            continue
        try:
            if not path.resolve().is_relative_to(root):
                continue
            with path.open(encoding="utf-8-sig", newline="") as stream:
                prefix = stream.read(641)
        except (OSError, UnicodeError):
            continue
        if "\x00" in prefix:
            continue
        excerpt = prefix[:640]
        if excerpt.strip():
            openings.append({"path": relative, "opening": excerpt, "from_line": 1,
                             "excerpt_truncated": len(prefix) > len(excerpt)})
        if len(openings) == 4:
            break
    return openings
