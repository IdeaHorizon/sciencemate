"""Typed recovery keeps the original physical owner and obeys a parent stop.

These use the actual tool dispatcher/checkpoint and a bounded native process;
scripted native owner callbacks exercise lifecycle facts, never prose quality.
"""
from __future__ import annotations

import json
import sys

import pytest

from core import cancellation, child_dispatch, tool_registry
from core.agent_loop import _persist_messages_checkpoint
from core.bootstrap import bootstrap
from core.conversation_store import UnconfirmedToolOutcome
from core.llm import LLMMessage
from core.project_workspace import working_directory
from core.sandbox import model_tool_wall
from core.state import State
from shared.lib import cancellable_subprocess as cs, process_control


@pytest.fixture(autouse=True)
def _registry():
    bootstrap()


async def _paused_outer(tmp_path, monkeypatch, recovery):
    parent = State.new("writing", tmp_path / "runs", session_id="typed-boundary")
    child = State.new("postprocess", parent.root.parent, session_id=parent.session_id)
    name, call_id = "typed_recovery_boundary_fixture", "original-typed-call"
    arguments = {"request": "the original bounded child"}
    call = {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}
    messages = [LLMMessage(role="assistant", tool_calls=[call])]
    parent.hook_state["_current_tool_call_id_being_executed"] = call_id
    _persist_messages_checkpoint(parent, messages, turn=1)

    async def dispatch(*, state, request):
        assert request == arguments["request"]
        child_dispatch.prepare(state, {"dispatch_id": "original-dispatch", "node_type": child.node_type,
            "owner_tool": "run_node", "execution": {"node_type": child.node_type,
                "node_inputs": {"request": request}, "parent_dispatch_id": "original-dispatch"}})
        child_dispatch.bind(state, "original-dispatch", child)
        return {"status": "pause", "child_run_id": child.run_id,
                "pause_event": {"question": "Continue the original child"}}

    monkeypatch.setitem(tool_registry._REGISTRY.tools, name, tool_registry.ToolDefinition(
        name=name, description="Typed lifecycle boundary fixture",
        parameters_schema={"type": "object", "properties": {"request": {"type": "string"}}},
        interrupted_recovery=recovery))
    monkeypatch.setitem(tool_registry._REGISTRY.executors, name, dispatch)
    paused = await tool_registry.execute(name, parent, **arguments)
    assert paused["status"] == "pause", paused
    messages.append(LLMMessage(role="tool", tool_call_id=call_id, name=name, content=json.dumps(paused)))
    parent.hook_state.pop("_current_tool_call_id_being_executed")
    _persist_messages_checkpoint(parent, messages, turn=1)
    return parent, child, call_id


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_stopped", [False, True])
async def test_actual_unknown_child_scope_never_runs_the_typed_recovery_owner(tmp_path, monkeypatch, parent_stopped):
    calls = []
    async def forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("An unconfirmed child cannot be collected as terminal")
    parent, child, call_id = await _paused_outer(tmp_path, monkeypatch, forbidden)
    child.hook_state["_current_tool_call_id_being_executed"] = "original-child-process"
    work, wall = working_directory(child), model_tool_wall(child)
    original_settle = process_control.ProcessTree.settle
    settlements = []
    def observation_unavailable(tree, *, grace_s=1.0):
        receipt = original_settle(tree, grace_s=grace_s)
        settlements.append(receipt)
        return {**receipt, "cleanup_confirmed": False,
                "errors": [*receipt.get("errors", []), "injected_observation_unavailable"]}
    monkeypatch.setattr(process_control.ProcessTree, "settle", observation_unavailable)

    async def process(*, state):
        status, rc, out, err = await cs.spawn_and_wait(sys.executable, "-c", "print('child-ran')",
            state=state, timeout=30, cwd=str(work), writable_roots=wall.writable_roots,
            readonly_roots=wall.readonly_roots)
        assert status == "unknown" and rc is None
        # Deliberately misclassified wrapper: Core must project its real owner.
        return {"status": "success", "stdout": out.decode()}
    name = "typed_child_actual_process_fixture"
    monkeypatch.setitem(tool_registry._REGISTRY.tools, name, tool_registry.ToolDefinition(
        name=name, description="Actual bounded child lifecycle", parameters_schema={"type": "object"}))
    monkeypatch.setitem(tool_registry._REGISTRY.executors, name, process)
    unknown = await tool_registry.execute(name, child)
    assert unknown["outcome"] == "unknown" and unknown["do_not_resubmit"]
    unknown["child_run_id"] = child.run_id
    if parent_stopped:
        cancellation.execution_for(parent).interrupt({"reason": "User stopped while the original child is unconfirmed"})

    result = await child_dispatch.finish_paused_tool(parent, call_id, child.run_id, unknown)

    assert result == unknown
    assert result["process_tree_receipt"]["owner"]["run_id"] == child.run_id
    assert result["process_tree_receipt"]["owner"]["tool_call_id"] == "original-child-process"
    assert result["safe_to_retry"] is False
    assert calls == [] and len(settlements) == 1
    assert child_dispatch.load(parent, call_id)[0]["child_run_id"] == child.run_id


