"""A real author submission reaches every delivery view without another author run."""
from __future__ import annotations

import asyncio
import hashlib
import shutil
import zipfile
from pathlib import Path

import pytest

from core import api, catalog, closing_manifest, obligations
from core.artifact_delivery import SUBMISSION_FIELD, submission_status
from core.state import State
from nodes.writing.tests.test_author_delivery import _completion, _rendered, _native_reviewer
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tools import w_deliver, w_referee
from nodes.writing.tools.w_brief import load_brief
from shared.tools.run_node import _automatic_delivery_record


def submitted_author(tmp_path, monkeypatch, stage="ready", *, source_only=False):
    author = _bound_author(tmp_path)
    _rendered(author)
    if stage == "ready":
        # Explicit native lifecycle fixtures isolate catalog/registration here;
        # real pixel transport and normal reviewer dispatch have separate tests.
        _native_reviewer(author, monkeypatch)
        review = asyncio.run(w_referee._referee_review(author))
        assert review["status"] == "success" and review.get("critique_artifact_id"), review
    result = asyncio.run(w_deliver._submit_manuscript(author, quality_status=stage,
        reason="Remaining author work" if stage != "ready" else "", source_only=source_only))
    assert result["status"] == "success", result
    monkeypatch.setattr("core.project_bootstrap.project_worktree_path", lambda *_a: author.project_worktree)
    return author, result


def assert_views(author, artifact_id, stage, *, working_copy_matches=True):
    root = author.project_worktree
    delivered = catalog.deliverables(catalog.build(root))
    assert [entry.artifact_id for entry in delivered] == [artifact_id]
    [entry] = delivered
    assert entry.delivery_basis == "registered" and entry.quality_status == stage
    assert entry.as_dict()["qualityStatus"] == stage
    assert entry.working_copy_matches is working_copy_matches
    assert entry.as_dict()["workingCopyMatches"] is working_copy_matches
    [closing] = closing_manifest.frozen_deliverables(root)
    assert closing.artifact_id == artifact_id and closing.quality_status == stage
    assert stage in closing_manifest.render([closing], total=1)
    [api_entry] = api.list_deliverables("fixture")["deliverables"]["manuscript"]
    assert api_entry["id"] == artifact_id and api_entry["quality_status"] == stage
    return entry


def test_native_review_submit_reaches_catalog_api_and_closing_without_freeze(tmp_path, monkeypatch):
    author, result = submitted_author(tmp_path, monkeypatch)
    artifact_id = result["artifact"]["id"]
    assert not author.artifact_head(artifact_id).frozen
    entry = assert_views(author, artifact_id, "ready")
    metadata = author.read_artifact(artifact_id)["metadata"]
    assert metadata["pdf_path"] in entry.files
    assert (author.project_worktree / metadata["pdf_path"]).read_bytes() == Path(result["pdf_path"]).read_bytes()
    assert not any("review_snapshot" in item.artifact_id for item in catalog.deliverables(catalog.build(author.project_worktree)))
    assert _completion(author)["registration"]["registered"] is True
    assert obligations._collect_unfrozen_manuscript(author, []) == []
    assert not author.list_artifacts("writing_validation_report")


@pytest.mark.parametrize("stage,source_only", [("draft", False), ("needs_research", False), ("draft", True)])
def test_explicit_partial_deliveries_are_presented_with_their_stage(tmp_path, monkeypatch, stage, source_only):
    from core.research_situation import manuscript_facts

    author, result = submitted_author(tmp_path, monkeypatch, stage, source_only=source_only)
    entry = assert_views(author, result["artifact"]["id"], stage)
    facts = "\n".join(manuscript_facts(author))
    assert f'read_artifact(artifact_id="{entry.artifact_id}", version={entry.version})' in facts
    assert "source_bundle_path" in facts and "known_gaps" in facts
    assert ("登记时 PDF 共" in facts) == (not source_only)
    from core.task_outcome import task_outcome
    assert "task_outcome" not in result and task_outcome(author) is None
    assert _completion(author)["quality_status"] == stage
    if source_only:
        # Existing old PDF is not a companion of this source-only submission.
        metadata = author.read_artifact(result["artifact"]["id"])["metadata"]
        assert metadata["pdf_path"] is None
        assert not any(Path(path).name == "manuscript.pdf" for path in entry.files)


