"""Freeze a complete, editable TeX manuscript and bounded project sources for Editor."""

from __future__ import annotations

import hashlib
import re
import tempfile
from itertools import islice
from pathlib import Path

from core.project_workspace import checked_output_path
from core.secrets import is_sensitive_path, redact
from core.side_effect_contract import promised_read_only
from core.tool_call_cache import note_mutation
from shared.lib.source_text import media_type, source_text

from . import work_owner
from .tools.w_claims import _mask_comments, _resolve_source
from .tools.w_common import checked_write_path, paper_dir, worktree_root
from .tools.w_project import project_spec
from .tools.w_reading_copy import _template_without_draft

_MAX_CHARS = 120_000
_MAX_FILES = 128
_EVIDENCE = 25_000
_SAMPLES = 10_000
_TEXT = {".txt", ".md", ".rst"}
_EVIDENCE_TYPES = _TEXT | {
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".dat",
    ".py",
    ".r",
    ".m",
    ".yaml",
    ".yml",
}
_SAMPLE_TYPES = _TEXT | {".tex"}
_INCLUDE = re.compile(
    r"\\\\|\\(?:end\s*\{document\}|endinput\b)|"
    r"\\(input|include|subfile|includeonly|subfileinclude|InputIfFileExists|"
    r"(?:sub)?(?:import|includefrom|inputfrom))(?![A-Za-z@])\s*"
    r"(?:\{([^{}]*)\}|([^\s%{}]+))?"
)


def _assignment(state, mode=None):
    if state.node_type != "writing" or not worktree_root(state) or promised_read_only(state):
        raise ValueError("Editor requires a writable Writing project")
    inputs = state.hook_state.get("node_inputs") or {}
    owner = work_owner.load_owner(state)
    if owner:
        original = owner["accepted"]["original_node_inputs"]
        scope = work_owner.effective_scope(state, owner)
    else:
        original = inputs
        scope = (inputs.get("writing_work") or {}).get("scope")
    delta = inputs.get("writing_revision_delta") or {}
    if scope != "complete_manuscript":
        raise ValueError("Editor requires a complete manuscript assignment")
    requested = None
    for item in (original, inputs, delta):
        plan = item.get("writing_work") or {}
        if (
            item.get("read_only")
            or plan.get("read_only")
            or plan.get("scope") not in (None, "complete_manuscript")
        ):
            raise ValueError("The assigned scope does not allow editing the whole manuscript")
        requested = plan.get("editing_mode", requested)
    if requested == "off" or (mode and requested and requested != mode):
        raise ValueError("The editing mode is outside the current assignment")
    return original, delta


def _safe_name(root, path):
    if not path.is_relative_to(root) or path == root:
        raise ValueError("Source outside the selected project")
    local = path.relative_to(root)
    if (
        any(p.startswith(".") or p in {"__pycache__", "node_modules"} for p in local.parts)
        or is_sensitive_path(path)
        or redact(local.as_posix()) != local.as_posix()
        or path.resolve() != path
    ):
        raise ValueError("Private or redirected source")
    return local.as_posix()


def _editable(state, path):
    if (
        _resolve_source(state, str(path)) != path
        or checked_output_path(path) != path
        or checked_write_path(state, path) != path
    ):
        raise ValueError("Manuscript file is not editable")


def _directives(text):
    return [m for m in _INCLUDE.finditer(_mask_comments(text)) if m[0] != r"\\"]


def _includes(text):
    # Use the same literal commands as the author's structure view. Its preview
    # may silently omit sensitive includes, which a complete editable copy cannot.
    for match in _directives(text):
        if not match[1]:
            break  # Nothing after endinput or the end of the document is selected.
        arg = (match[2] or match[3] or "").strip()
        if (
            match[1] not in {"input", "include", "subfile"}
            or not arg
            or any(c in arg for c in "\\#~:$")
            or Path(arg).anchor
        ):
            raise ValueError("Unsupported or dynamic TeX include")
        path = Path(arg)
        if ".." in path.parts:
            raise ValueError("TeX include must stay in the selected manuscript")
        if path.suffix and path.suffix.casefold() != ".tex":
            raise ValueError("Include does not name a TeX source")
        yield path if path.suffix else path.with_suffix(".tex")


