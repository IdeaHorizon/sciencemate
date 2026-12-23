"""Preserve paired export bytes, separately from the continuing working project."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from .w_common import checked_write_path, ensure_directory, manuscript_dir, paper_dir, worktree_root


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


class _SnapshotConflict(ValueError):
    """A previously published path now contains different bytes."""


def _preserve(state: Any, path: Path, raw: bytes) -> Path:
    path = checked_write_path(state, path, publish_manuscript=True)
    ensure_directory(state, path.parent, publish_manuscript=True)
    # Link a fully written private temporary file into place without replacing
    # an older export. A repeated identical export can use its existing bytes.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".export-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(raw)
    try:
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes() != raw:
                raise _SnapshotConflict("Preserved delivery bytes were changed: " + path.name)
        except OSError:
            # Some authorized project volumes do not support hard links.
            # Exclusive creation still never replaces an older export; an
            # interrupted partial file fails byte validation on the next use.
            try:
                with path.open("xb") as target:
                    target.write(raw)
            except FileExistsError:
                if path.read_bytes() != raw:
                    raise _SnapshotConflict("Preserved delivery bytes were changed: " + path.name)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def _snapshot_input(directory: Path, relative: Path, index: int) -> Path:
    """Keep long project paths in the ZIP and manifest, not in the archive twice."""
    target = directory / "inputs" / relative
    # Allow for a sibling .export-XXXXXXXX while publishing on Windows. Keep
    # the full revision digest and a disjoint namespace for compact members.
    for path in (target, directory / "s" / str(index) / relative.name):
        if len(str(path).encode("utf-16-le")) // 2 < 240:
            return path
    return directory / "short" / f"{index:05d}{relative.suffix[:10]}"


def preserve_delivery(state: Any, metadata: dict) -> tuple[dict, str]:
    """Copy only actual bound bytes; never re-render or reuse a quality verdict.

    The original compilation manifest still identifies the actual render.
    Its separate path map permits checking the exported bytes after ordinary
    working edits without pretending the working copy is still that revision.
    """
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    manifest = metadata["source_manifest"]
    inputs = []
    for row in manifest.get("files") or []:
        original = Path(row["path"])
        source = (root / original).resolve() if not original.is_absolute() else original.resolve()
        if not source.is_relative_to(root):
            raise ValueError("Compilation input is outside the authorized project")
        raw = source.read_bytes() if source.is_file() else None
        if (_sha(raw) if raw is not None else None) != row.get("sha256"):
            raise ValueError("Compilation input changed before export: " + source.name)
        inputs.append((row, source.relative_to(root), raw))
    outputs = {}
    names = {"pdf_path": "manuscript.pdf", "source_bundle_path": "manuscript-source.zip",
             "author_notes_path": "author_notes.md"}
    for key, name in names.items():
        if metadata.get(key) is None:
            continue
        source = Path(metadata[key])
        source = (root / source).resolve() if not source.is_absolute() else source.resolve()
        if not source.is_relative_to(root):
            raise ValueError("Export file is outside the authorized project")
        raw = source.read_bytes()
        if _sha(raw) != metadata.get(key[:-5] + "_sha256"):
            raise ValueError("Export file changed before preserving: " + source.name)
        outputs[key] = (name, source.relative_to(root).as_posix(), raw)
    identity = {"source_revision": metadata["source_revision"],
                "outputs": {key: _sha(raw) for key, (_, _, raw) in outputs.items()}}
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    from core.project_workspace import manuscript_publication_paths
    archive, _ = manuscript_publication_paths(state)
    attempt = 0
    while True:
        name = digest if attempt == 0 else f"{digest}-recovered-{attempt}"
        directory = ensure_directory(state, archive / name, publish_manuscript=True)
        copied = []
        values = dict(metadata)
        working_outputs = {}
        try:
            for index, (row, relative, raw) in enumerate(inputs):
                target = None
                if raw is not None:
                    target = _preserve(state, _snapshot_input(directory, relative, index), raw)
                copied.append({"path": row["path"], "sha256": row.get("sha256"),
                               "snapshot_path": target.relative_to(root).as_posix() if target else None})
            for key, (filename, original, raw) in outputs.items():
                target = _preserve(state, directory / filename, raw)
                values[key] = str(target)
                working_outputs[key] = {"path": original, "sha256": _sha(raw)}
        except _SnapshotConflict:
            # Keep damaged history observable. The new candidate captures
            # independently checked live bytes in its own immutable directory.
            attempt += 1
            continue
        break
    main = Path(metadata["source_path"]).resolve() if metadata.get("source_path") else None
    for item, (_, relative, raw) in zip(copied, inputs, strict=True):
        if main is not None and root / relative == main and raw is not None:
            values["source_path"] = str(root / item["snapshot_path"])
            break
    else:
        raise ValueError("Editable entry is not among the captured source inputs")
    values["delivery_snapshot"] = {
        "schema_version": 1, "root": directory.relative_to(root).as_posix(),
        "compilation_revision": metadata["source_revision"], "source_files": copied,
        "working_outputs": working_outputs,
        "note": "Exported version bytes; subsequent working edits do not update this snapshot or its reviews."}
    # The ledger's source preview comes from this exact editable bundle, never
    # a second read of live files after the paired bytes have been captured.
    source_root = manuscript_dir(state).resolve()
    preview_paths = {(root / relative).relative_to(source_root).as_posix()
                     for row, relative, raw in inputs if raw is not None and (root / relative).is_relative_to(source_root)}
    with zipfile.ZipFile(values["source_bundle_path"]) as archive:
        from .w_format import is_verified_format_asset
        from .w_project import MANUSCRIPT_TEXT_SUFFIXES, manuscript_reading_text
        members = ((Path(n), archive.read(n)) for n in archive.namelist()
                   if n in preview_paths and Path(n).suffix.lower() in MANUSCRIPT_TEXT_SUFFIXES)
        content = manuscript_reading_text(main.relative_to(source_root), (
            (name, raw.decode("utf-8", errors="replace")) for name, raw in members
            if not is_verified_format_asset(state, source_root / name, raw)))
    # Ledger metadata must survive ordinary publish -> new Session inheritance.
    # Tool receipts can still return absolute paths for the current author.
    for key in ("pdf_path", "source_path", "source_bundle_path", "author_notes_path"):
        if values.get(key) is not None:
            values[key] = Path(values[key]).relative_to(root).as_posix()
    return values, content