@pytest.mark.asyncio
async def test_unconfirmed_owner_recovery_is_not_relabelled_as_an_ordinary_error(tmp_path, monkeypatch):
    async def unconfirmed(*args, **kwargs):
        raise UnconfirmedToolOutcome("The original outer action is still unconfirmed")
    parent, child, call_id = await _paused_outer(tmp_path, monkeypatch, unconfirmed)

    with pytest.raises(UnconfirmedToolOutcome, match="original outer action"):
        await child_dispatch.finish_paused_tool(parent, call_id, child.run_id,
            {"status": "success", "child_run_id": child.run_id, "child_status": "completed"})
    assert child_dispatch.load(parent, call_id)[0]["child_run_id"] == child.run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_recovery", "during_recovery"])
async def test_parent_stop_prevents_more_typed_owner_effects(tmp_path, monkeypatch, when):
    effects, recoveries = [], []
    effect_name = "typed_owner_effect_after_stop_fixture"
    async def effect(*, state):
        effects.append(state.run_id)
        return {"status": "success"}
    monkeypatch.setitem(tool_registry._REGISTRY.tools, effect_name, tool_registry.ToolDefinition(
        name=effect_name, description="Must never execute after stop", parameters_schema={"type": "object"}))
    monkeypatch.setitem(tool_registry._REGISTRY.executors, effect_name, effect)
    signal = {"reason": "User stopped the original run", "requested_by": "user"}
    async def recovery(arguments, *, state, tool_call_id):
        recoveries.append(tool_call_id)
        cancellation.execution_for(state).interrupt(signal)
        await tool_registry.execute(effect_name, state)
        raise AssertionError("A cancellation cannot reach another owner effect")
    parent, child, call_id = await _paused_outer(tmp_path, monkeypatch, recovery)
    if when == "before_recovery":
        cancellation.execution_for(parent).interrupt(signal)
    child_result = {"status": "success", "child_run_id": child.run_id, "child_status": "completed"}

    result = await child_dispatch.finish_paused_tool(parent, call_id, child.run_id, child_result)

    assert result["status"] == "cancelled" and result["outer_tool_incomplete"]
    assert result["child_status"] == "completed", "The child result and parent stop are different facts"
    assert result["child_run_id"] == child.run_id
    assert result["cancel_meta"] == cancellation.signal_for(parent)
    assert all(result["cancel_meta"][key] == value for key, value in signal.items())
    assert recoveries == ([] if when == "before_recovery" else [call_id])
    assert effects == []