def _manuscript(state):
    root = worktree_root(state).resolve()
    paper = paper_dir(state).resolve()
    descriptor = paper / "manuscript_project.json"
    _safe_name(root, descriptor)
    spec = project_spec(state)
    folder = Path(spec["root"])
    if (
        _safe_name(root, folder) != spec["working_root"]
        or not folder.is_relative_to(paper)
        or folder == paper
        or (spec["mode"] == "scaffold" and folder != paper / "manuscript")
    ):
        raise ValueError("Manuscript is outside the selected working copy")
    entry = folder / spec["main_tex"]
    cwd = entry.parent if spec["project_cwd"] == "main" else folder
    files, active = {}, set()
    remaining = _MAX_CHARS

    def visit(path):
        nonlocal remaining
        name = _safe_name(root, path)
        if path in active:
            raise ValueError("Cyclic TeX include")
        if name in files:
            return
        if len(files) >= _MAX_FILES or len(active) > 64:
            raise ValueError("TeX source tree exceeds the Editor limit")
        if not path.is_relative_to(folder) or not path.is_file():
            raise ValueError("Missing or out-of-scope TeX source")
        _editable(state, path)
        with path.open("rb") as stream:
            raw = stream.read(4 * remaining + 1)
        if len(raw) > 4 * remaining:
            raise ValueError("Manuscript exceeds the Editor character limit")
        if media_type(raw) != "text/plain":
            raise ValueError("Expected UTF-8 TeX text")
        text = raw.decode("utf-8")  # Keep BOM, comments, line endings and final newline exactly.
        remaining -= len(text)
        if remaining < 0:
            raise ValueError("Manuscript exceeds the Editor character limit")
        if "\0" in text or redact(text) != text:
            raise ValueError("Cannot send a sensitive or binary manuscript losslessly")
        files[name] = text
        active.add(path)
        for relative in _includes(text):
            candidate = cwd / relative
            if not candidate.is_file():
                candidate = path.parent / relative
            visit(candidate)
        active.remove(path)

    visit(entry)
    name = entry.relative_to(root).as_posix()
    if not _mask_comments(files[name]).lstrip("\ufeff").strip() or _template_without_draft(spec):
        raise ValueError("No authored manuscript available")
    return name, files


def _paths(root, names):
    """Only explicit project coordinates, without following directory aliases."""
    if not isinstance(names, (list, tuple, set)):
        return
    for name in names:
        if not isinstance(name, (str, Path)) or not str(name).strip():
            continue
        try:
            path = Path(name)
            if path.parts[:1] == ("project",):
                path = Path(*path.parts[1:])
            path = root / path
            _safe_name(root, path)
            yield path
        except (ValueError, OSError, RuntimeError):
            continue


