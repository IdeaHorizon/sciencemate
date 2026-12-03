"""Immutable identities across long session names, revisions and native readers."""
import pytest

from core.immutable_artifacts import save_snapshot
from core.review_revision import _record
from core.state import State
from tests.test_project_workspace import _worktree


def states(tmp_path, monkeypatch):
    import chat
    project = _worktree(tmp_path)
    monkeypatch.setattr(chat, "_project_root", lambda _:tmp_path/"project-state")
    author = chat._make_or_load_orchestrator_state("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", tmp_path/"runs",
        session_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", project_worktree=project)
    assert author.node_type == "research" and len(author.run_id) > 60
    reader = State.new("_reviewer", tmp_path/"runs", project_id=author.project_id, project_worktree=project)
    return author, reader


def test_changed_subject_is_a_new_object_and_old_bytes_remain_readable_across_runs(tmp_path, monkeypatch):
    author, reader = states(tmp_path, monkeypatch)
    first = save_snapshot(author, "manuscript", "review_snapshot", "Original whole argument",
                          metadata={"source_revision":"actual-first", "pdf_sha256":"pdf-first"})
    revised = save_snapshot(author, "manuscript", "review_snapshot", "Rebuilt whole argument",
                            metadata={"source_revision":"actual-second", "pdf_sha256":"pdf-second"})
    assert first["id"] != revised["id"]
    assert first["version"] == revised["version"] == 1
    assert _record(reader, first["id"], 1)["content"] == "Original whole argument"
    assert _record(reader, revised["id"], 1)["content"] == "Rebuilt whole argument"
    assert len(first["id"].split("__",1)[1]) < 60


def test_identical_observation_is_idempotent_and_changed_binding_is_not_the_same_subject(tmp_path, monkeypatch):
    author, _ = states(tmp_path, monkeypatch)
    first = save_snapshot(author, "manuscript", "review_snapshot", "Same text", metadata={"pdf_sha256":"one"})
    again = save_snapshot(author, "manuscript", "review_snapshot", "Same text", metadata={"pdf_sha256":"one"})
    changed = save_snapshot(author, "manuscript", "review_snapshot", "Same text", metadata={"pdf_sha256":"two"})
    assert first["id"] == again["id"] != changed["id"]
    assert again["version"] == 1


def test_corrupted_snapshot_cannot_be_laundered_by_repeating_the_same_save(tmp_path, monkeypatch):
    author, _ = states(tmp_path, monkeypatch)
    first = save_snapshot(author, "manuscript", "review_snapshot", "Actual bytes", metadata={})
    author.find_artifact_path(first["id"]).write_text("Changed behind the identity")
    with pytest.raises(ValueError, match="Immutable"):
        save_snapshot(author, "manuscript", "review_snapshot", "Actual bytes", metadata={})
