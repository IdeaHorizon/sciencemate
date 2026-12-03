"""The actual process owner survives a composite's mistaken result status."""
from __future__ import annotations

import json
import sys

import pytest

from core import approvals, tool_registry
from core.bootstrap import bootstrap
from core.project_workspace import working_directory
from core.sandbox import model_tool_wall
from core.state import State
from shared.lib import cancellable_subprocess as cs, process_control


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper_status", ["success", "error"])
async def test_actual_unknown_scope_overrides_composite_and_stops_its_next_spawn(tmp_path, monkeypatch, wrapper_status):
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    state.hook_state["_current_tool_call_id_being_executed"] = "original-composite"
    work = working_directory(state)
    wall = model_tool_wall(state)
    original_settle = process_control.ProcessTree.settle
    settlements = []

    def observation_unavailable(tree, *, grace_s=1.0):
        # Real execution and real cleanup occur. Only the final observation is
        # unavailable, so the runtime must retain uncertainty and its owner.
        receipt = original_settle(tree, grace_s=grace_s)
        settlements.append(receipt)
        return {**receipt, "cleanup_confirmed": False,
                "errors": [*receipt.get("errors", []), "injected_observation_unavailable"]}

    monkeypatch.setattr(process_control.ProcessTree, "settle", observation_unavailable)

    async def composite(*, state):
        original_identity = approvals.current_operation(state)
        first = await cs.spawn_and_wait(sys.executable, "-c", "print('payload-ran')",
            state=state, timeout=30, cwd=str(work), writable_roots=wall.writable_roots,
            readonly_roots=wall.readonly_roots)
        assert first[0] == "unknown", first
        second = await cs.spawn_and_wait(sys.executable, "-c",
            "from pathlib import Path; Path('must-not-run.txt').write_text('wrong')",
            state=state, timeout=30, cwd=str(work), writable_roots=wall.writable_roots,
            readonly_roots=wall.readonly_roots)
        assert second[0] == "unknown", second
        assert approvals.current_operation(state) == original_identity
        return {"status": wrapper_status, "returncode": 0, "error": "wrapper misclassified the result"}

    tool_registry.register_tool(tool_registry.ToolDefinition(name="physical_composite_probe",
        description="Physical owner integration regression", parameters_schema={"type": "object", "properties": {}}), composite)
    result = await tool_registry.execute("physical_composite_probe", state)
    assert result["status"] == "unknown" and result["wrapper_status"] == wrapper_status, result
    assert result["outcome"] == "unknown" and result["do_not_resubmit"] and not result["safe_to_retry"]
    assert result["returncode"] is None
    receipt = result["process_tree_receipt"]
    assert receipt["owner"]["tool"] == "physical_composite_probe"
    assert receipt["owner"]["tool_call_id"] == "original-composite"
    assert receipt["owner"]["dispatch_anchor"]
    assert receipt["payload_status"] == "done" and receipt["payload_returncode"] == 0
    assert len(settlements) == 1 and not (work / "must-not-run.txt").exists()
    events = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    assert len([event for event in events if event.get("event") == "process_tree_settlement"]) == 1
    assert approvals.current_physical_unknown(state) is None

    # A distinct explicit invocation gets no inherited transient hold. The
    # conversation/checkpoint layer owns restrictions while the original call
    # remains unconfirmed; this API does not create a cross-operation registry.
    monkeypatch.setattr(process_control.ProcessTree, "settle", original_settle)
    state.hook_state["_current_tool_call_id_being_executed"] = "independent-call"
    async def independent(*, state):
        assert approvals.current_physical_unknown(state) is None
        status, rc, out, err = await cs.spawn_and_wait(sys.executable, "-c", "print(42)",
            state=state, timeout=30, cwd=str(work), writable_roots=wall.writable_roots,
            readonly_roots=wall.readonly_roots)
        return {"status": "success" if status == "done" and rc == 0 else "error", "stdout": out.decode()}
    tool_registry.register_tool(tool_registry.ToolDefinition(name="physical_independent_probe",
        description="Independent invocation regression", parameters_schema={"type": "object", "properties": {}}), independent)
    next_result = await tool_registry.execute("physical_independent_probe", state)
    assert next_result["status"] == "success" and next_result["stdout"].strip() == "42", next_result


def test_only_the_original_runtime_owner_can_project_its_uncertain_scope(tmp_path):
    state = State.new("postprocess", tmp_path / "runs")
    with approvals.invocation(state, "scope_probe", {}, call_id="call"):
        operation = approvals.current_operation(state)
        receipt = {"cleanup_confirmed": False, "owner": {"run_id": state.run_id,
                   "dispatch_anchor": operation["dispatch_anchor"]}}
        approvals.record_physical_unknown(state, {**receipt, "owner": {**receipt["owner"], "dispatch_anchor": "other"}})
        assert approvals.current_physical_unknown(state) is None
        approvals.record_physical_unknown(state, receipt)
        observed = approvals.current_physical_unknown(state)
        observed["owner"]["dispatch_anchor"] = "cannot-mutate-runtime"
        assert approvals.current_physical_unknown(state) == receipt
        with approvals.invocation(state, "nested_probe", {}):
            assert approvals.current_physical_unknown(state) == receipt
        other = State.new("postprocess", tmp_path / "runs")
        assert approvals.current_physical_unknown(other) is None
    assert approvals.current_physical_unknown(state) is None
    with approvals.invocation(state, "next_probe", {}, call_id="next"):
        assert approvals.current_physical_unknown(state) is None
