"""Select an existing editable TeX project and record its real build inputs.

The project descriptor selects files; it is not a scientific verification ledger.
Original imported files remain unchanged. Build manifests describe the inputs of
one compilation and deliberately exclude unrelated author notes and analysis.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from core.tool_registry import ToolDefinition, register_tool
from .w_common import (paper_dir, render_dir, read_json, worktree_root, write_json,
                       checked_write_path, ensure_directory)

_DESCRIPTOR = "manuscript_project.json"
_DEPENDENCIES = "compilation_inputs.json"
MANUSCRIPT_TEXT_SUFFIXES = {".tex", ".bib", ".sty", ".cls", ".bst", ".bbx", ".cbx", ".def", ".cfg"}
_ENGINES = {"auto", "pdflatex", "xelatex", "lualatex"}
_GENERATED_SUFFIXES = {".aux", ".bcf", ".blg", ".log", ".out", ".fls", ".fdb_latexmk",
                       ".toc", ".lof", ".lot", ".xdv", ".dvi", ".synctex.gz", ".run.xml"}
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_PROJECT_FILES = 4096


def _sha(path: Path) -> str | None:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _relative(raw: str, *, tex: bool = False) -> str:
    if not isinstance(raw, str) or not raw or "\\" in raw or "\0" in raw:
        raise ValueError("Use a non-empty relative POSIX project path")
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("Project paths must stay inside their selected root")
    if tex and path.suffix.lower() != ".tex":
        raise ValueError("main_tex must name a .tex file")
    return path.as_posix()


def _boundary(state: Any) -> Path:
    return (worktree_root(state) or paper_dir(state).parent).resolve()


def _display(state: Any, path: Path) -> str:
    root = _boundary(state)
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)


def _validate_working_root(state: Any, root: Path) -> None:
    paper = paper_dir(state).resolve()
    if not root.is_relative_to(paper):
        raise ValueError("Configured manuscript project is outside the author's working scope")
    relative = root.relative_to(paper)
    if not relative.parts:
        raise ValueError("The paper root holds framework outputs and cannot be a native manuscript working root. Select an existing specific project subdirectory, or import a source ZIP/directory into a dedicated subdirectory.")
    if relative.parts[0] in {"latex_build", "review_snapshots", "rendered"}:
        raise ValueError("Select a manuscript source subdirectory outside the framework's build/review output trees, or import its original sources into a dedicated subdirectory.")


def _import_destination(state: Any, raw: str) -> Path:
    """Accept absolute author paths only at this interface, not inside archives."""
    from core.secrets import is_sensitive_path

    if not isinstance(raw, str) or not raw or "\\" in raw or "\0" in raw:
        raise ValueError("Use a non-empty manuscript destination path")
    paper = paper_dir(state).resolve()
    supplied = Path(raw)
    if supplied.is_absolute():
        # Check the spelling as well as the resolved target: a symlink must not
        # hide a protected/out-of-scope destination behind an acceptable alias.
        _validate_working_root(state, supplied)
        if ".." in supplied.parts:
            raise ValueError("Destination must not contain parent traversal")
        local = supplied.relative_to(paper).as_posix()
    else:
        local = _relative(raw)
    spelled = paper / local
    if is_sensitive_path(spelled):
        raise ValueError("Select a non-sensitive manuscript destination")
    target = checked_write_path(state, spelled)
    _validate_working_root(state, target)
    if is_sensitive_path(target):
        raise ValueError("Select a non-sensitive manuscript destination")
    return target


def _build_route(engine):
    """Describe the existing renderer's route, without spawning a probe or a worker."""
    from core import execution_target
    from shared.tools.library.latex import select_host_tools

    target = execution_target.current()
    route = {"execution_target": target.spec, "engine": engine, "compiled": False}
    if engine != "auto" and target.is_local:
        tools = select_host_tools(engine)
        if Path(tools.binary).is_absolute():
            route["driver_on_host"] = tools.kind
        route["bibliography_helpers_on_host"] = [name for name, path in tools.bibliography_tools if path]
    return route