@pytest.mark.parametrize("changed", ["source", "pdf", "notes", "bundle"])
def test_working_edits_preserve_the_saved_delivery_in_catalog_api_and_closing(tmp_path, monkeypatch, changed):
    author, result = submitted_author(tmp_path, monkeypatch, "draft")
    paper = author.workspace_root
    record = author.read_artifact(result["artifact"]["id"])
    metadata = record["metadata"]
    saved = {key: (author.project_worktree / metadata[key]).read_bytes()
             for key in ("source_path", "pdf_path", "author_notes_path", "source_bundle_path")}
    path = {"source": next((paper / "manuscript/sections").glob("*.tex")),
            "pdf": paper / "manuscript.pdf", "notes": paper / "author_notes.md",
            "bundle": paper / "manuscript-source.zip"}[changed]
    path.write_bytes(path.read_bytes() + b"changed")
    entry = assert_views(author, result["artifact"]["id"], "draft",
                         working_copy_matches=changed not in {"source", "pdf"})
    assert all((author.project_worktree / metadata[key]).read_bytes() == raw for key, raw in saved.items())
    assert metadata["source_bundle_path"] in entry.files and metadata["pdf_path"] in entry.files
    assert _completion(author)["registration"]["registered"] is True


@pytest.mark.parametrize("changed", ["source_path", "pdf_path", "author_notes_path", "source_bundle_path", "artifact"])
def test_tampered_saved_bytes_are_not_authenticated_deliveries(tmp_path, monkeypatch, changed):
    author, result = submitted_author(tmp_path, monkeypatch, "draft")
    metadata = author.read_artifact(result["artifact"]["id"])["metadata"]
    path = (author.find_artifact_path(result["artifact"]["id"]) if changed == "artifact"
            else author.project_worktree / metadata[changed])
    path.write_bytes(path.read_bytes() + b"changed archived bytes")
    assert not catalog.deliverables(catalog.build(author.project_worktree))
    assert not closing_manifest.frozen_deliverables(author.project_worktree)
    assert not api.list_deliverables("fixture")["deliverables"]
    assert _completion(author)["registration"]["registered"] is False
    # The changed artifact remains discoverable, with no saved-pair credential.
    assert any(entry.artifact_id == result["artifact"]["id"]
               for entry in catalog.build(author.project_worktree))


@pytest.mark.parametrize("provenance", [None, {"kind": "imported", "source": "source.tex"}])
def test_generic_save_and_import_cannot_mint_submission_ready(tmp_path, monkeypatch, provenance):
    author, result = submitted_author(tmp_path, monkeypatch, "draft")
    record = author.read_artifact(result["artifact"]["id"])
    with pytest.raises(PermissionError, match="producer submission"):
        author.save_artifact("manuscript", "forged", record["content"],
            metadata={**record["metadata"], "quality_status": "ready"}, provenance=provenance)
    plain = author.save_artifact("manuscript", "unregistered_ready", record["content"],
                                metadata={"deliverable": True, "quality_status": "ready"})
    assert plain["id"] not in {entry.artifact_id for entry in catalog.deliverables(catalog.build(author.project_worktree))}