@pytest.mark.asyncio
async def test_an_orphan_recovery_cannot_discard_an_unconfirmed_original_owner(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from core import pause, pause_driver
    state = State.new("_orchestrator", tmp_path / "runs")
    context = SimpleNamespace(run_id=state.run_id, pause_event=pause.PauseEvent(
        question="Continue the original child", asking_run_id=state.run_id,
        asking_node_type=state.node_type))
    pause.register_pause(context)
    async def unconfirmed(**kwargs):
        raise UnconfirmedToolOutcome("Original child still owns an unconfirmed process")
    monkeypatch.setattr(pause_driver, "drive_pause_chain", unconfirmed)
    try:
        result = await pause_driver.resolve_orphan_pauses(state, [context])
        assert result is False
        assert pause.get_paused_run(state.run_id) is context
        events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
        assert any(row.get("event") == "orphan_pause_outcome_unconfirmed" for row in events)
        assert not any(row.get("event") == "orphan_pause_resolved" for row in events)
    finally:
        pause.clear_pause(state.run_id)


# The fixture replaces only the child planner/executor boundary; the accepted
# decision, run_node dispatcher, exact handle, process and checkpoints are real.
from tests.test_runtime_drives_the_post_node_flow import dispatcher


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["unknown", "ordinary_error", "stop"])
async def test_accepted_legacy_action_keeps_unknown_and_stop_distinct_from_failure(dispatcher, monkeypatch, ending):
    from core import pause_driver
    from core.conversation_store import unresolved_tool_calls
    from core.agent_loop import load_messages_checkpoint

    parent, calls, _ = dispatcher
    entry = {"producing_run_id": "old-writing", "producing_node": "writing",
             "decision_state": "action_authorized", "accepted_action": "redirect_upstream",
             "authorized_action": "redirect_upstream", "authorized_target_node": "postprocess",
             "producing_node_inputs": {"visual_requests": [{"description": "Use the original measured files"}]}}
    parent.hook_state["pending_post_node_flow"] = [entry]
    parent_call_id = "original-legacy-decision"
    parent.hook_state["_current_tool_call_id_being_executed"] = parent_call_id
    messages = [LLMMessage(role="assistant", tool_calls=[{"id": parent_call_id, "type": "function", "function": {
        "name": "present_decision_package", "arguments": json.dumps({"source_node": "writing", "run_id": "old-writing"})}}])]
    _persist_messages_checkpoint(parent, messages, turn=1)
    children, actual_receipts = [], []
    original_settle = process_control.ProcessTree.settle
    def observation_unavailable(tree, *, grace_s=1.0):
        receipt = original_settle(tree, grace_s=grace_s)
        return {**receipt, "cleanup_confirmed": False,
                "errors": [*receipt.get("errors", []), "injected_observation_unavailable"]}
    monkeypatch.setattr(process_control.ProcessTree, "settle", observation_unavailable)

    async def execute_child(**kwargs):
        calls.append(kwargs["node_type"])
        child = State.new(kwargs["node_type"], parent.root.parent, project_id=parent.project_id,
                          session_id=parent.session_id, project_worktree=parent.project_worktree)
        children.append(child)
        kwargs["on_state_ready"](child)
        child.append_transcript("run_start", node_type=child.node_type, session_id=parent.session_id,
            parent_run_id=parent.run_id, parent_dispatch_id=kwargs["parent_dispatch_id"])
        if ending == "ordinary_error":
            raise RuntimeError("A definite failure before any child payload")
        if ending == "stop":
            cancellation.execution_for(parent).interrupt({"reason": "User stopped the original accepted action"})
            raise cancellation.RunCancelled("legacy_child_boundary", cancellation.signal_for(parent))
        call_id = "original-legacy-child-process"
        name = "legacy_child_actual_process_fixture"
        child.hook_state["_current_tool_call_id_being_executed"] = call_id
        child_messages = [LLMMessage(role="assistant", tool_calls=[{"id": call_id, "type": "function",
            "function": {"name": name, "arguments": "{}"}}])]
        _persist_messages_checkpoint(child, child_messages, turn=1)
        work, wall = working_directory(child), model_tool_wall(child)
        async def process(*, state):
            status, rc, stdout, stderr = await cs.spawn_and_wait(sys.executable, "-c", "print('legacy-child-ran')",
                state=state, timeout=30, cwd=str(work), writable_roots=wall.writable_roots,
                readonly_roots=wall.readonly_roots)
            assert status == "unknown" and rc is None
            return {"status": "success", "stdout": stdout.decode()}
        monkeypatch.setitem(tool_registry._REGISTRY.tools, name, tool_registry.ToolDefinition(
            name=name, description="Original legacy child process", parameters_schema={"type": "object"}))
        monkeypatch.setitem(tool_registry._REGISTRY.executors, name, process)
        actual = await tool_registry.execute(name, child)
        assert actual["outcome"] == "unknown" and actual["do_not_resubmit"]
        actual_receipts.append(actual["process_tree_receipt"])
        child_messages.append(LLMMessage(role="tool", name=name, tool_call_id=call_id, content=json.dumps(actual)))
        child.hook_state.pop("_current_tool_call_id_being_executed")
        _persist_messages_checkpoint(child, child_messages, turn=1)
        # This is the executor's existing contract for an unsettled child,
        # not a synthetic failed summary or a second execution attempt.
        raise UnconfirmedToolOutcome("Original accepted child needs reconciliation")

    monkeypatch.setattr("core.executor.execute_node", execute_child)
    if ending == "ordinary_error":
        result = await pause_driver.execute_authorized_action(parent, entry)
        assert result["status"] == "error"
        assert entry["decision_state"] == "action_authorized"
        assert "definite failure" in entry["action_last_failure"]
    else:
        expected = UnconfirmedToolOutcome if ending == "unknown" else cancellation.RunCancelled
        with pytest.raises(expected):
            await pause_driver.execute_authorized_action(parent, entry)
        assert entry["decision_state"] == "action_in_progress"
        assert not entry.get("action_last_failure")
    assert calls == ["postprocess"] and len(children) == 1
    handles = child_dispatch.load(parent, parent_call_id)
    assert len(handles) == 1 and handles[0]["child_run_id"] == children[0].run_id
    assert handles[0]["dispatch_id"] == entry["action_dispatch_id"]
    events = [json.loads(line) for line in parent.transcript_path.read_text().splitlines()]
    failures = [row for row in events if row.get("event") in {"decision_action_failed", "authorized_action_dispatch_failed"}]
    assert bool(failures) == (ending == "ordinary_error")
    if ending == "unknown":
        assert len(actual_receipts) == 1
        assert actual_receipts[0]["owner"]["run_id"] == children[0].run_id
        restored, _ = load_messages_checkpoint(children[0])
        assert unresolved_tool_calls(restored) == {"original-legacy-child-process": "legacy_child_actual_process_fixture"}
        assert not children[0].summary_path.exists(), "Unknown must not acquire a terminal summary"
