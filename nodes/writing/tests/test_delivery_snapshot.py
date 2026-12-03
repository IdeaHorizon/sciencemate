"""Paired export history survives working revisions; never paper-quality evidence."""
from __future__ import annotations

import asyncio
import errno
import shlex
import shutil
import sys
import json
import hashlib
import zipfile
from pathlib import Path

import pytest

from core.artifact_delivery import submission_status
from nodes.writing.tests.test_author_delivery import _rendered
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_deliver
from nodes.writing.tools.w_common import manuscript_dir, paper_dir


def _export(state, **kwargs):
    result = asyncio.run(w_deliver._submit_manuscript(state, **kwargs))
    assert result["status"] == "success", result
    return state.read_artifact(result["artifact"]["id"])


def _saved(state, metadata, key):
    return state.project_worktree / metadata[key]


def test_exported_pair_survives_later_working_source_pdf_zip_and_note_edits(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    record = _export(state)
    meta = record["metadata"]
    preserved = {key: _saved(state, meta, key).read_bytes()
                 for key in ("pdf_path", "source_path", "source_bundle_path", "author_notes_path")}
    section = manuscript_dir(state) / "sections" / "abstract.tex"
    section.write_text(section.read_text() + "\nA later working revision.\n")
    for name in ("manuscript.pdf", "manuscript-source.zip", "author_notes.md"):
        (paper_dir(state) / name).write_bytes(b"new working bytes")
    assert submission_status(record, state.project_worktree)["registered"]
    assert all(_saved(state, meta, key).read_bytes() == raw for key, raw in preserved.items())
    assert submission_status(record, state.project_worktree)["working_copy_matches"] is False


def test_analysis_bytes_accompany_export_without_becoming_compilation_inputs(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    analysis = paper_dir(state)/"analysis"
    analysis.mkdir()
    raw = b"print('actual retained computation')\n"
    (analysis/"reproduce.py").write_bytes(raw)
    record = _export(state)
    metadata = record["metadata"]
    source_revision = metadata["source_revision"]
    archive_path = _saved(state, metadata, "source_bundle_path")
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.read("research/paper/analysis/reproduce.py") == raw
        supplement = json.loads(archive.read("research/manifest.json"))
    assert supplement["compilation_revision"] == source_revision
    assert supplement["files"][0]["sha256"] == "sha256:"+hashlib.sha256(raw).hexdigest()
    assert supplement["complete_original_materials_package"] is False
    assert supplement["scientific_validation_implied"] is False
    (analysis/"reproduce.py").write_text("A later working analysis")
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.read("research/paper/analysis/reproduce.py") == raw
    assert submission_status(record, state.project_worktree)["registered"]


def test_new_same_title_export_preserves_both_versioned_pairs(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    first = _export(state)
    checkpoint = _export(state)
    assert checkpoint["metadata"]["content_revision"] == first["metadata"]["content_revision"]
    assert checkpoint["metadata"]["build_id"] == first["metadata"]["build_id"]
    assert checkpoint["metadata"]["content_changed_since_last_export"] is False
    old_pdf = _saved(state, first["metadata"], "pdf_path").read_bytes()
    source = manuscript_dir(state) / "sections" / "results.tex"
    source.write_text(source.read_text() + "\nA changed finding, not an approval.\n")
    _rendered(state)
    second = _export(state)
    assert second["metadata"]["content_revision"] != first["metadata"]["content_revision"]
    assert second["metadata"]["content_changed_since_last_export"] is True
    assert second["name"] == first["name"] and second["version"] > first["version"]
    assert second["metadata"]["source_path"] != first["metadata"]["source_path"]
    assert _saved(state, first["metadata"], "pdf_path").read_bytes() == old_pdf
    assert submission_status(first, state.project_worktree)["registered"]
    assert submission_status(second, state.project_worktree)["registered"]


def test_tampering_with_preserved_bytes_invalidates_only_that_export(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    record = _export(state)
    _saved(state, record["metadata"], "pdf_path").write_bytes(b"changed archived PDF")
    assert not submission_status(record, state.project_worktree)["registered"]


def test_optional_working_notes_do_not_make_the_printed_pair_outdated(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    record = _export(state)
    (paper_dir(state) / "author_notes.md").write_text("Updated optional author to-do.")
    status = submission_status(record, state.project_worktree)
    assert status["registered"] and status["working_copy_matches"]


def test_saved_pair_metadata_is_portable_to_an_inherited_worktree(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    record = _export(state)
    assert not Path(record["metadata"]["pdf_path"]).is_absolute()
    inherited = tmp_path / "inherited-session"
    shutil.copytree(state.project_worktree, inherited)
    assert submission_status(record, inherited)["registered"]


def test_stale_working_pdf_is_not_registered_as_current_and_source_is_available(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    first = _export(state)
    source = manuscript_dir(state) / "sections" / "abstract.tex"
    source.write_text(source.read_text() + "\nUnrendered working change.\n")
    stale = asyncio.run(w_deliver._submit_manuscript(state))
    assert stale["status"] == "error" and "identity mismatch" in stale["error"]
    current = _export(state, source_only=True)
    assert current["metadata"]["pdf_path"] is None
    assert submission_status(current, state.project_worktree)["registered"]
    assert submission_status(first, state.project_worktree)["registered"]


def test_a_volume_without_hard_links_still_preserves_the_actual_pair(tmp_path, monkeypatch):
    from nodes.writing.tools import w_delivery_snapshot
    state = _state(tmp_path)
    _rendered(state)
    def unsupported(*args):
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable on this volume")
    monkeypatch.setattr(w_delivery_snapshot.os, "link", unsupported)
    record = _export(state)
    assert submission_status(record, state.project_worktree)["registered"]


def test_unavailable_snapshot_keeps_real_files_visible_without_registering_a_pair(tmp_path, monkeypatch):
    from nodes.writing.tools import w_delivery_snapshot
    state = _state(tmp_path)
    _rendered(state)
    def full_volume(*args):
        raise OSError(errno.ENOSPC, "snapshot volume full")
    monkeypatch.setattr(w_delivery_snapshot, "_preserve", full_volume)
    result = asyncio.run(w_deliver._submit_manuscript(state))
    assert result["status"] == "partial" and result["registration_status"] == "not_registered"
    assert Path(result["pdf_path"]).read_bytes() == (paper_dir(state) / "manuscript.pdf").read_bytes()
    assert Path(result["source_bundle_path"]).is_file()
    assert result["snapshot_status"] == "unavailable" and result["known_gaps"]
    assert not state.list_artifacts("manuscript", own_only=True)


def test_source_racing_snapshot_does_not_receive_a_same_pair_receipt(tmp_path, monkeypatch):
    from nodes.writing.tools import w_delivery_snapshot
    state = _state(tmp_path)
    _rendered(state)
    original = w_delivery_snapshot.preserve_delivery
    def change_then_capture(state, metadata):
        source = manuscript_dir(state) / "sections" / "results.tex"
        source.write_text(source.read_text() + "\nAn uncompiled change during capture.\n")
        return original(state, metadata)
    monkeypatch.setattr(w_delivery_snapshot, "preserve_delivery", change_then_capture)
    result = asyncio.run(w_deliver._submit_manuscript(state))
    assert result["status"] == "partial" and result["registration_status"] == "not_registered"
    assert Path(result["pdf_path"]).is_file() and Path(result["source_bundle_path"]).is_file()
    assert not state.hook_state.get("writing_delivery_receipt")


@pytest.mark.parametrize("process_tool", ["execute_python", "run_bash"])
def test_author_edits_working_notes_and_publishes_a_new_version(tmp_path, process_tool):
    from core.bootstrap import bootstrap
    from core.tool_registry import execute

    bootstrap()
    state = _state(tmp_path)
    _rendered(state)
    first = _export(state)
    meta = first["metadata"]
    archived = _saved(state, meta, "author_notes_path")
    report = paper_dir(state) / "delivery_report.json"
    original = {p: p.read_bytes() for p in (archived, report)}
    for path in original:
        assert asyncio.run(execute("read_file", state, path=str(path)))["status"] == "success"
        result = asyncio.run(execute("write_file", state, path=str(path), content="Updated author note"))
        assert result["status"] == "error"
    working = paper_dir(state) / "author_notes.md"
    revised = working.read_text() + "\nA clarification following review.\n"
    code = f"""
from pathlib import Path
for published in {[str(archived), str(report)]!r}:
    try:
        Path(published).write_text('Updated author note')
    except PermissionError:
        pass
Path({str(working)!r}).write_text({revised!r})
"""
    arguments = {"code": code} if process_tool == "execute_python" else {"cmd": shlex.join([sys.executable, "-c", code])}
    result = asyncio.run(execute(process_tool, state, **arguments, timeout=30))
    assert result["status"] == "success", result
    assert working.read_text() == revised
    assert all(path.read_bytes() == content for path, content in original.items())
    second = _export(state)
    assert second["version"] > first["version"]
    assert second["metadata"]["pdf_sha256"] == meta["pdf_sha256"]
    assert _saved(state, second["metadata"], "author_notes_path").read_text() == revised
    assert archived.read_bytes() == original[archived]