def test_legacy_frozen_manuscript_is_still_delivered(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    rec = author.save_artifact("manuscript", "legacy", "Original legacy manuscript")
    author.mark_frozen(rec["id"])
    monkeypatch.setattr("core.project_bootstrap.project_worktree_path", lambda *_a: author.project_worktree)
    [entry] = catalog.deliverables(catalog.build(author.project_worktree))
    assert entry.artifact_id == rec["id"] and entry.frozen and entry.delivery_basis == "frozen"
    assert closing_manifest.frozen_deliverables(author.project_worktree)[0].artifact_id == rec["id"]
    assert api.list_deliverables("fixture")["deliverables"]["manuscript"][0]["id"] == rec["id"]


def test_a_real_submission_can_revise_a_legacy_frozen_identity_without_losing_this_run(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    old_author = State.new("writing", author.root.parent, project_worktree=author.project_worktree)
    old = old_author.save_artifact("manuscript", load_brief(author)["title"], "Old accepted version")
    old_author.mark_frozen(old["id"])
    _rendered(author)
    result = asyncio.run(w_deliver._submit_manuscript(author, quality_status="draft", reason="Revised legacy paper"))
    assert result["status"] == "success", result
    assert result["artifact"]["id"] == old["id"] and result["artifact"]["version"] == 2
    record = author.read_artifact(old["id"])
    assert record["produced_by_run_id"] == old_author.run_id  # preserve provenance
    assert record["amendment"]["reason"] == "Revised legacy paper"
    assert submission_status(record)["submitted_by_run_id"] == author.run_id
    assert _automatic_delivery_record(record, author.run_id)
    assert not _automatic_delivery_record(record, old_author.run_id)
    monkeypatch.setattr("core.project_bootstrap.project_worktree_path", lambda *_a: author.project_worktree)
    assert assert_views(author, old["id"], "draft").version == 2
    metadata = dict(record["metadata"])
    metadata.pop(SUBMISSION_FIELD)
    author.mark_frozen(old["id"])
    author.save_artifact("manuscript", load_brief(author)["title"], "Ordinary later edit", metadata=metadata,
                         amendment_reason="An explicit later edit")
    assert author.artifact_head(old["id"]).frozen_version == 2
    assert not catalog.deliverables(catalog.build(author.project_worktree)), "dropping a receipt cannot revive a historical freeze"
    assert not closing_manifest.frozen_deliverables(author.project_worktree)


def test_source_pdf_dependencies_do_not_displace_the_actual_delivery_pdf(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    for index in range(20):
        path = author.project_worktree / "sources" / f"reference-{index:02}.pdf"
        path.write_bytes(b"%PDF consulted source")
        author.files_read.add(str(path))
    _rendered(author)
    result = asyncio.run(w_deliver._submit_manuscript(author, quality_status="draft", reason="Draft"))
    assert result["status"] == "success", result
    [entry] = catalog.deliverables(catalog.build(author.project_worktree))
    metadata = author.read_artifact(result["artifact"]["id"])["metadata"]
    assert metadata["pdf_path"] in entry.files
    assert any(path.endswith(".tex") for path in entry.files)
    assert not any(path.startswith("sources/") for path in entry.files)


def test_even_frozen_intermediate_review_snapshot_is_not_a_delivery(tmp_path):
    author = _bound_author(tmp_path)
    rec = author.save_artifact("manuscript", "review_snapshot_only", "Intermediate review subject",
                               metadata={"deliverable": False})
    author.mark_frozen(rec["id"])
    assert not catalog.deliverables(catalog.build(author.project_worktree))
    assert not closing_manifest.frozen_deliverables(author.project_worktree)


@pytest.mark.parametrize("source_only", [False, True])
def test_editable_bundle_is_the_exact_manuscript_tree_without_raw_evidence(tmp_path, monkeypatch, source_only):
    author, result = submitted_author(tmp_path, monkeypatch, "draft", source_only=source_only)
    record = author.read_artifact(result["artifact"]["id"])
    metadata = record["metadata"]
    bundle = Path(result["source_bundle_path"])
    expected = {str(Path(item["path"]).relative_to("paper/manuscript")): item["sha256"]
        for item in metadata["source_manifest"]["files"]
        if Path(item["path"]).is_relative_to("paper/manuscript")}
    assert expected and any(name.endswith(".bib") for name in expected)
    with zipfile.ZipFile(bundle) as archive:
        assert set(archive.namelist()) == set(expected)
        assert any(name.startswith("figures/") for name in archive.namelist())
        for name, digest in expected.items():
            assert "sha256:" + hashlib.sha256(archive.read(name)).hexdigest() == digest
    assert bundle.parent == author.project_worktree / metadata["delivery_snapshot"]["root"]
    assert metadata["source_bundle_path"] in catalog.deliverables(catalog.build(author.project_worktree))[0].files
    assert not Path(metadata["source_bundle_path"]).is_absolute()
    inherited = tmp_path / "inherited_project"
    shutil.copytree(author.project_worktree, inherited)
    assert submission_status(record, inherited)["registered"]
    assert (inherited / metadata["source_bundle_path"]).read_bytes() == bundle.read_bytes()
