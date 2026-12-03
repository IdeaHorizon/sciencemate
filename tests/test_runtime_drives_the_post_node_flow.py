"""The production dispatcher returns work; review and safety are separate axes.

Only child execution/LLM is replaced. Dispatch, State, Git workspace, the record
store, child identities, pause bubbling and result projection are production code.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from core.bootstrap import bootstrap
from core.loader import load_harness
from core.state import State
from core.tool_registry import execute

bootstrap()


@pytest.fixture
def dispatcher(tmp_path, monkeypatch):
    wt = tmp_path / "project"
    wt.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.org",
           "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.org"}
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-qm", "initial", "--allow-empty"],
                   env=env, check=True)
    state = State.new(node_type="_orchestrator", base_dir=tmp_path / "runs",
                      project_id="normal-dispatch", project_worktree=wt)
    state.hook_state["_callable_nodes"] = ["*"]
    calls = []
    outcomes = {}
    state._test_dispatch_requests = []

    async def child_execution(**kw):
        node = kw["node_type"]
        calls.append(node)
        state._test_dispatch_requests.append(kw)
        child = State.new(node_type=node, base_dir=tmp_path / "runs",
                          project_id=state.project_id, project_worktree=wt)
        status = outcomes.get(node, "completed")
        if status == "paused":
            return {"run_id": child.run_id, "status": "paused",
                    "pause_event": {"question": "Approve external mutation?",
                                    "metadata": {"type": "permission_request"}}}
        artifacts = []
        if status == "completed":
            kind = (load_harness(node).required_output_artifact_types or ["note"])[0]
            artifacts.append(child.save_artifact(kind, f"result_{len(calls)}", "actual child result", {}))
        paths = [child.artifact_head(a["id"]).path for a in artifacts]
        return {"run_id": child.run_id, "node_type": node, "status": status,
                "turns": 1, "state_dir": str(child.root), "artifacts": artifacts,
                "blockers": ([{"summary": "review endpoint unavailable"}] if status == "error" else []),
                "project_workspace": {"paths": paths}}

    import core.executor
    monkeypatch.setattr(core.executor, "execute_node", child_execution)
    monkeypatch.setattr("core.llm.LLMClient", lambda: object())
    return state, calls, outcomes


async def _dispatch(state, node):
    inputs = ({"artifact_id": "manuscript__source", "source_node_type": "writing"}
              if node == "_reviewer" else {"research_question": "Write from the actual evidence."})
    return await execute("run_node", state, node_type=node, node_inputs=inputs)


@pytest.mark.asyncio
async def test_normal_dispatcher_runs_two_nodes_without_implicit_review_or_decision(dispatcher):
    state, calls, _ = dispatcher
    first = await _dispatch(state, "analysis")
    second = await _dispatch(state, "writing")
    assert calls == ["analysis", "writing"]
    assert first["status"] == second["status"] == "success"
    assert first["review_status"] == second["review_status"] == "not_requested"
    assert second["project_workspace"]["paths"]
    assert not state.hook_state.get("pending_post_node_flow")
    assert not first.get("pause_event") and not second.get("pause_event")


@pytest.mark.asyncio
async def test_explicit_review_failure_remains_true_and_does_not_lock_next_work(dispatcher):
    state, calls, outcomes = dispatcher
    await _dispatch(state, "analysis")
    outcomes["_reviewer"] = "error"
    review = await _dispatch(state, "_reviewer")
    next_work = await _dispatch(state, "writing")
    assert calls == ["analysis", "_reviewer", "writing"]
    assert review["status"] == "error"
    assert review["review_status"] == "unavailable"
    assert review["blockers"] == [{"summary": "review endpoint unavailable"}]
    assert next_work["status"] == "success" and next_work["review_status"] == "not_requested"
    assert not state.hook_state.get("pending_post_node_flow")


@pytest.mark.asyncio
async def test_a_real_child_permission_pause_still_bubbles(dispatcher):
    state, calls, outcomes = dispatcher
    outcomes["writing"] = "paused"
    result = await _dispatch(state, "writing")
    assert calls == ["writing"]
    assert result["status"] == "pause"
    assert result["pause_event"]["metadata"]["type"] == "permission_request"
    assert result["pause_event"]["question"] == "Approve external mutation?"
    assert not state.hook_state.get("pending_post_node_flow")


@pytest.mark.asyncio
async def test_old_failures_blocker_fingerprints_and_automatic_debt_cannot_lock_dispatch(dispatcher):
    state, calls, _ = dispatcher
    for index in range(8):
        root = state.root.parent / f"failed-writing-{index}"
        root.mkdir()
        (root / "summary.json").write_text(json.dumps({
            "run_id": root.name, "node_type": "writing", "project_id": state.project_id,
            "status": "incomplete", "failure_category": "node_quality",
            "failed_checks": ["missing manuscript"],
            "blockers": [{"summary": "missing evidence", "retryable_after_change": True}],
            "blocked_situation": {"upstream_fingerprint": "same", "inputs_fingerprint": "same"},
        }))
    state.hook_state["pending_post_node_flow"] = [{
        "producing_run_id": "historical", "producing_node": "writing",
        "review_state": "failed_awaiting_human", "decision_state": "pending"}]
    one = await _dispatch(state, "writing")
    (state.project_worktree / "new_evidence.csv").write_text("x,y\n1,2\n")
    two = await _dispatch(state, "writing")
    assert calls == ["writing", "writing"]
    assert one["status"] == two["status"] == "success"
    assert len(state.hook_state["pending_post_node_flow"]) == 1
    assert state.hook_state["pending_post_node_flow"][0]["review_state"] == "failed_awaiting_human"


def test_result_compaction_retains_review_absence_actual_files_and_failures():
    from shared.tools.run_node import _compact_run_node_result
    result = {"status": "error", "child_run_id": "actual", "child_status": "error",
              "review_status": "unavailable", "failure_category": "provider_unavailable",
              "project_workspace": {"paths": ["paper/draft.tex"]},
              "all_child_artifacts": [{"id": "manuscript__draft"}],
              "blockers": [{"summary": "review timed out"}]}
    compact = json.loads(_compact_run_node_result(json.dumps(result)).split("\n", 1)[1])
    assert compact["review_status"] == "unavailable"
    assert compact["produced_artifacts"] == ["manuscript__draft"]
    assert compact["project_workspace"] == result["project_workspace"]
    assert compact["blockers"] == result["blockers"]


@pytest.mark.asyncio
async def test_legacy_present_api_cannot_create_a_new_workflow(dispatcher):
    from shared.tools.library.decision_package import _present_decision_package
    state, _, _ = dispatcher
    result = await _present_decision_package(state, "writing", "new-run")
    assert result["error_code"] == "legacy_decision_not_found"
    assert not state.hook_state.get("pending_post_node_flow")


@pytest.mark.asyncio
async def test_field_position_is_normalized_without_another_model_call(dispatcher):
    state, calls, _ = dispatcher
    result = await execute("run_node", state, node_type="writing",
                           research_question="Preserve the complete original task.")
    assert result["status"] == "success" and calls == ["writing"]
    assert not state.hook_state.get("pending_post_node_flow")


@pytest.mark.asyncio
async def test_real_conflicting_task_values_are_reported_before_child_execution(dispatcher):
    state, calls, _ = dispatcher
    result = await execute("run_node", state, node_type="writing",
                           research_question="First instruction",
                           node_inputs={"research_question": "Different instruction"})
    assert result["error_code"] == "node_inputs_conflict"
    assert calls == []


@pytest.mark.asyncio
async def test_old_explicit_action_can_target_a_service_and_closes_only_its_dispatch(dispatcher):
    from core.pause_driver import execute_authorized_action
    state, calls, _ = dispatcher
    entry = {"producing_run_id": "old-writing", "producing_node": "writing",
             "decision_state": "action_authorized", "accepted_action": "redirect_upstream",
             "authorized_action": "redirect_upstream", "authorized_target_node": "postprocess",
             "producing_node_inputs": {"visual_requests": [{"description": "Render existing results"}]}}
    state.hook_state["pending_post_node_flow"] = [entry]
    unrelated = await _dispatch(state, "writing")
    assert unrelated["status"] == "success"
    assert entry["decision_state"] == "action_authorized"
    result = await execute_authorized_action(state, entry)
    assert result["status"] == "success", result
    assert calls == ["writing", "postprocess"]
    assert not state.hook_state["pending_post_node_flow"]


@pytest.mark.asyncio
async def test_real_dispatcher_preserves_multiple_candidate_sources_and_still_starts_the_child(dispatcher, monkeypatch):
    from dataclasses import replace
    from core import loader
    state, calls, _ = dispatcher
    producer = State.new(node_type="experiment", base_dir=state.root.parent,
                         project_id=state.project_id, project_worktree=state.project_worktree)
    producer.save_artifact("experiment_log", "round_one", "First observed result")
    producer.save_artifact("experiment_log", "round_two", "A different observed result")
    real_load = loader.load_harness
    def load(node, *args, **kwargs):
        harness = real_load(node, *args, **kwargs)
        return replace(harness, required_input_artifact_types=["experiment_log"]) if node == "writing" else harness
    monkeypatch.setattr(loader, "load_harness", load)
    result = await _dispatch(state, "writing")
    assert result["status"] == "success" and calls == ["writing"]
    request = state._test_dispatch_requests[-1]
    assert request["selected_input_ids"] is None
    diagnostic = request["node_inputs"]["runtime_input_selection"]
    assert set(diagnostic["candidates"]["experiment_log"]) == {"experiment_log__round_one", "experiment_log__round_two"}
    assert result["dispatch_deviations"][0]["kind"] == "input_selection_unresolved"
    assert result["review_status"] == "not_requested"
