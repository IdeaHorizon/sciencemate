"""Project research survives conversations; write ownership is workspace scoped."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from core import jobs
from core.artifact_capabilities import save_typed_artifact
from core.llm import framework_notice_body
from core.state import State
from core.workspace_runtime import artifact_write_lock, locks_for, mutation, refresh_context


@pytest.fixture
def states(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    for args in [
        ("init", "-b", "main"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.test"),
        ("commit", "--allow-empty", "-m", "init"),
    ]:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    (root / ".research").mkdir()
    (root / ".research/workspace.json").write_text(
        json.dumps(
            {
                "version": 1,
                "workspace_id": "primary",
                "project_runtime_path": str(root / ".research/runtime/project"),
            }
        )
    )
    return [
        State.new("hypothesis", tmp_path / f"chat-{i}", project_id="p", project_worktree=root)
        for i in range(2)
    ]


def test_artifact_locks_use_native_io_paths_without_changing_the_lock_key(states, tmp_path, monkeypatch):
    from core.ledger import RecordStore

    state = states[0]
    root = state.project_worktree
    with monkeypatch.context() as ordinary_paths:
        ordinary_paths.setattr("shared.lib.filesystem.io_path", Path)
        normal_locks = locks_for(root)
    published_locks = tmp_path / "native-lock-directory"

    def native_path(path):
        assert path == normal_locks
        return published_locks

    monkeypatch.setattr("shared.lib.filesystem.io_path", native_path)
    source = root / ".research/records.jsonl"
    key = hashlib.sha256(str(source.resolve()).encode()).hexdigest()
    with artifact_write_lock(state):
        assert (published_locks / "artifacts" / (key + ".lock")).is_file()
        assert (published_locks / ".workspace-gate").is_file()
    artifact_id = "writing-probe"
    marker = RecordStore(root, source)._transaction_marker(artifact_id)
    assert marker.parent == published_locks / "native-transactions"
    assert marker.name == hashlib.sha256(artifact_id.encode()).hexdigest()


def test_fresh_chat_sees_evidence_identity_version_and_existing_project_job(states):
    old, new = states
    saved = save_typed_artifact(
        old,
        artifact_type="research_state",
        name="research_state",
        content="continue experiment 14",
        metadata={},
    )
    save_typed_artifact(
        old,
        artifact_type="research_state",
        name="research_state",
        content="continue experiment 15",
        metadata={},
    )
    job = jobs.declare(old, purpose="original experiment", scheduler_job_id="slurm-42")
    new.project_root = new.root / "different-user-home"
    messages = []
    refresh_context(new, messages)
    body = framework_notice_body(messages[0])
    assert saved["id"] in body and '"version": 2' in body
    assert job.job_id in body and "slurm-42" in body
    assert "continue experiment 15" in body
    assert jobs.load(new, only_open=True)[0].run_id == old.run_id
    assert new.run_id != old.run_id and not new.hook_state.get("_loop_terminal")


def test_other_chat_write_invalidates_cached_current_evidence(states):
    old, new = states
    messages = []
    refresh_context(new, messages)
    generation = new.hook_state["_tool_call_cache_generation"]
    old.save_artifact("research_plan", "plan", "new plan", metadata={})
    refresh_context(new, messages)
    assert new.hook_state["_tool_call_cache_generation"] > generation
    assert len(messages) == 1
    assert "research_plan__plan" in framework_notice_body(messages[0])


@pytest.mark.asyncio
async def test_same_scientific_owner_serializes_across_chats_but_other_owner_can_write(states):
    a, b = states
    acquired = asyncio.Event()

    async def second():
        async with mutation(b):
            acquired.set()

    async with mutation(a):
        task = asyncio.create_task(second())
        await asyncio.sleep(0.1)
        assert not acquired.is_set()
        c = State(
            run_id="other-owner",
            node_type="experiment",
            root=b.root,
            project_worktree=b.project_worktree,
            workspace_relative_path="experiment",
        )
        async with asyncio.timeout(1), mutation(c):
            pass
    await asyncio.wait_for(task, 1)
    assert acquired.is_set()


def test_concurrent_artifact_saves_preserve_all_versions(states):
    a, b = states
    with ThreadPoolExecutor(max_workers=2) as workers:
        writes = [
            workers.submit(state.save_artifact, "research_plan", "plan", f"draft-{i}")
            for i, state in enumerate([a, b] * 6)
        ]
        versions = [write.result()["version"] for write in writes]
    assert sorted(versions) == list(range(1, 13))
    records = a.artifact_versions("research_plan__plan")
    assert [record["version"] for record in records] == list(range(1, 13))
    assert len({record["content"] for record in records}) == 12


def test_readers_keep_the_complete_previous_revision_until_the_next_write_finishes(
    states, monkeypatch
):
    old, new = states
    saved = old.save_artifact("research_plan", "plan", "first complete revision")
    halfway, finish = Event(), Event()
    import os
    replace = os.replace
    target = old.find_artifact_path(saved["id"])

    def pause_before_publication(staged, destination):
        if Path(destination) == target and Path(staged).read_bytes() == b"second complete revision":
            halfway.set()
            assert finish.wait(3)
        return replace(staged, destination)

    monkeypatch.setattr(os, "replace", pause_before_publication)
    with ThreadPoolExecutor(max_workers=1) as workers:
        writing = workers.submit(
            old.save_artifact, "research_plan", "plan", "second complete revision"
        )
        try:
            assert halfway.wait(3)
            assert new.read_artifact(saved["id"])["content"] == "first complete revision"
        finally:
            finish.set()
        assert writing.result()["version"] == 2
    assert new.read_artifact(saved["id"])["content"] == "second complete revision"


@pytest.mark.asyncio
async def test_freeze_review_cannot_overwrite_a_newer_research_revision(states, monkeypatch):
    from shared.tools.library import artifacts_extra

    old, new = states
    saved = old.save_artifact("research_plan", "plan", "reviewed first draft")

    async def changed_during_review(*args):
        new.save_artifact("research_plan", "plan", "newer unreviewed draft")
        return None, {}

    monkeypatch.setattr(artifacts_extra, "_run_freeze_gate", changed_during_review)
    result = await artifacts_extra._freeze_artifact(old, saved["id"])
    assert result["status"] == "error" and "changed" in result["error"]
    current = new.read_artifact(saved["id"])
    assert current["version"] == 2 and current["content"] == "newer unreviewed draft"
    assert not current["metadata"].get("frozen")


def test_wait_and_dispatch_do_not_claim_a_research_writer_lease():
    import nodes.experiment.tools.resource_manager  # noqa: F401
    import shared.tools.library.runtime_control  # noqa: F401
    import shared.tools.run_node  # noqa: F401
    from core.tool_registry import get_tool

    for name in ("run_node", "run_nodes_parallel", "runtime_control", "wait_for_external_job"):
        assert get_tool(name).workspace_access == "none"


@pytest.mark.asyncio
async def test_preserved_run_artifact_can_be_read_from_new_chat_without_cross_project_scan(states):
    from shared.tools.run_node import _read_external_artifact

    old, new = states
    catalogue = old.project_worktree / ".research/test-runtime-catalogue.json"
    catalogue.write_text(
        json.dumps(
            {
                "project_id": "p",
                "sessions": {
                    "old": {"runtime_path": str(old.root.parent)},
                    "new": {"runtime_path": str(new.root.parent)},
                },
            }
        )
    )
    descriptor = old.project_worktree / ".research/workspace.json"
    descriptor.write_text(
        json.dumps({**json.loads(descriptor.read_text()), "runtime_catalogue": str(catalogue)})
    )
    from core.ledger import RecordStore

    store = RecordStore(old.root / "artifacts", old.root / "records.jsonl")
    store.save(
        artifact_id="old-evidence",
        artifact_type="context_summary",
        name="old evidence",
        content="preserved original evidence",
        metadata={},
        directory=old.root / "artifacts",
        created_at="",
        provenance={"produced_by_run_id": old.run_id},
        produced_by_node_type=old.node_type,
        produced_by_run_id=old.run_id,
        by_node=old.node_type,
        by_run=old.run_id,
    )
    record = store.record("old-evidence")
    read = await _read_external_artifact(new, old.run_id, "old-evidence")
    assert read["status"] == "success" and read["artifact"] == record
    denied = await _read_external_artifact(new, "../../other-project", "old-evidence")
    assert denied["status"] == "error"
    catalogue.write_text(json.dumps({"project_id": "other-project", "sessions": {}}))
    with pytest.raises(ValueError, match="another research project"):
        await _read_external_artifact(new, old.run_id, "old-evidence")


def test_new_chat_amends_existing_native_evidence_without_losing_versions(states):
    old, new = states
    saved = old.save_artifact("research_plan", "existing", "original evidence")
    original = old.read_artifact(saved["id"])
    old.mark_frozen(saved["id"])
    changed = new.save_artifact(
        "research_plan", "existing", "amended evidence", amendment_reason="new experiment"
    )
    assert changed["id"] == saved["id"] and changed["version"] == 2
    history = new.artifact_versions(saved["id"])
    assert [r["content"] for r in history] == ["original evidence", "amended evidence"]
    assert history[0]["provenance"] == original["provenance"]
    assert history[0]["metadata"]["frozen"]
