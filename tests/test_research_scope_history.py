"""A session may switch focus; a task or child run never changes research owners."""

from __future__ import annotations

import json
import subprocess

import pytest

from core import closure, run_history
from core.context_engine import _render_task_injection
from core.ledger import RecordStore, write_record
from core.paths import project_run_path
from core.state import State
from core.task_contract import TaskContractLog, assignment_for_state
from core.tasks import TaskList, task_directory
from shared.tools.library.tasks import _task
from shared.tools.run_node import (
    _query_project_status,
    _read_external_artifact,
    _read_own_prior_attempt,
    _resolve_task_identity,
    _run_node_tool,
)


@pytest.fixture
def studies(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_FRAMEWORK_PROJECTS_HOME", str(tmp_path / "projects"))
    catalogue = tmp_path / "catalogue.json"
    # The original conversation is now looking at B. Its child from A
    # should remain discoverable to a different conversation working on A.
    sessions = {
        sid: {"runtime_path": str(tmp_path / sid), "workspace_id": ws}
        for sid, ws in [("switch", "B"), ("peer", "A")]
    }
    catalogue.write_text(json.dumps({"project_id": "p", "sessions": sessions}))
    for ws in ("A", "B"):
        root = tmp_path / ws
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.test",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "template",
            ],
            check=True,
        )
        (root / ".research").mkdir()
        (root / ".research/workspace.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "project_id": "p",
                    "workspace_id": ws,
                    "runtime_catalogue": str(catalogue),
                }
            )
        )

    def run(ws, session="switch", node_type="hypothesis"):
        return State.new(
            node_type,
            tmp_path / session,
            project_id="p",
            session_id=session,
            project_worktree=tmp_path / ws,
        )

    return run


@pytest.mark.asyncio
async def test_task_facts_and_contracts_stay_with_study(studies):
    a, b, peer = studies("A"), studies("B"), studies("A", "peer")
    TaskList(a.project_root / "tasks").create("unscoped", "", a.node_type, "old")
    for status in ("pending", "in_progress", "blocked"):
        result = await _task(a, action="create", title="only-A-" + status)
        key = result["task_instance_uuid"]
        if status != "pending":
            await _task(
                a,
                action="start" if status == "in_progress" else "block",
                task_id=key,
                blocked_reason="blocked-A",
            )
        assert (await _task(b, action="complete", task_id=key))["status"] == "error"
    assert not _render_task_injection(b, b.node_type)
    for owner in (a, peer):
        body = _render_task_injection(owner, owner.node_type)
        assert "unscoped" not in body
        assert all("only-A-" + status in body for status in ("pending", "in_progress", "blocked"))
    assert "你正在做" not in _render_task_injection(peer, peer.node_type)
    rev = TaskContractLog(task_directory(a)).append(
        task_instance_uuid=key, objective="test", actor="a"
    )
    for st in (peer, b):
        st.task_instance_uuid = key
        st.task_contract_digest = rev.digest
    assert assignment_for_state(peer)[0] == rev
    assert assignment_for_state(b)[0] is None
    assert (
        _resolve_task_identity(b, b.node_type, key, rev.digest)[1]["error_code"]
        == "task_contract_missing"
    )


@pytest.mark.asyncio
async def test_run_history_filtered_before_ranking_and_before_artifact_access(studies):
    a, b, peer = studies("A"), studies("B"), studies("A", "peer")
    for st in (a, b):
        st.write_summary({"project_id": "p", "node_type": st.node_type, "status": "completed"})
    legacy = State.new(a.node_type, a.root.parent, project_id="p", session_id=a.session_id)
    legacy.write_summary({"project_id": "p", "node_type": a.node_type, "status": "completed"})
    store = RecordStore(a.root / "artifacts", a.root / "records.jsonl")
    store.save(
        artifact_id="sample",
        artifact_type="context_summary",
        name="sample",
        content="A material",
        metadata={},
        directory=a.root / "artifacts",
        created_at="",
        provenance={"produced_by_run_id": a.run_id},
        produced_by_node_type=a.node_type,
        produced_by_run_id=a.run_id,
        by_node=a.node_type,
        by_run=a.run_id,
    )
    assert project_run_path(b, a.run_id) is None
    assert project_run_path(peer, legacy.run_id) is None
    assert project_run_path(peer, a.run_id) == a.root
    assert not run_history.load_project_runs(b)
    assert [r.run_id for r in run_history.load_project_runs(peer, limit=1)] == [a.run_id]
    assert [r["run_id"] for r in (await _query_project_status(peer))["recent_runs"]] == [a.run_id]
    for reader in (_read_external_artifact, _read_own_prior_attempt):
        assert (await reader(b, artifact_id="sample", run_id=a.run_id))["status"] == "error"
        assert (await reader(peer, artifact_id="sample", run_id=a.run_id))["artifact"][
            "content"
        ] == "A material"
    assert (await _read_own_prior_attempt(peer, artifact_id="sample"))["from_run_id"] == a.run_id


