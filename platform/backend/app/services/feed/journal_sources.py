"""Resolve journal files against the selected harness, including installed layouts."""
from __future__ import annotations

import os
from pathlib import Path

from app.config import settings


def journal_file(name: str, override: str = "") -> Path | None:
    configured = os.environ.get(override, "").strip() if override else ""
    if configured:
        return Path(configured).expanduser()
    from app.launcher import find_the_harness

    root = Path(settings.harness_root).expanduser() if settings.harness_root else find_the_harness()
    return root / "docs" / name if root else None


def domain_map() -> Path | None:
    return journal_file("xiaohongshu_journal_map.tsv", "HARNESS_JOURNAL_DOMAIN_MAP")