def configured_project(state: Any) -> dict | None:
    saved = read_json(paper_dir(state) / _DESCRIPTOR)
    if not saved:
        return None
    root = (_boundary(state) / str(saved["working_root"])).resolve()
    _validate_working_root(state, root)
    main = _relative(str(saved["main_tex"]), tex=True)
    if not (root / main).resolve().is_relative_to(root):
        raise ValueError("Configured manuscript entry escapes its project")
    engine = saved.get("engine", "auto")
    if engine not in _ENGINES:
        raise ValueError("Invalid configured TeX engine")
    cwd = saved.get("project_cwd", "root")
    if cwd not in {"main", "root"}:
        raise ValueError("Invalid configured compilation working directory")
    return {**saved, "root": str(root), "main_tex": main, "engine": engine, "mode": "native", "project_cwd": cwd}


def project_spec(state: Any) -> dict:
    return configured_project(state) or {
        "schema_version": 1, "mode": "scaffold", "root": str((paper_dir(state) / "manuscript").resolve()),
        "working_root": _display(state, (paper_dir(state) / "manuscript").resolve()),
        "main_tex": "main.tex", "engine": "xelatex", "project_cwd": "main", "imported_from": None,
    }


def manuscript_main(state: Any) -> Path:
    spec = project_spec(state)
    return Path(spec["root"]) / spec["main_tex"]


def author_project_navigation(state: Any) -> dict:
    """An internal build default is not an existing file for the author to read."""
    spec = project_spec(state)
    root = Path(spec["root"])
    main_exists = (root / spec["main_tex"]).is_file()
    if spec["mode"] == "native" or main_exists:
        return {**spec, "main_exists": main_exists,
                "entry_path": _display(state, root / spec["main_tex"]),
                "edit_hint": "Edit main_tex and its chapters under working_root. "
                             "manuscript__*.tex is generated. Its % === source: markers "
                             "name the originals."}
    nav = ({"mode": "scaffold", "working_root": spec["working_root"]} if root.is_dir()
           else {"mode": "unselected"})
    nav["if_user_selected_tex_project"] = (
        "Open the original ZIP, project folder or standalone .tex directly with "
        "configure_manuscript_project. Edit entry_path or its included files."
    )
    nav["if_new_tex_manuscript"] = (
        "Use prepare_manuscript_format(section_ids=...) before writing, even for a partial paper. "
        "Write to section_paths. Files placed directly under paper/ are not in the source ZIP."
    )
    return nav


def _identity(state: Any) -> dict:
    spec = project_spec(state)
    return {"working_root": _display(state, Path(spec["root"])), "main_tex": spec["main_tex"],
            "engine": spec["engine"], "mode": spec["mode"], "project_cwd": spec["project_cwd"]}


def _project_file_exclusions(state: Any) -> dict:
    spec = project_spec(state)
    native = spec["mode"] == "native"
    stored = _stored_dependencies(state)
    generated_paths = set(stored.get("generated_paths") or []) - set(stored.get("paths") or [])
    main = Path(spec["main_tex"])
    output_base = main.with_suffix("") if spec["project_cwd"] == "main" else Path(main.stem)
    output_names = {str(output_base) + suffix for suffix in _GENERATED_SUFFIXES | {".pdf"}}
    excluded = {"author_notes.md", "argument.md", "argument.yaml", "argument_map.json", _DESCRIPTOR,
                _DEPENDENCIES, "render_report.json", "delivery_report.json", "referee_report.json",
                "figure_staging.json", "pages.txt", "manuscript-source.zip", "bib_check.json", "bibliography_check.json"}
    return {"exclude_parts": sorted({".git", ".research", ".state", ".ssh", "__pycache__"}
                                    | (set() if native else {"latex_build", "review_snapshots"})),
            "exclude_paths": sorted(output_names | generated_paths),
            "exclude_names": [] if native else sorted(excluded),
            "exclude_suffixes": [] if native else sorted(_GENERATED_SUFFIXES),
            "exclude_hidden": not native}


def _project_files(state: Any) -> list[Path]:
    from core.secrets import is_sensitive_path
    source = Path(project_spec(state)["root"])
    excluded = _project_file_exclusions(state)
    paths = []
    for path in sorted(source.rglob("*")) if source.is_dir() else []:
        if not path.is_file() or path.is_symlink():
            continue
        if is_sensitive_path(path):
            continue
        local = path.relative_to(source)
        if any(part in excluded["exclude_parts"] or (excluded["exclude_hidden"] and part.startswith("."))
               for part in local.parts):
            continue
        if local.as_posix() in excluded["exclude_paths"] or (len(local.parts) == 1 and local.name in excluded["exclude_names"]):
            continue
        if any(path.name.endswith(suffix) for suffix in excluded["exclude_suffixes"]):
            continue
        paths.append(path)
    return paths