@pytest.mark.asyncio
async def test_explicit_resume_checks_workspace_before_disclosing_live_children(studies, monkeypatch):
    child = studies("A", node_type="_curator")
    parent = studies("B", node_type="_orchestrator")
    local = studies("B", node_type="_curator")
    parent.hook_state["_callable_nodes"] = ["*"]
    probes = []

    def live(run_id):
        probes.append(run_id)
        return True

    monkeypatch.setattr("shared.tools.run_node.run_has_live_executor", live)
    for run_id in (child.run_id, f"./{local.run_id}"):
        result = await _run_node_tool(parent, node_type="_curator", resume_run_id=run_id)
        assert result["error_code"] == "resume_workspace_mismatch"
    assert probes == []

    result = await _run_node_tool(parent, node_type="_curator", resume_run_id=local.run_id)
    assert result["error_code"] == "resume_target_still_running"
    assert probes == [local.run_id]


def test_recovery_and_inflight_child_require_original_workspace(studies):
    a, b = studies("A"), studies("B")
    a.append_transcript("run_start", node_type=a.node_type, project_id=a.project_id)
    kwargs = dict(project_id="p", session_id=a.session_id)
    assert run_history.child_activity(a.root.parent, scope_state=a, **kwargs).n_inflight == 1
    assert not run_history.child_activity(b.root.parent, scope_state=b, **kwargs).any_inflight
    with pytest.raises(ValueError, match="research workspace"):
        State.reopen(
            a.node_type, a.root.parent, a.run_id, project_worktree=b.project_worktree, **kwargs
        )
    resumed = State.reopen(
        a.node_type, a.root.parent, a.run_id, project_worktree=a.project_worktree, **kwargs
    )
    assert resumed.root == a.root
    # The parent transcript is session-wide. Its closure events still have
    # to be scoped even when the old run directory has been retired.
    a.append_transcript(
        "subagent_call_end",
        child_node_type="experiment",
        child_run_id="A-child",
        status="incomplete",
    )
    b.root = a.root
    assert closure._scan_child_run_events(a, None)[2] == {"A-child"}
    assert closure._scan_child_run_events(b, None)[2] == set()


@pytest.mark.asyncio
async def test_legacy_provenance_does_not_grant_resume_or_tool_access(studies):
    a = studies("A")
    child = State.new(a.node_type, a.root.parent, project_id="p", session_id=a.session_id)
    child.write_summary({"node_type": a.node_type, "project_id": "p", "status": "completed"})
    write_record(
        a.project_worktree,
        artifact_type="pre_registration",
        directory="plan",
        name="registered",
        content="frozen",
        frozen=True,
        produced_by_node_type=a.node_type,
        produced_by_run_id=child.run_id,
    )
    assert project_run_path(a, child.run_id) == child.root
    assert project_run_path(a, child.run_id, legacy_evidence=False) is None
    assert not run_history.load_project_runs(a)
    with pytest.raises(ValueError, match="research workspace"):
        State.reopen(
            a.node_type,
            a.root.parent,
            child.run_id,
            project_id="p",
            project_worktree=a.project_worktree,
        )


def test_experiment_handoff_does_not_follow_a_session_switch(studies):
    from nodes.experiment.hooks import _ensure_external_job_task
    from nodes.experiment.tools.resource_manager import _task_external_jobs

    a = studies("A", node_type="experiment")
    b = studies("B", node_type="experiment")
    peer = studies("A", "peer", "experiment")
    payload = {
        "status": "success",
        "dry_run": False,
        "scheduler": "slurm",
        "job_id": "123",
        "submission_nonce": "nonce-A",
        "launch_host": "local-fixture",
    }
    assert _ensure_external_job_task(a, payload, "owner:slurm:123")
    assert _task_external_jobs(peer, strict=True)[0]["submission_nonce"] == "nonce-A"
    assert _task_external_jobs(b, strict=True) == []
