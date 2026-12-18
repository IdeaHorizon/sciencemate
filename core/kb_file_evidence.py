"""Bind ordinary project evidence at research-state save time, not at later projection.

Store a digest and a project-relative locator, never arbitrary file contents. A
digest certifies bytes only. Missing, changed or unpinned files cannot be used
to certify a verdict, and cannot be silently replaced by the latest copy.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from core.project_workspace import ordinary_workspace_file, resolve_tool_path

_MAX_FILE_BYTES = 16 * 1024 * 1024
_MAX_SOURCES = 64


def _observe(root: Path, path: Path) -> dict | None:
    if not ordinary_workspace_file(root, path, source=True):
        return None
    if not path.is_file() or not 0 < path.stat().st_size <= _MAX_FILE_BYTES:
        return None
    with path.open("rb") as f:
        before = os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            return None
        data = f.read(_MAX_FILE_BYTES + 1)
        after = os.fstat(f.fileno())
    if (
        len(data) > _MAX_FILE_BYTES
        or len(data) != before.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_ctime_ns != after.st_ctime_ns
    ):
        return None
    return {
        "project_path": path.relative_to(root).as_posix(),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def pin_project_files(state, rows: list[dict]) -> dict[str, dict]:
    worktree = getattr(state, "project_worktree", None)
    if not worktree:
        return {}
    root = Path(worktree).resolve()
    pins = {}
    seen = set()
    for row in rows:
        for ref in row.get("evidence") or []:
            if not isinstance(ref, str) or not ref.strip() or ref.strip() in seen:
                continue
            ref = ref.strip()
            if len(seen) >= _MAX_SOURCES:
                return pins
            seen.add(ref)
            try:
                if "__" in ref and state.artifact_head(ref) is not None:
                    continue
                path = resolve_tool_path(state, ref, write=False)
                if pin := _observe(root, path):
                    pins[ref] = pin
            except (ValueError, OSError, RuntimeError):
                # The original evidence reference remains in the author's row.
                continue
    return pins


def file_is_current(state, pin) -> bool:
    worktree = getattr(state, "project_worktree", None)
    if not worktree or not isinstance(pin, dict):
        return False
    try:
        root = Path(worktree).resolve()
        relative = Path(pin["project_path"])
        if relative.is_absolute() or ".." in relative.parts:
            return False
        return _observe(root, root / relative) == pin
    except (KeyError, ValueError, TypeError, OSError, RuntimeError):
        return False


def register_file_pin(state, pin: dict) -> str | None:
    """Project-only evidence reference. Never infer that it is a frozen artifact."""
    if not file_is_current(state, pin):
        return None
    path_digest = hashlib.sha256(pin["project_path"].encode()).hexdigest()
    record, _ = state.write_kb(
        "chunks",
        {
            "source": f"project-file:{path_digest}:{pin['sha256']}",
            "text": f"Project file reference only: {pin['project_path']} ({pin['bytes']} bytes)",
            "origin_file_pin": pin,
            "scope": "project",
            "created_by_role": "agent_auto",
            "created_by_run_id": state.run_id,
            "created_by_node_type": state.node_type,
        },
    )
    return record["id"]


def pin_artifacts(state, rows: list[dict]) -> dict[str, dict]:
    """Record exact identities of native sources before the author saves a judgment."""
    refs = dict.fromkeys(
        ref.strip()
        for row in rows
        for ref in row.get("evidence") or []
        if isinstance(ref, str) and ref.strip()
    )
    pins = {}
    for ref in list(refs)[:_MAX_SOURCES]:
        try:
            artifact = state.resolve_artifact_id(ref)
            if artifact and (head := state.artifact_head(artifact)):
                pins[ref] = {
                    "artifact_id": artifact,
                    "version": head.version,
                    "sha256": head.sha256,
                }
        except (ValueError, OSError, RuntimeError):
            continue
    return pins


def pinned_artifact_record(state, pin: dict) -> dict | None:
    """An unchanged ledger head alone does not establish the bytes still match."""
    from core.ledger import sha256_text, workspace_store
    from shared.lib.artifact_text import artifact_text

    artifact = pin.get("artifact_id")
    if not artifact:
        return None
    if callable(getattr(state, "artifact_head", None)):
        head = state.artifact_head(artifact)
        read = state.read_artifact
    elif getattr(state, "project_worktree", None):
        store = workspace_store(state.project_worktree)
        head, read = store.head(artifact, include_saves=False), store.record
    else:
        return None
    if not head or head.version != pin.get("version") or head.sha256 != pin.get("sha256"):
        return None
    record = read(artifact)
    if not record or record.get("version") != head.version:
        return None
    return record if sha256_text(artifact_text(record)) == head.sha256 else None