def compile_source_snapshot(state: Any) -> dict[str, str | None]:
    """Pre-compile race observation. Only actually consumed paths are compared."""
    root = Path(project_spec(state)["root"])
    return {path.relative_to(root).as_posix(): _sha(path) for path in _project_files(state)}


def review_source_manifest(state: Any) -> dict:
    """Conservative selected project, independently of a previous TeX recorder."""
    from core.artifact_delivery import source_manifest_revision

    files = [{"path": _display(state, path), "sha256": _sha(path), "purpose": "manuscript_source"}
             for path in _project_files(state)]
    descriptor = paper_dir(state) / _DESCRIPTOR
    if descriptor.is_file():
        files.append({"path": _display(state, descriptor), "sha256": _sha(descriptor),
                      "purpose": "project_descriptor"})
    payload = {"schema_version": 2, "project": _identity(state), "files": files, "lookup_inventory": []}
    observation = _stored_dependencies(state).get("dependency_observation_error")
    return {**payload, "revision": source_manifest_revision(payload),
            "dependency_mode": "review_source_tree",
            **({"dependency_observation_error": observation} if observation else {}),
            "limitations": ["Selected source-tree observation, not compiler consumption or PDF layout."]
                + (["Old compiler observation unavailable: " + observation] if observation else [])}


def review_source_freshness(state: Any, manifest: dict) -> list[str]:
    """Compare actual reviewed files; recorder availability is not a source edit."""
    if manifest.get("project") != _identity(state):
        return ["审读所选原工程或入口已改变"]
    root = _boundary(state)
    before = {row["path"]: row.get("sha256") for row in manifest.get("files") or []}
    errors = []
    for local, digest in before.items():
        path = (root / local).resolve()
        if not path.is_relative_to(root) or _sha(path) != digest:
            errors.append(f"审读源码已改变或不可读取：{local}")
    # Include newly added tree files and actual compiler dependencies, without
    # confusing a different manifest shape with different scientific bytes.
    current = review_source_manifest(state)
    consumed = compilation_manifest(state)
    for row in current["files"] + consumed["files"]:
        if row["path"] not in before and row.get("sha256"):
            errors.append(f"审读快照未包含新增工程输入：{row['path']}")
    return list(dict.fromkeys(errors))


def _stored_dependencies(state: Any) -> dict:
    # This is a derived recorder observation, not the selected project or its
    # source. Preserve a bad old file and inspect the conservative actual tree.
    path = render_dir(state) / _DEPENDENCIES
    try:
        stored = read_json(path)
    except (OSError, ValueError, TypeError) as exc:
        return {"dependency_observation_error": f"{type(exc).__name__}: {exc}"}
    if stored is None and not path.is_file():
        return {}
    if not isinstance(stored, dict):
        return {"dependency_observation_error": "Old compiler observation is not an object"}
    if not stored or stored.get("project") != _identity(state):
        return {}
    try:
        for field in ("paths", "generated_paths", "lookup_basenames"):
            values = stored.get(field)
            if values is None:
                continue
            if not isinstance(values, list):
                raise ValueError(f"Old compiler {field} must be a list of relative paths")
            for value in values:
                _relative(value)
    except (ValueError, TypeError) as exc:
        return {"dependency_observation_error": f"{type(exc).__name__}: {exc}"}
    return stored


