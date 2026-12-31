"""An explicit resume must still be the Experiment assignment accepted on first use."""

import json

import pytest

from core.agent_loop import _persist_messages_checkpoint
from core.context_engine import _write_first_turn_node_inputs_receipt
from core.llm import LLMMessage
from core.loop_hooks import HookContext
from core.state import State
from nodes.experiment.tools import run_bootstrap
from shared.tools.run_node import _run_node_tool
from tests.test_small_delegation_inputs import parent


@pytest.fixture
def assignment(tmp_path, monkeypatch):
    owner = parent(tmp_path)
    child = State.new(
        "experiment",
        owner.root.parent,
        project_id=owner.project_id,
        project_worktree=owner.project_worktree,
        session_id=owner.session_id,
    )
    child.append_transcript("run_start", node_type="experiment", parent_run_id=owner.run_id)
    original = {
        "task": "Verify the original simulation",
        "required_outputs": ["report"],
        "scope": "operation",
        "operation_category": "other",
    }
    child.hook_state["node_inputs"] = original
    child.hook_state["forwarded_input_ids"] = ["source__v1"]
    child.append_transcript("forwarded_inputs_recorded", artifact_ids=["source__v1"])
    _write_first_turn_node_inputs_receipt(child, original)
    run_bootstrap._on_turn_start(HookContext(harness=None, state=child, messages=[], turn=1))
    assert run_bootstrap.load_run_authority(child)["node_input_digest"]
    # An old failed close-out may already have polluted the mutable checkpoint.
    child.hook_state.update(
        node_inputs={**original, "task": "Close out", "extra": True},
        forwarded_input_ids=["source__later"],
    )
    _persist_messages_checkpoint(
        child, [LLMMessage(role="user", content="Original simulation")], turn=3
    )
    seen = []

    async def capture(harness, state, messages, llm):
        seen.append(state)
        raise Captured

    monkeypatch.setattr("core.executor.run_loop", capture)
    return owner, child, original, seen


class Captured(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"task": "Replace the simulation"},
        {"node_inputs": {"required_outputs": ["different"]}},
        {"node_inputs": {"extra": True}},
    ],
)
async def test_rejects_changed_experiment_before_delegating(assignment, change):
    owner, child, _, seen = assignment
    result = await _run_node_tool(owner, "experiment", resume_run_id=child.run_id, **change)
    assert not seen
    assert result["error_code"] == "resume_task_identity_mismatch"
    assert not result["child_started"] and "fresh" in result["error"]
    if owner.transcript_path.exists():
        assert not any(
            json.loads(line)["event"] == "node_dispatched"
            for line in owner.transcript_path.read_text().splitlines()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
async def test_resume_restores_first_inputs_without_reselecting_new_project_records(
    assignment, monkeypatch, repeat
):
    owner, child, original, seen = assignment
    monkeypatch.setattr(
        "shared.tools.run_node._canonical_input_selection",
        lambda *a: pytest.fail("A resume must not select today's project inputs"),
    )
    try:
        await _run_node_tool(
            owner,
            "experiment",
            resume_run_id=child.run_id,
            task=original["task"] if repeat else None,
        )
    except Captured:
        pass
    (resumed,) = seen
    assert resumed.run_id == child.run_id
    assert resumed.hook_state["node_inputs"] == original
    assert resumed.hook_state["forwarded_input_ids"] == ["source__v1"]
    run_bootstrap._on_turn_start(HookContext(harness=None, state=resumed, messages=[], turn=4))
    assert run_bootstrap.load_run_authority(resumed)["startup_blocker"] is None


@pytest.mark.asyncio
async def test_an_omitted_contract_cannot_erase_the_original_identity(assignment):
    owner, child, _, seen = assignment
    lines = child.transcript_path.read_text().splitlines()
    start = json.loads(lines[0])
    assert start["event"] == "run_start"
    start.update(
        task_instance_uuid="contract", task_contract_revision=1, task_contract_digest="a" * 64
    )
    child.transcript_path.write_text("\n".join([json.dumps(start), *lines[1:]]) + "\n")
    result = await _run_node_tool(owner, "experiment", resume_run_id=child.run_id)
    assert result["error_code"] == "resume_task_identity_mismatch"
    assert "任务身份" in result["error"] and not seen


@pytest.mark.asyncio
async def test_replacing_the_input_selection_is_not_a_resume(assignment):
    owner, child, _, seen = assignment
    other = owner.save_artifact("research_plan", "other", "New plan")
    result = await _run_node_tool(
        owner, "experiment", resume_run_id=child.run_id, forward_artifact_ids=[other["id"]]
    )
    assert not seen and result["error_code"] == "resume_task_identity_mismatch"
