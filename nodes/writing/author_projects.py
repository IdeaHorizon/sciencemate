"""Find a manuscript's editor from its accepted owner and completed project selection."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

from nodes.writing.work_owner import effective_scope, load_owner, stopped_author_result
from shared.lib.scientific_assessments import actual_child


@dataclass
class _Cursor:
    offset: int = 0
    mtime: int = 0
    project: tuple[str, str] | None = None
    lock: Lock = field(default_factory=Lock)


@lru_cache(maxsize=256)
def _cursor(path: Path, device: int, inode: int) -> _Cursor:
    return _Cursor()


def _read_configuration(path, *, journal):
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        cursor = _cursor(path, info.st_dev, info.st_ino)
        with cursor.lock:
            return _scan(stream, cursor, info, journal)


def _scan(stream, cursor, info, journal):
    if cursor.offset == info.st_size and cursor.mtime == info.st_mtime_ns:
        return cursor.project
    if cursor.offset >= info.st_size:
        cursor.offset, cursor.project = 0, None
    stream.seek(cursor.offset)
    for line in stream:
        if not line.endswith(b"\n"):
            break  # A concurrent append has not finished its record.
        cursor.offset += len(line)
        if b"configure_manuscript_project" not in line[:512]:
            continue
        try:
            row = json.loads(line)
            if journal:
                if row.get("key", "").split("|", 1)[0] != "configure_manuscript_project":
                    continue
            elif row.get("event") != "tool_result" or row.get("name") != "configure_manuscript_project":
                continue
            result = json.loads(row["content"])
            if (
                result.get("status") == "success"
                and isinstance(result.get("working_root"), str)
                and isinstance(result.get("main_tex"), str)
            ):
                cursor.project = (result["working_root"], result["main_tex"])
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    cursor.mtime = info.st_mtime_ns
    return cursor.project


def _configuration(run_directory):
    # Read only newly appended bytes. Older runs sometimes retained only the
    # native transcript receipt, even when a partial tool-result journal exists.
    journal = run_directory / "tool_results.jsonl"
    if journal.is_file():
        result = _read_configuration(journal, journal=True)
        if result is not None:
            return result
    return _read_configuration(run_directory / "transcript.jsonl", journal=False)


def _author_options_with_scope(parent):
    """Internal author list preserving each author's effective scope."""
    if not parent.project_worktree or not parent.session_id or parent.node_type != "_orchestrator":
        return []
    from shared.tools.run_node import run_has_live_executor

    project = Path(parent.project_worktree).resolve()
    rows = []
    for path in sorted(parent.root.parent.glob("*/writing_owner.json")):
        run = path.parent.name
        if path.parent.resolve().parent != parent.root.parent.resolve() or not actual_child(
            parent, run, node_type="writing"
        ):
            continue
        child = SimpleNamespace(
            root=path.parent,
            run_id=run,
            project_id=parent.project_id,
            session_id=parent.session_id,
            node_type="writing",
        )
        try:
            owner = load_owner(child)
            scope = effective_scope(child, owner) if owner else ""
            if not owner or scope not in {"complete_manuscript", "standalone_document"}:
                continue
            config = _configuration(path.parent)
            option = {
                "author_run_id": run,
                "active": run_has_live_executor(run),
                "task_identity": {k: v for k, v in owner["accepted"]["task_identity"].items() if v},
            }
            stopped = stopped_author_result(parent, run)
            if stopped:
                option["resume_unavailable"] = stopped["cause"]
            if config:
                working = (project / config[0]).resolve()
                entry = (working / config[1]).resolve()
                if working.is_relative_to(project) and entry.is_relative_to(working) and entry.is_file():
                    option.update(
                        working_root=working.relative_to(project).as_posix(),
                        main_tex=entry.relative_to(working).as_posix(),
                    )
            rows.append((scope, option))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            continue
    return rows


def author_options(parent):
    """List this coordinator's actual complete writers, even before a registered export."""
    return [option for _scope, option in _author_options_with_scope(parent)]


def selected_author(parent, inputs, requested, identity):
    """Select an existing author only when scope and working directory both match."""
    plan = inputs.get("writing_work") or {}
    wanted_scope = plan.get("scope") if isinstance(plan, dict) else None
    edit_target = plan.get("edit_target") if isinstance(plan, dict) else None
    if not edit_target and wanted_scope not in {"complete_manuscript", "standalone_document"}:
        return requested, None
    paths = [edit_target] if edit_target else plan.get("material_paths")
    if not isinstance(paths, list) or not paths:
        return requested, None
    project = Path(parent.project_worktree).resolve()
    selected = set()
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            path = (project / raw).resolve()
            if path.is_relative_to(project) and (path.is_dir() or (edit_target and path.is_file())):
                selected.add(path.relative_to(project).as_posix())
        except (OSError, RuntimeError, ValueError):
            continue
    if not selected:
        return requested, None
    matches = [
        option
        for scope, option in _author_options_with_scope(parent)
        if option.get("working_root") and (
            (option["working_root"] in selected and (edit_target or scope == wanted_scope))
            or (edit_target and (Path(option["working_root"]) / option["main_tex"]).as_posix() in selected))
    ]
    if not matches:
        return requested, None

    def refused(code, message):
        return None, {
            "status": "error",
            "error_code": code,
            "error": message,
            "writing_authors": matches,
            "new_child_dispatched": False,
        }

    if requested == "fresh":
        if any(row["active"] for row in matches):
            return refused(
                "fresh_target_still_running", "An active author is editing the selected manuscript project."
            )
        return requested, None
    if requested:
        if any(row["author_run_id"] == requested for row in matches):
            if any(row["active"] and row["author_run_id"] != requested for row in matches):
                return refused(
                    "resume_target_still_running",
                    "Another live author is using this selected manuscript project.",
                )
            return requested, None
        return refused(
            "writing_author_project_mismatch",
            "The selected editor and manuscript project belong to different Writing runs.",
        )
    if identity:
        from shared.tools.run_node import task_identity_mismatch

        eligible = [row for row in matches if not task_identity_mismatch(row["task_identity"], identity)]
        if not eligible:
            return refused(
                "resume_task_identity_mismatch",
                "The selected manuscript's editor belongs to a different task contract.",
            )
    else:
        eligible = matches
    if len(eligible) != 1 or (not identity and eligible[0]["task_identity"]):
        return refused(
            "writing_author_selection_required",
            "Select the intended original resume_run_id and its task identity, or explicitly request fresh.",
        )
    if any(row["active"] and row["author_run_id"] != eligible[0]["author_run_id"] for row in matches):
        return refused(
            "resume_target_still_running", "Another live author is using this selected manuscript project."
        )
    return eligible[0]["author_run_id"], None