def compilation_manifest(state: Any) -> dict:
    """Current hashes of the last compiler's project inputs, not research notes."""
    spec = project_spec(state)
    project_root = Path(spec["root"])
    stored = _stored_dependencies(state)
    paths = stored.get("paths")
    recorded_inputs = stored.get("mode") == "tex_recorder" and isinstance(paths, list) and bool(paths)
    if not recorded_inputs:
        # A fallback snapshot is not a discovered dependency graph. Reproject
        # the live conservative tree so newly added inputs cannot evade currency.
        paths = [path.relative_to(project_root).as_posix() for path in _project_files(state)]
    paths = sorted(set(paths) | {spec["main_tex"]})
    files = []
    for local in paths:
        path = (project_root / _relative(local)).resolve()
        if not path.is_relative_to(project_root):
            raise ValueError("Recorded compile dependency escapes the manuscript project")
        files.append({"path": _display(state, path), "sha256": _sha(path), "purpose": "compile_input"})
    descriptor = paper_dir(state) / _DESCRIPTOR
    if descriptor.is_file():
        files.append({"path": _display(state, descriptor.resolve()), "sha256": _sha(descriptor),
                      "purpose": "project_descriptor"})
    # New lookup candidates may shadow an earlier system style or a graphic
    # selected without an extension. Content changes in unrelated notes do not.
    graphic_types = {".png", ".jpg", ".jpeg", ".pdf", ".eps", ".svg"}
    lookup_names = set(stored.get("lookup_basenames") or []) | {Path(path).name for path in paths}
    graphic_stems = {Path(path).stem for path in paths if Path(path).suffix.lower() in graphic_types}
    watch = {"root": _display(state, project_root), "names": sorted(lookup_names),
             "stems": sorted(graphic_stems), "suffixes": sorted(graphic_types),
             "all_files": not recorded_inputs, **_project_file_exclusions(state)}
    from core.artifact_delivery import project_lookup_inventory

    lookup = project_lookup_inventory(_boundary(state), watch)
    payload = {"project": _identity(state), "files": files, "lookup_inventory": lookup, "lookup_watch": watch}
    from core.artifact_delivery import source_manifest_revision

    return {"schema_version": 2, "revision": source_manifest_revision({"schema_version": 2, **payload}),
        **payload, "dependency_mode": "tex_recorder" if recorded_inputs else "project_fallback",
        **({"dependency_observation_error": stored["dependency_observation_error"]}
           if stored.get("dependency_observation_error") else {}),
        "limitations": stored.get("limitations") or ["No recorder input list yet; conservative project source files"]}


def capture_compilation_inputs(state: Any, compile_result: dict, before_snapshot: dict) -> dict:
    """Store actual compiler dependencies, then compare consumed source bytes.

    New dependencies discovered on a first build are not themselves a race. The
    shared compiler hashes its copied inputs before TeX starts; these hashes are
    compared to current editable files after the asynchronous compilation.
    """
    source = Path(project_spec(state)["root"])
    observed = compile_result.get("project_dependencies") or {}
    entries = observed.get("files") or []
    if entries:
        expected = {str(item["path"]): item.get("sha256") for item in entries}
    else:
        expected = dict(before_snapshot)
    expected.setdefault(project_spec(state)["main_tex"], before_snapshot.get(project_spec(state)["main_tex"]))
    errors = []
    for relative, expected_sha in expected.items():
        path = (source / _relative(relative)).resolve()
        if not path.is_relative_to(source) or _sha(path) != expected_sha:
            errors.append(f"Compile input changed while compiling: {relative}")
    stored = {"schema_version": 1, "project": _identity(state), "paths": sorted(expected),
              "compiled_hashes": expected, "mode": observed.get("mode", "project_fallback"),
              "lookup_basenames": observed.get("lookup_basenames") or [],
              "generated_paths": observed.get("generated_paths") or [],
              "limitations": observed.get("limitations") or ["Compiler recorder unavailable; conservative source-tree observation"]}
    write_json(state, render_dir(state) / _DEPENDENCIES, stored)
    manifest = compilation_manifest(state)
    return {"source_manifest": manifest, "source_revision": manifest["revision"],
            "compilation_input_errors": errors, "manuscript_project": project_spec(state)}


def project_source_paths(state: Any, render: dict | None = None,
                         suffixes: set[str] | None = None, *, include_unused: bool = False) -> list[Path]:
    root = _boundary(state)
    source = Path(project_spec(state)["root"])
    if include_unused:
        return [path for path in _project_files(state) if suffixes is None or path.suffix.lower() in suffixes]
    manifest = (render or {}).get("source_manifest") or compilation_manifest(state)
    paths = []
    for item in manifest.get("files") or []:
        p = Path(item["path"])
        p = (root / p).resolve() if not p.is_absolute() else p.resolve()
        if p.is_relative_to(source) and (suffixes is None or p.suffix.lower() in suffixes) and p.is_file():
            paths.append(p)
    return sorted(set(paths))


def project_tex_sources(state: Any, render: dict | None = None) -> list[Path]:
    return project_source_paths(state, render, {".tex"})


