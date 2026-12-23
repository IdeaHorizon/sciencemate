"""Paired export history survives working revisions; never paper-quality evidence."""
from __future__ import annotations

import asyncio
import errno
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from core.artifact_delivery import delivery_metadata, submission_status
from nodes.writing.tests.test_author_delivery import _rendered
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_deliver
from nodes.writing.tools.w_common import manuscript_dir, paper_dir


def _export(state, **kwargs):
    result = asyncio.run(w_deliver._submit_manuscript(state, **kwargs))
    assert result["status"] == "success", result
    record = state.read_artifact(result["artifact"]["id"])
    return {**record, "id": result["artifact"]["id"], "metadata": delivery_metadata(record)}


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


def test_deep_source_names_fit_snapshot_without_renaming_bundle_members(tmp_path):
    from zipfile import ZipFile

    state = _state(tmp_path)
    source = manuscript_dir(state) / "sections" / ("measurement_" * 10 + "series.tex")
    source.write_text("A separate source file.")
    record = _export(state, source_only=True)
    meta = record["metadata"]
    rows = meta["delivery_snapshot"]["source_files"]
    captured = next(r for r in rows if Path(r["path"]).name == source.name)
    saved = state.project_worktree / captured["snapshot_path"]
    assert len(str(saved)) < 248 and saved.read_bytes() == source.read_bytes()
    with ZipFile(_saved(state, meta, "source_bundle_path")) as bundle:
        assert bundle.read(f"sections/{source.name}") == source.read_bytes()
    assert submission_status(record, state.project_worktree)["registered"]
    saved.write_text("changed")
    assert not submission_status(record, state.project_worktree)["registered"]


def test_new_same_title_export_preserves_both_versioned_pairs(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    first = _export(state)
    checkpoint = asyncio.run(w_deliver._submit_manuscript(state))
    assert checkpoint["content_revision"] == first["metadata"]["content_revision"]
    assert checkpoint["build_id"] == first["metadata"]["build_id"]
    assert checkpoint["content_changed_since_last_export"] is False
    assert checkpoint["artifact"]["reused"] and checkpoint["artifact"]["version"] == first["version"]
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
def test_author_edits_working_notes_and_preserves_paper_version(tmp_path, process_tool):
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
import errno
from pathlib import Path
for published in {[str(archived), str(report)]!r}:
    try:
        Path(published).write_text('Updated author note')
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
    else:
        raise AssertionError("published delivery must remain read-only")
Path({str(working)!r}).write_text({revised!r})
"""
    arguments = {"code": code} if process_tool == "execute_python" else {"cmd": shlex.join([sys.executable, "-c", code])}
    result = asyncio.run(execute(process_tool, state, **arguments, timeout=30))
    assert result["status"] == "success", result
    assert working.read_text() == revised
    assert all(path.read_bytes() == content for path, content in original.items())
    second = _export(state)
    assert second["version"] == first["version"]
    deposited = state.read_deposited_artifact(first["id"])
    assert deposited["metadata"]["author_notes_sha256"] == meta["author_notes_sha256"]
    assert second["metadata"]["pdf_sha256"] == meta["pdf_sha256"]
    assert _saved(state, second["metadata"], "author_notes_path").read_text() == revised
    assert archived.read_bytes() == original[archived]


def test_ordinary_export_then_explicit_finish_keeps_exact_version_and_both_actions(tmp_path):
    import json
    from core.bootstrap import bootstrap
    from core.tool_registry import execute

    bootstrap()
    state = _state(tmp_path)
    _rendered(state)
    async def submit(reason, finish=False):
        return await execute("submit_manuscript", state, quality_status="draft", reason=reason, finish_author_segment=finish)
    first = asyncio.run(submit("Checkpoint after verifying the changes."))
    # A missing pointer and a resumed writer's empty hook cache cannot create a version.
    state.hook_state.pop("writing_delivery_receipt")
    (paper_dir(state) / "delivery_report.json").unlink()
    final = asyncio.run(submit("The same files are ready for the next phase.", True))
    ref = first["artifact"]
    assert final["artifact"] == {**ref, "reused": True}
    assert not first["writing_segment_complete"] and final["writing_segment_complete"]
    assert final["author_stage_reference"] == first["author_stage_reference"]
    assert final["submission_reason"] == "The same files are ready for the next phase."
    assert len(state.artifact_versions(ref["id"])) == 1
    published = json.loads((paper_dir(state) / "delivery_report.json").read_text())
    assert published["artifact_version"] == ref["version"]
    assert published["reason"] == "Checkpoint after verifying the changes."
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    submits = [e for e in events if e.get("event") == "writing_submitted"]
    assert [e["reason"] for e in submits] == [published["reason"], "The same files are ready for the next phase."]
    assert submits[-1]["reused"] and submits[-1]["artifact_version"] == ref["version"]


def test_first_explicit_author_stage_and_a_different_native_review_remain_distinct(tmp_path, monkeypatch):
    from nodes.writing.tests.test_author_delivery import _native_reviewer
    from nodes.writing.tools import w_referee

    state = _state(tmp_path)
    _rendered(state)
    unlabelled = _export(state)
    explicit = _export(state, quality_status="draft")
    assert explicit["version"] == unlabelled["version"]
    assert explicit["metadata"]["author_explicit_stage"]
    _native_reviewer(state, monkeypatch, visual=False, unverified=["Final page layout is unverified."])
    reviewed = asyncio.run(w_referee._referee_review(state, focus="Check the effect size."))
    assert reviewed["status"] == "success"
    observed = _export(state, quality_status="draft")
    assert observed["version"] == explicit["version"]
    assert observed["metadata"]["pdf_sha256"] == explicit["metadata"]["pdf_sha256"]
    assert observed["metadata"]["native_review"]["artifact_id"] == reviewed["critique_artifact_id"]
    assert observed["metadata"]["review_summary"] != explicit["metadata"]["review_summary"]
    assert _export(state, quality_status="draft")["version"] == observed["version"]
    different_use = _export(state, quality_status="needs_research")
    assert different_use["version"] == observed["version"]
    assert different_use["metadata"]["quality_status"] == "needs_research"
    artifact_id = next(row["id"] for row in state.list_artifacts("manuscript") if row["name"] == observed["name"])
    native = state.read_artifact(artifact_id)
    assert state.read_deposited_artifact(artifact_id)["metadata"] == unlabelled["metadata"]
    assert native["metadata"] == different_use["metadata"]
    assert submission_status(native, state.project_worktree)["stage"] == "needs_research"
    history = [row for row in state._store_for("manuscript")[0].rows() if row.get("id") == artifact_id]
    assert sum(r["event"] == "save" for r in history) == 1
    assert sum(r["event"] == "manuscript_delivery_observation" for r in history) == 3


def test_current_identical_pdf_cannot_reuse_an_export_with_changed_editable_asset(tmp_path):
    state = _state(tmp_path)
    asset = manuscript_dir(state) / "recompute.py"
    asset.write_text("print('first analysis')\n")
    _rendered(state)
    first = _export(state)
    asset.write_text("print('independent analysis')\n")
    _rendered(state)
    changed = _export(state)
    assert changed["metadata"]["pdf_sha256"] == first["metadata"]["pdf_sha256"]
    assert changed["metadata"]["source_bundle_sha256"] != first["metadata"]["source_bundle_sha256"]
    assert changed["version"] == first["version"] + 1
    asset.write_text("print('first analysis')\n")
    _rendered(state)
    restored = _export(state)
    assert restored["metadata"]["source_bundle_sha256"] == first["metadata"]["source_bundle_sha256"]
    assert restored["version"] == changed["version"] + 1
