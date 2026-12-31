"""Optional file dependencies of a project lesson. Only content digests persist.

The worktree and current reader's permission are checked on *every* lookup,
including cache hits. Neither a path from MEMORY.md nor a previous read is
an authority to open a file. This module never projects file bytes.
"""

from __future__ import annotations

from pathlib import Path

from core.project_file_evidence import ProjectFiles

MAX_FILES = 8
Pins = tuple[tuple[str, str], ...]


def _observe(state, names, *, writing=False):
    """One observation per distinct locator. Only the project coordinate is durable."""
    seen = {}
    reader = ProjectFiles(state)
    for name in names:
        if name in seen:
            continue
        seen[name] = None
        try:
            relative = Path(name.removeprefix("project/"))
            if relative.anchor or ".." in relative.parts or not relative.parts:
                continue
            if relative.as_posix().casefold() == "memory.md":
                continue
            path = reader.root / relative
            observation = reader.observe(path, cached=True)
            if not observation:
                continue
            value = observation["sha256"]
            if writing:
                # Collaborative reads already pin a byte version. Do not silently
                # certify a replacement that the author has never seen.
                hooks = getattr(state, "hook_state", None) or {}
                if (hooks.get("_research_file_versions") or {}).get(str(path), value) != value:
                    continue
            seen[name] = value
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            continue
    return seen


def pin(state, files) -> Pins:
    if not isinstance(files, (list, tuple)) or not 1 <= len(files) <= MAX_FILES:
        raise ValueError("Invalid source list")
    names = set()
    for raw in files:
        if not isinstance(raw, str) or not raw.strip() or len(raw) > 512:
            raise ValueError("Invalid source path")
        path = Path(raw.removeprefix("project/"))
        if path.anchor or ".." in path.parts or not path.parts:
            raise ValueError("Invalid project coordinate")
        names.add("project/" + path.as_posix())
    observed = _observe(state, sorted(names), writing=True)
    if not all(observed.values()):
        raise ValueError("Cannot pin source")
    return tuple(observed.items())


def validity(state, entries) -> dict[str, str]:
    """One common decision for cache generation, lookup and delivery."""
    # A withdrawal's evidence is historical. It cannot reactivate the old
    # claim and must not cause reads on behalf of a retired entry.
    pins = {entry.entry_id: entry.source_pins for entry in entries
            if entry.source_pins and entry.change not in ("retract", "retire", "invalid")}
    if not pins:
        return {}
    current = _observe(state, (path for files in pins.values() for path, _ in files))
    reasons = {}
    for entry_id, files in pins.items():
        if any(not current[path] for path, _ in files):
            reasons[entry_id] = "source_unavailable"
        elif any(current[path] != digest for path, digest in files):
            reasons[entry_id] = "source_changed"
    return reasons