def manuscript_reading_text(entry: Path, sources: Iterable[tuple[Path, str]]) -> str:
    """Present the selected entry, other TeX and bibliography before supporting code."""
    def order(item):
        path = item[0]
        rank = 0 if path == entry else {".tex": 1, ".bib": 2}.get(path.suffix.lower(), 3)
        return rank, path.as_posix()

    return "\n\n".join(f"% === source: {path.as_posix()} ===\n{text}"
                       for path, text in sorted(sources, key=order))


def project_bibliography_sources(state: Any, render: dict | None = None) -> list[Path]:
    return project_source_paths(state, render, {".bib"})


def _main_candidates(root: Path) -> list[str]:
    candidates = []
    for path in sorted(root.rglob("*.tex")):
        if path.is_symlink() or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")[:131072]
        if re.search(r"\\documentclass(?:\[[^\]]*\])?\s*\{", re.sub(r"(?<!\\)%[^\n]*", "", text)):
            candidates.append(path.relative_to(root).as_posix())
    return candidates


def _archive_entries(path: Path) -> tuple[zipfile.ZipFile, list[zipfile.ZipInfo]]:
    from core.secrets import is_sensitive_path
    if path.stat().st_size > _MAX_ARCHIVE_BYTES:
        raise ValueError("Source ZIP exceeds the 64 MiB import limit")
    archive = zipfile.ZipFile(path)
    try:
        entries = archive.infolist()
        if len(entries) > _MAX_PROJECT_FILES:
            raise ValueError("Source ZIP has too many members")
        total = 0
        names = set()
        for info in entries:
            name = _relative(info.filename.rstrip("/"))
            if name in names:
                raise ValueError(f"Duplicate source ZIP member: {name}")
            names.add(name)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"Source ZIP contains a symlink: {name}")
            if info.flag_bits & 1:
                raise ValueError("Encrypted source ZIPs are not supported")
            if any(part in {".git", ".research", ".ssh"} for part in PurePosixPath(name).parts):
                raise ValueError(f"Source ZIP contains a non-manuscript private directory: {name}")
            if is_sensitive_path(Path(name)):
                raise ValueError(f"Source ZIP contains a sensitive path: {name}")
            total += info.file_size
            if total > _MAX_EXPANDED_BYTES or (info.file_size > 1024 * 1024 and
                    info.file_size > max(1, info.compress_size) * 250):
                raise ValueError("Source ZIP expansion exceeds the import limits")
        return archive, entries
    except Exception:
        archive.close()
        raise


def _copy_source_directory(source: Path, destination: Path) -> list[str]:
    from core.secrets import is_sensitive_path
    skipped = []
    files = []
    size = 0
    for path in sorted(source.rglob("*")):
        local = path.relative_to(source)
        if any(part in {".git", ".research", ".ssh", "__pycache__"} for part in local.parts):
            continue
        if path.is_symlink():
            skipped.append(local.as_posix())
            continue
        if not path.is_file():
            continue
        if is_sensitive_path(path):
            raise ValueError(f"Source directory contains a sensitive path: {local}")
        files.append(path)
        size += path.stat().st_size
        if len(files) > _MAX_PROJECT_FILES or size > _MAX_EXPANDED_BYTES:
            raise ValueError("Source directory exceeds the manuscript import limits")
    for path in files:
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        # Frozen source directories often have read-only entries. Grant the
        # owner write access on this newly created working copy only.
        target.chmod((target.stat().st_mode & 0o777) | stat.S_IWUSR)
    return skipped


def _archive_project_root(staging: Path) -> Path:
    """Recognize ordinary ZIP wrapper folders without moving any source bytes."""
    root = staging
    while True:
        children = [p for p in root.iterdir() if p.name not in {"__MACOSX", ".DS_Store"}]
        if len(children) != 1 or not children[0].is_dir():
            return root
        root = children[0]


def _table_opening(raw: str) -> str:
    """Keep labels next to values in a simple booktabs excerpt; never guess merged headers."""
    _, top, body = raw.partition(r"\toprule")
    header, middle, body = body.partition(r"\midrule")
    data, bottom, _ = body.partition(r"\bottomrule")
    if not (top and middle and bottom) or re.search(
        r"\\(?:begin|end|multicolumn|multirow|midrule|cmidrule|hline)\b", header + data,
    ):
        return raw
    if header.count(r"\\") != 1 or not header.rstrip().endswith(r"\\"):
        return raw

    def cells(line):
        return [cell.strip() for cell in re.split(r"(?<!\\)&", line)]

    labels = cells(header.rstrip()[:-2])
    if len(labels) < 2 or not all(labels) or len(set(labels)) != len(labels):
        return raw
    lines = []
    for row in data.strip().removesuffix(r"\\").split(r"\\"):
        values = cells(row)
        if len(values) != len(labels) or not all(values):
            return raw
        lines.append(" | ".join(f"{k} → {v}" for k, v in zip(labels, values, strict=True)))
    paired = "\n".join(lines)
    return paired if len(paired) <= 360 else raw