def _materials(state, assignment, *, only=None):
    from core.memory import MEMORY_FILENAME
    from core.project_workspace import system_node_dirs

    root = worktree_root(state).resolve()
    paper = paper_dir(state).resolve()
    private = {
        name.casefold() for name in (*system_node_dirs(), MEMORY_FILENAME, "runs", "sessions")
    }

    def eligible(path):
        # Prior opinions, project memory and conversations stay private, even
        # when the author read them or a directory was assigned as a sample.
        top = path.relative_to(root).parts[0].casefold()
        if top in private:
            return False
        if path.is_relative_to(paper) or top == paper.name.casefold():
            return path.is_relative_to(paper / "analysis")
        return True

    assigned, styles, sample_paths = {}, {}, set()
    for inputs in assignment:
        plan = inputs.get("writing_work") or {}
        for source in (inputs, plan):
            assigned.update(dict.fromkeys(_paths(root, source.get("material_paths"))))
        if "style_samples" in plan:
            styles = dict.fromkeys(_paths(root, plan["style_samples"]))
            sample_paths.update(styles)

    # Writer-selected evidence and calculations first. A source read does not
    # grant permission to forward it as a style example.
    observed = {}
    for key in (
        "writing_evidence_paths",
        "writing_calculation_paths",
        "writing_figure_source_paths",
    ):
        observed.update(dict.fromkeys(_paths(root, state.hook_state.get(key))))
    reads = state.hook_state.get("writing_source_read_observations") or []
    consulted = [
        row.get("path")
        for row in reads
        if isinstance(row, dict) and row.get("role") in ("consulted_source", "derived_calculation")
    ]
    observed.update(dict.fromkeys(_paths(root, consulted)))
    observed.update(dict.fromkeys(_paths(root, sorted(state.files_read, key=str))))
    directories = [p for p in assigned if eligible(p) and p.is_dir()]
    candidates = {**styles, **observed, **assigned}
    if only is None:
        # Look one level into explicitly assigned folders, never walk the checkout.
        for folder in directories[:16]:
            try:
                children = sorted(islice(folder.iterdir(), 128))
                candidates.update(dict.fromkeys(_paths(root, children)))
            except OSError:
                continue
    else:
        candidates = dict.fromkeys(_paths(root, only))

    samples, evidence, hashes, truncated = {}, {}, {}, []
    bytes_left = 32 * 1024 * 1024
    for path in candidates:
        if not eligible(path):
            continue
        style = path in styles
        if style:
            if path not in assigned and not any(path.is_relative_to(d) for d in directories):
                continue
            if path.suffix.lower() not in _SAMPLE_TYPES:
                continue
            output, budget, per_file = samples, _SAMPLES, 5000
        else:
            if path in sample_paths:  # Removing an example never turns it into evidence.
                continue
            if path not in observed and path not in assigned and path.parent not in directories:
                continue
            if path.suffix.lower() not in _EVIDENCE_TYPES and path.name.casefold() != "readme":
                continue
            output, budget, per_file = evidence, _EVIDENCE, 8000
        take = min(per_file, budget - sum(map(len, output.values())))
        if not take or len(output) >= 24:
            continue
        try:
            name = _safe_name(root, path)
            if _resolve_source(state, str(path)) != path or path.stat().st_nlink != 1:
                continue
            if path.stat().st_size > bytes_left:
                continue
            with path.open("rb") as stream:
                raw = stream.read(bytes_left + 1)
            bytes_left -= len(raw)
            if bytes_left < 0 or media_type(raw) != "text/plain":
                continue
            text, _ = source_text(path, raw=raw)
            if not text.strip() or "\0" in text or redact(text) != text:
                continue
        except (ValueError, OSError, RuntimeError):
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if not style and any(hashes[k] == digest for k in samples):
            continue
        output[name] = text[:take]
        hashes[name] = digest
        if len(text) > take:
            truncated.append(name)
    return dict(
        evidence=evidence, samples=samples, material_sha256=hashes, truncated_materials=truncated
    )


def prepare(state, *, mode: str) -> dict:
    """Return the full editable files and optional, separate read-only excerpts."""
    if mode not in ("copyedit", "substantive", "developmental"):
        raise ValueError("Unsupported editing mode")
    try:
        assignment = _assignment(state, mode)
        entry, files = _manuscript(state)
        return dict(mode=mode, entry=entry, files=files, **_materials(state, assignment))
    except (AttributeError, KeyError, TypeError, OSError, RuntimeError, UnicodeError) as exc:
        raise ValueError("Cannot freeze a complete, authorized UTF-8 manuscript") from exc


