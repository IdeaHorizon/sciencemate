"""Record body revisions and workspace allocation preserve their real owner."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.project_workspace import bind_project_workspace
from core.sandbox import manifest_for
from core.state import State
from core.tool_registry import execute
from tests.test_project_workspace import _worktree


def _bound(tmp_path):
    project = _worktree(tmp_path)
    return State.new("writing", tmp_path / "runs", project_worktree=project)


@pytest.mark.parametrize("version", ["create", "update", "frozen_update"])
@pytest.mark.parametrize("redirect", ["leaf", "owner"])
@pytest.mark.parametrize("domain", ["outside", "control", "other_owner"])
def test_body_write_rejects_redirected_owner_before_changing_files_or_ledger(tmp_path, version, redirect, domain):
    state = _bound(tmp_path)
    project = state.project_worktree
    paper = project / "paper"
    artifact_id = "manuscript__stable"
    target = paper / (artifact_id + ".tex")
    if version != "create":
        saved = state.save_artifact("manuscript", "stable", "original artifact body")
        target = project / saved["path"]
        if version == "frozen_update":
            state.mark_frozen(saved["id"], {})
    ledger = project / ".research/ledger/records.jsonl"
    before = ledger.read_bytes() if ledger.exists() else None
    expected_version = 0 if version == "create" else 1
    destination = (tmp_path / "outside" if domain == "outside" else
                   state.root / "ledger" if domain == "control" else project / "figures")
    destination.mkdir(parents=True, exist_ok=True)
    if redirect == "leaf":
        victim = destination / "protected.md"
        victim.write_text("original protected bytes")
        target.unlink(missing_ok=True)
        target.symlink_to(victim)
    else:
        # Keep the original body available outside the newly redirected owner.
        archive = tmp_path / "old-paper"
        paper.rename(archive)
        paper.symlink_to(destination, target_is_directory=True)
        victim = destination / target.name
        victim.write_text("original protected bytes")
    with pytest.raises((ValueError, PermissionError, RuntimeError)):
        state.save_artifact("manuscript", "stable", "forged new body")
    assert victim.read_text() == "original protected bytes"
    assert (ledger.read_bytes() if ledger.exists() else None) == before
    head = state.artifact_head(artifact_id)
    assert (head.version if head else 0) == expected_version
    assert not (state.root / "versions").exists()


@pytest.mark.asyncio
async def test_generic_save_dispatch_cannot_overwrite_a_control_file(tmp_path):
    state = _bound(tmp_path)
    saved = state.save_artifact("manuscript", "stable", "original")
    body = state.project_worktree / saved["path"]
    victim = state.root / "protected.json"
    victim.write_text("protected")
    body.unlink()
    body.symlink_to(victim)
    result = await execute("save_artifact", state, artifact_type="manuscript", name="stable", content="forged")
    assert result["status"] == "error", result
    assert victim.read_text() == "protected"
    assert state.artifact_head(saved["id"]).version == 1


@pytest.mark.parametrize("freeze", [False, True])
def test_explicit_readonly_mount_still_protects_an_owned_body(tmp_path, freeze):
    state = _bound(tmp_path)
    saved = state.save_artifact("manuscript", "stable", "original")
    body = state.project_worktree / saved["path"]
    if freeze:
        state.mark_frozen(saved["id"], {})
    ledger = state.project_worktree / ".research/ledger/records.jsonl"
    before = ledger.read_bytes()
    manifest_for(state, writable_roots=[state.workspace_root], readonly_roots=[body])
    with pytest.raises(PermissionError, match="read-only"):
        state.save_artifact("manuscript", "stable", "forged")
    assert body.read_text() == "original" and ledger.read_bytes() == before
    assert state.artifact_head(saved["id"]).version == 1


def test_frozen_revision_needs_no_reason_and_keeps_real_history_and_producer(tmp_path):
    producer = _bound(tmp_path)
    saved = producer.save_artifact("manuscript", "stable", "frozen original", metadata={"value": 1})
    producer.mark_frozen(saved["id"], {})
    amender = State.new("writing", tmp_path / "other-runs", project_worktree=producer.project_worktree)
    revised = amender.save_artifact("manuscript", "stable", "actual revised body", metadata={"value": 2})
    assert revised["path"] == saved["path"] and revised["version"] == 2
    current = amender.read_artifact(saved["id"])
    assert current["produced_by_run_id"] == producer.run_id
    assert not current["metadata"].get("frozen")
    amendment = current["amendment"]
    assert amendment["reason"] is None and amendment["from_version"] == 1
    assert amendment["by_run_id"] == amender.run_id
    assert amendment["diff"]["content_changed"] and "value" in amendment["diff"]["changed_metadata_keys"]
    old = amender.latest_frozen_artifact(saved["id"])
    assert old["version"] == 1 and old["content"] == "frozen original" and old["metadata"]["frozen"]


def test_run_local_create_revision_and_frozen_revision_remain_available(tmp_path):
    state = State(run_id="local", node_type="writing", root=tmp_path / "runtime")
    first = state.save_artifact("survey_report", "notes", "v1")
    second = state.save_artifact("survey_report", "notes", "v2")
    state.mark_frozen(first["id"], {})
    third = state.save_artifact("survey_report", "notes", "v3")
    assert [first["version"], second["version"], third["version"]] == [1, 2, 3]
    assert first["path"] == second["path"] == third["path"]
    assert state.latest_frozen_artifact(first["id"])["content"] == "v2"


@pytest.mark.parametrize("domain", ["outside", "control", "another_project_file"])
def test_file_workspace_initialization_cannot_follow_a_dangling_symlink(tmp_path, domain):
    project = _worktree(tmp_path)
    state = State(run_id="curator", node_type="_curator", root=tmp_path / "runtime")
    destination = (tmp_path / "outside" if domain == "outside" else
                   state.root / "ledger" if domain == "control" else project / "paper")
    destination.mkdir(parents=True, exist_ok=True)
    victim = destination / "uncreated.md"
    (project / "MEMORY.md").symlink_to(victim)
    with pytest.raises(RuntimeError, match="redirected"):
        bind_project_workspace(state, project)
    assert not victim.exists()


def test_curator_initializes_its_own_new_file_without_retouching_existing_bytes(tmp_path):
    project = _worktree(tmp_path)
    state = State(run_id="curator", node_type="_curator", root=tmp_path / "runtime")
    bind_project_workspace(state, project)
    memory = project / "MEMORY.md"
    assert memory.is_file()
    memory.write_text("actual user notes")
    before = memory.stat().st_mtime_ns
    bind_project_workspace(state, project)
    assert memory.read_text() == "actual user notes" and memory.stat().st_mtime_ns == before


@pytest.mark.parametrize("reason", [None, "a reason is not a write capability"])
def test_frozen_history_and_reason_do_not_grant_another_nodes_directory(tmp_path, reason):
    project = _worktree(tmp_path)
    producer = State.new("literature", tmp_path / "producer-runs", project_worktree=project)
    saved = producer.save_artifact("survey_report", "stable", "real producer bytes")
    producer.mark_frozen(saved["id"], {})
    other = State.new("writing", tmp_path / "other-runs", project_worktree=project)
    before = (project / ".research/ledger/records.jsonl").read_bytes()
    with pytest.raises(ValueError, match="别的节点"):
        other.save_artifact("survey_report", "stable", "unauthorized replacement", amendment_reason=reason)
    assert producer.read_artifact(saved["id"])["content"] == "real producer bytes"
    assert producer.artifact_head(saved["id"]).version == 1
    assert (project / ".research/ledger/records.jsonl").read_bytes() == before