def manuscript_openings(spec):
    """Brief orientation in the selected manuscript, not an inferred term dictionary."""
    from .w_structure import _literal_document

    try:
        text, _, missing, dynamic, cycles, _ = _literal_document(spec, preview=True, tex_only=True)
    except (OSError, ValueError):
        return {"incomplete": True, "note": "Read the actual sources; no preview available."}
    body = text.partition(r"\begin{document}")[2].partition(r"\end{document}")[0]
    headings = list(re.finditer(
        r"\\((?:sub)*section)\*?(?:\[[^]]*\])?\s*\{([^{}]+)\}", body,
    ))
    excerpts = {}
    for i, heading in enumerate(headings):
        label = heading[2]
        if re.search(
            r"\b(?:methods?|methodology|definitions?|notation)\b|方法|术语|定义", label, re.I,
        ):
            role = "definition"
        elif re.search(r"\b(?:results?|findings)\b|结果", label, re.I):
            role = "result"
        else:
            continue
        start = heading.start()
        if role in excerpts:
            continue
        end = next((h.start() for h in headings[i + 1:] if len(h[1]) <= len(heading[1])), len(body))
        section = body[start:end].strip()
        if len(section) > 720:
            excerpts[role + "_truncated"] = True
            # In long results sections show headers together with rows, not just
            # the author's summary. Keep the same excerpt budget, not a second copy.
            if role == "result":
                tables = []
                for tab in re.finditer(r"\\begin\{(tabular\*?|tabularx|longtable)\}", section):
                    stop = section.find(r"\end{" + tab[1] + "}", tab.end(), tab.start() + 360)
                    raw = section[tab.start():stop if stop >= 0 else tab.start() + 360]
                    tables.append(_table_opening(raw))
                    if len(tables) == 2:
                        break
                if tables:
                    excerpts[role] = {"table_openings": tables}
                    continue
        excerpts[role] = section[:720]
    return {
        "openings": excerpts, "incomplete": bool(missing or dynamic or cycles),
        "note": "Current manuscript; literal TeX includes only. Read the relevant full definition, "
                "comparison and limitations in the current files before drawing conclusions.",
    }


