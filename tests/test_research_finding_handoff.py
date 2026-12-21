"""A successful child can return a consequential observation without reopening work."""
import json

import pytest

from core.agent_loop import LoopResult
from core.bootstrap import bootstrap
from core.executor import finalize_run
from core.harness import NodeHarness
from core.state import State
from core.task_outcome import task_outcome
from nodes.data.tools.deliver import deliver_data
from nodes.experiment.tools import finish, run_bootstrap, safe_bash
from shared.tools.run_node import _finish_child


async def _handoff(child, tmp_path, outcome):
    parent = State.new("_orchestrator", tmp_path)
    harness = NodeHarness(node_type=child.node_type)
    summary = await finalize_run(child, harness, LoopResult(final_text="x" * 2000, turns=1, messages=[]), None)
    result = _finish_child(parent, child.node_type, {}, summary, harness, None)
    assert result["status"] == ("success" if outcome == "success" else "incomplete")
    assert result["node_task_outcome"]["outcome"] == outcome
    info = result["node_task_outcome"]["findings"]
    ref = info["detail_ref"]
    assert ref["run_id"] == child.run_id
    evidence = parent.read_artifact(ref["artifact_id"])
    assert (ref["content_hash"], ref["version"]) == (evidence["content_hash"], evidence["version"])
    return info, json.loads(evidence["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,withdraw", [("success", False), ("partial", False), ("success", True)])
async def test_experiment_preserves_proposed_check_and_sealed_observation(tmp_path, outcome, withdraw):
    bootstrap()
    child = State.new("experiment", tmp_path)
    child.hook_state["node_inputs"] = {
        "experiment_spec": "Compare signed differences under A and B.", "scope": "scientific",
        "prereg_assignment": {"kind": "none", "reason": "pilot"},
    }
    await run_bootstrap.establish(child)
    observed = await safe_bash._safe_run_bash(child, cmd='echo "$((5-4)) $((3-4))"', timeout=10)
    assert observed["status"] == "success" and observed["stdout_tail"].strip() == "1 -1", observed
    args = dict(outcome=outcome, summary="Paired differences in stdout change sign (+1, -1).",
                next_step="Reprocess both conditions with the same calibration.")
    first = await finish._finish_for_model(child, **args)
    assert first["status"] == "success", first
    replay = await finish._finish_for_model(child, **args)
    assert replay["reused_manifest"] and replay["closure_id"] == first["closure_id"]
    if withdraw:
        assert task_outcome(child)["findings"]["pending"] == args["next_step"]
        revised = await finish._finish_for_model(child, outcome=outcome, summary=args["summary"])
        assert revised["revision"] > first["revision"]
        assert "findings" not in task_outcome(child)
        return
    info, payload = await _handoff(child, tmp_path, outcome)
    assert info["detail_ref"]["field"] == "/delivery"
    assert info["pending"] == payload["delivery"]["next_step"] == args["next_step"]
    assert info["example"] == payload["delivery"]["summary"] == args["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "partial"])
async def test_data_findings_point_to_the_observed_records(tmp_path, outcome):
    bootstrap()
    child = State.new("data", tmp_path)
    child.hook_state["node_inputs"] = {"spec": "Save an inspection report."}
    findings = ["Raw rows 5–8 use a different unit.", "No inversion after conversion."]
    await deliver_data(child, summary="Unit check", findings=findings, outcome=outcome)
    info, payload = await _handoff(child, tmp_path, outcome)
    assert info["detail_ref"]["field"] == "/findings"
    assert info["counts"]["findings"] == len(findings)
    assert info["example"] == findings[0]
    assert payload["findings"] == findings
    assert payload["quality_status"] == "unverified"