def check_materials(state, packet) -> bool:
    """Recheck exactly what was sent, including the unquoted tails of source files."""
    try:
        assignment = _assignment(state, packet["mode"])
        entry, files = _manuscript(state)
        if entry != packet["entry"] or files != packet["files"]:
            return False
        materials = _materials(state, assignment, only=list(packet["material_sha256"]))
        return all(packet[key] == value for key, value in materials.items())
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError):
        return False


def _replace(state, path, before, after):
    """Publish one version, without ever truncating a redirected file."""
    _editable(state, path)
    parent = checked_write_path(state, path.parent)
    stream = tempfile.NamedTemporaryFile(dir=parent, prefix=".editor-", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(after.encode("utf-8"))
        temporary.chmod(path.stat().st_mode & 0o777)
        _editable(state, path)
        if path.read_bytes() != before.encode("utf-8"):
            raise ValueError("Manuscript changed during editing")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def apply_files(state, original: dict, changes: dict) -> None:
    """Called under workspace_runtime.mutation after check_materials and candidate checks."""
    from shared.tools.builtin import _research_file_versions

    written = []
    try:
        _assignment(state)
        entry, current = _manuscript(state)
        root = worktree_root(state).resolve()
        if current != original:
            raise ValueError("Manuscript changed during editing")
        if not isinstance(changes, dict) or not changes.keys() <= current.keys():
            raise ValueError("Editor can only change selected manuscript files")
        versions = _research_file_versions(state, root / entry)
        for name, new in changes.items():
            old = current[name]
            if (
                not isinstance(new, str)
                or "\0" in new
                or redact(new) != new
                or old.startswith("\ufeff") != new.startswith("\ufeff")
                or [m[0] for m in _directives(old)] != [m[0] for m in _directives(new)]
            ):
                raise ValueError("Unsafe replacement or changed TeX includes")
            expected = (versions or {}).get(str(root / name))
            if expected and expected != hashlib.sha256(old.encode()).hexdigest():
                raise ValueError("Workspace version conflict")
        updated = {**current, **changes}
        if sum(map(len, updated.values())) > _MAX_CHARS:
            raise ValueError("Edited manuscript exceeds the Editor character limit")
        for name, new in changes.items():
            if current[name] != new:
                _replace(state, root / name, current[name], new)
                written.append(name)
        if _manuscript(state) != (entry, updated):
            raise ValueError("Manuscript changed during editing")
        if versions is not None:
            versions.update(
                {str(root / k): hashlib.sha256(updated[k].encode()).hexdigest() for k in written}
            )
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        conflicts = []
        for name in reversed(written):
            try:
                _replace(state, root / name, changes[name], current[name])
            except (ValueError, RuntimeError, OSError):
                conflicts.append(name)  # Never overwrite a newer edit to force rollback.
        if conflicts:
            raise ValueError("Editor rollback incomplete, check " + ", ".join(conflicts)) from exc
        if isinstance(exc, ValueError):
            raise
        raise ValueError("Could not safely apply Editor changes") from exc
    finally:
        if written:
            note_mutation(state)


def restore_interrupted(state, original, proposed):
    """Undo an interrupted promotion, including a prefix of a multi-file edit.

    The caller holds the workspace lock. A third version belongs to someone else.
    """
    from shared.tools.builtin import _research_file_versions

    _assignment(state)
    entry, current = _manuscript(state)
    if current.keys() != original.keys() or any(
        text not in (original[name], proposed[name]) for name, text in current.items()
    ):
        raise ValueError("Another author changed the manuscript during promotion")
    root = worktree_root(state).resolve()
    versions = _research_file_versions(state, root / entry)
    if versions is not None:
        # The durable read witnesses may predate the interrupted rename.
        for name, text in current.items():
            if proposed[name] != original[name]:
                versions[str(root / name)] = hashlib.sha256(text.encode()).hexdigest()
    changes = {k: v for k, v in original.items() if v != current[k]}
    if changes:
        apply_files(state, current, changes)