async def _configure_manuscript_project(state: Any, source_path: str = "", main_tex: str | None = None,
                                        engine: str = "auto", destination: str = "native-project",
                                        source_dir: str = "", project_cwd: str = "root",
                                        source_role: str | None = None, **_: Any) -> dict:
    from core.project_workspace import resolve_tool_path
    from core.secrets import is_sensitive_path
    if not isinstance(source_path, str) or not isinstance(source_dir, str):
        return {"status": "error", "error": "source_path and its source_dir alias must be path strings"}
    source_arg = source_path or source_dir
    if not source_arg.strip():
        return {"status": "error", "error": "Provide source_path (directory or ZIP), or its source_dir alias"}
    if engine not in _ENGINES:
        return {"status": "error", "error": "engine must be auto/pdflatex/xelatex/lualatex"}
    if project_cwd not in {"main", "root"}:
        return {"status": "error", "error": "project_cwd must be root or main"}
    if source_role not in {None, "template", "manuscript"}:
        return {"status": "error", "error": "source_role must be template or manuscript"}
    try:
        source = resolve_tool_path(state, source_arg).resolve()
        if source_path and source_dir and resolve_tool_path(state, source_dir).resolve() != source:
            raise ValueError("source_path and source_dir refer to different inputs; choose one source or use matching aliases")
        if not source.is_relative_to(_boundary(state)) or is_sensitive_path(source):
            raise ValueError("Select a non-sensitive source inside the current project")
        paper = checked_write_path(state, paper_dir(state))
        # All fixed outputs and the final import target are checked before
        # allocating staging or touching an existing directory.
        checked_write_path(state, paper / _DESCRIPTOR)
        is_archive = source.is_file() and source.suffix.lower() == ".zip"
        single_tex = source.is_file() and source.suffix.lower() == ".tex"
        if not (is_archive or single_tex or source.is_dir()):
            raise ValueError("source_path must be an existing directory, ZIP or standalone .tex")
        if single_tex:
            if source.stat().st_size > _MAX_ARCHIVE_BYTES:
                raise ValueError("Standalone TeX exceeds the import limit")
            if main_tex and _relative(main_tex, tex=True) != source.name:
                raise ValueError("main_tex must match the file or select its directory")
        imported = is_archive or single_tex or not source.is_relative_to(paper)
        target = _import_destination(state, destination) if imported else source
        _validate_working_root(state, target)
        target = checked_write_path(state, target)
        if imported and source.is_dir() and target.is_relative_to(source):
            raise ValueError("Import destination must not be inside the source directory")
        if imported and target.exists() and any(target.iterdir()):
            raise ValueError("Destination already contains files; existing author edits are preserved. Choose another destination or configure that existing directory.")
        origin_sha = _sha(source) if is_archive or single_tex else None
        previous = read_json(paper / _DESCRIPTOR) or {}
        skipped_paths = []
        ensure_directory(state, paper)
        with tempfile.TemporaryDirectory(prefix="manuscript-import-", dir=paper) as temporary:
            staging = Path(temporary) / "project"
            if imported:
                staging.mkdir()
                if is_archive:
                    archive, members = _archive_entries(source)
                    try:
                        for info in members:
                            path = staging / _relative(info.filename.rstrip("/"))
                            if info.is_dir():
                                path.mkdir(parents=True, exist_ok=True)
                            else:
                                path.parent.mkdir(parents=True, exist_ok=True)
                                with archive.open(info) as reader, path.open("wb") as writer:
                                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                    finally:
                        archive.close()
                elif single_tex:
                    # Never import an implicit parent: it may include unrelated author files.
                    shutil.copyfile(source, staging / source.name)
                else:
                    skipped_paths = _copy_source_directory(source, staging)
                working = _archive_project_root(staging) if is_archive else staging
            else:
                working = target
            candidates = _main_candidates(working)
            if single_tex:
                from .w_claims import _mask_comments

                if not candidates:
                    raise ValueError("Use the full project, or place this fragment in a new "
                                     "manuscript's section_paths.")
                tex = _mask_comments((working / source.name).read_text("utf-8", errors="replace"))
                if re.search(
                    r"\\(?:input|include|subfile|includegraphics|bibliography|addbibresource)\b",
                    tex,
                ):
                    raise ValueError("The TeX entry references other files. Select the complete "
                                     "project directory or ZIP to keep its dependencies.")
            if is_archive and main_tex:
                wrapper = working.relative_to(staging)
                supplied = Path(_relative(main_tex, tex=True))
                if wrapper.parts and supplied.is_relative_to(wrapper):
                    main_tex = supplied.relative_to(wrapper).as_posix()
            selected = _relative(main_tex, tex=True) if main_tex else (candidates[0] if len(candidates) == 1 else None)
            if selected is None:
                return {"status": "needs_selection", "main_candidates": candidates,
                        "error": "Specify main_tex; no unique document entry was found. Original source and author files remain unchanged."}
            entry = (working / selected).resolve()
            if not entry.is_relative_to(working.resolve()) or not entry.is_file():
                return {"status": "error", "main_candidates": candidates, "original_source_preserved": True,
                        "error": "The selected main_tex is not a file inside the supplied project; choose its actual entry."}
            if imported:
                if origin_sha and _sha(source) != origin_sha:
                    raise ValueError("Source changed during import; original files preserved")
                target = checked_write_path(state, target)
                if target.exists():
                    target.rmdir()  # only an empty directory is permitted above
                selected_root = working.relative_to(staging)
                staging.replace(target)
                target = target / selected_root
        config = {"schema_version": 1, "working_root": _display(state, target), "main_tex": selected,
                  "engine": engine, "project_cwd": project_cwd,
                  "imported_from": _display(state, source) if imported else None,
                  "imported_source_sha256": origin_sha,
                  "import_kind": "zip" if is_archive else "tex" if single_tex else "directory",
                  "original_source_preserved": True, "skipped_symlink_paths": skipped_paths}
        same_project = not imported and (config["working_root"], selected) == (
            previous.get("working_root"), previous.get("main_tex"))
        if same_project and (source_role is None or source_role == previous.get("source_role")):
            config.update({k: previous[k] for k in ("source_role", "template_body_digest") if k in previous})
        if "source_role" not in config:
            config["source_role"] = source_role or ("template" if imported else "manuscript")
            if config["source_role"] == "template":
                from .w_structure import reading_body_digest
                try:
                    config["template_body_digest"] = reading_body_digest(target, selected)
                except (OSError, ValueError):
                    config["template_body_digest"] = None  # Doesn't prevent editing or compiling.
        write_json(state, paper / _DESCRIPTOR, config)
        state.hook_state.pop("writing_generated_main_sha256", None)
        state.append_transcript("writing_project_selected", **config)
        editing = {}
        if config["source_role"] == "manuscript":
            from shared.lib.external_content import frame_payload

            editing["editing_sources"] = frame_payload(
                manuscript_openings(project_spec(state)),
                via="resources", source="selected manuscript excerpts",
            )
            editing["editing_guidance"] = (
                "仅排版或校对时勿重写。获准改写时，先按方法定义和结果写出发现，"
                "再对照旧稿查漏。写清问题本身，不让编号代替结论。若原句和表头矛盾，"
                "保留原始数据，按定义纠正表述并向作者说明，不沿用错误算式。"
                "例如，30 人中有 24 人完成随访，其中 18 人康复、6 人未康复。"
                "24/30 是随访率；康复与未康复人数之比为 18:6；"
                "随访者中康复的比例是 18/24，不是 18/6。示例数字不属于稿件。"
            )
        return {"status": "success", **config, "entry_path": _display(state, target / selected),
                **editing, "source_root": _display(state, source),
                "working_root": _display(state, target), "copied": imported, "preserved_tree": True,
                "main_candidates": candidates, "build_route": _build_route(engine),
                "next": ("Write in entry_path or its sections. working_root is the source ZIP "
                         "tree; keep calculations and drafts in write_scratchpad, not in that "
                         "tree. A saved script is not a result. Distinguish what theory predicts "
                         "from what was measured, including exceptions in the summary. "
                         "Use standard LaTeX for requested placeholders. submit_manuscript("
                         "source_only=true) builds a ZIP; render_manuscript handles PDF.")}
    except (ValueError, OSError, KeyError, zipfile.BadZipFile, RuntimeError) as exc:
        return {"status": "error", "error": str(exc), "original_source_preserved": True}


register_tool(ToolDefinition(
    name="configure_manuscript_project",
    description=(
        "Select a LaTeX project directory, its original ZIP, or one self-contained .tex file. "
        "A single-file import excludes siblings; use the full project for dependencies. "
        "Supply source_path or its source_dir alias. If both are supplied they must match. "
        "Keep the real entry, macros and figures. Never regenerate or overwrite existing edits."),
    parameters_schema={"type": "object", "properties": {
        "source_path": {"type": "string", "description": (
            "Project-relative or absolute directory/ZIP/standalone TeX path. Or use source_dir.")},
        "source_dir": {"type": "string", "description": "Alias of source_path; valid without source_path, including for a source ZIP."},
        "main_tex": {"type": "string", "description": (
            "Omit to select a unique entry. If several exist, use its path relative to "
            "the supplied project root, not its path in the surrounding materials.")},
        "source_role": {"type": "string", "enum": ["template", "manuscript"], "description": "An imported template is a starting layout, not a draft. Select manuscript for a supplied paper whose text should be reused or typeset unchanged."},
        "engine": {"type": "string", "enum": sorted(_ENGINES)},
        "destination": {"type": "string", "description": "Import subdirectory relative to paper, or its absolute path strictly inside paper. Existing edits are never overwritten."}, "project_cwd": {"type": "string", "enum": ["root", "main"]}}},
    allowed_node_types=["writing"], risk_level="low"), _configure_manuscript_project)

async def _begin_manuscript(state):
    from nodes.writing.work_owner import begin_manuscript
    owner = begin_manuscript(state)
    return dict(status="success", owner=owner["accepted_digest"], manuscript_started=True)


register_tool(ToolDefinition(
    name="begin_manuscript", allowed_node_types=["writing"],
    description="Take responsibility for a complete paper requested in the actual human brief. Continue with this same author, files, and conversation. Ordinary writing and focused edits can proceed directly.",
    parameters_schema={"type": "object", "properties": {}},
), _begin_manuscript)
