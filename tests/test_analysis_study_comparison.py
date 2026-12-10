"""A native Analysis -> Derivation return, with only the provider scripted."""
import json

import pytest

from core.bootstrap import bootstrap
from core.state import State
from core.tool_registry import execute
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, response
from shared.tools.run_node import _compact_run_node_result, _run_node_tool


@pytest.mark.asyncio
async def test_original_decision_compares_to_real_child_versions(tmp_path, monkeypatch):
    bootstrap()
    host, _, _ = parent_and_inputs(tmp_path)
    state = State.new("analysis", host.root.parent, project_id=host.project_id, session_id=host.session_id,
                      project_worktree=host.project_worktree)
    state.hook_state["_callable_nodes"] = ["derivation"]
    source = state.save_artifact("research_plan", "comparison", "Original signed argument only.")
    rule = {"source": {"artifact_id": source["id"]}, "decision_rule": "A counterexample defeats the universal claim.",
            "scope_limit": "A check at one value cannot establish a universal identity."}
    calls = []
    class Script:
        model = "scripted-one-point-derivation"

        async def chat(self, messages, **kwargs):
            from core.cancellation import current_state
            child = current_state()
            calls.append(child.run_id)
            if len(calls) == 1:
                assert child.hook_state["node_inputs"]["study_comparison"]["source"]["version"] == 1
                # Another edit while the child is running must not replace its assigned plan.
                state.save_artifact("research_plan", "comparison", "Edited plan.")
                return response("save_artifact", {"artifact_type": "derivation_log", "name": "one_point",
                                "content": "At x=2, x*x=4. General case was not checked."}, call_id="write-result")
            return response(text="Returned the point evaluation and its limit.")
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: Script())
    invalid = await _run_node_tool(state, "derivation", task="Check the given relation.",
        node_inputs={"study_comparison": {**rule, "source": {"artifact_id": source["id"], "version": 1, "content_hash": "wrong"}}})
    assert invalid["error_code"] == "invalid_study_comparison" and not calls

    out = await _run_node_tool(state, "derivation", task="Check the given relation.",
                               node_inputs={"study_comparison": rule})
    receipt = out["study_comparison_result"]
    assert len(set(calls)) == 1 and receipt["child_run_id"] == calls[0]
    assert receipt["comparison"] == {**rule, "source": {"artifact_id": source["id"], "version": 1, "content_hash": source["content_hash"]}}
    assert receipt["analysis_run_id"] == state.run_id
    result = state.read_artifact("derivation_log__one_point")
    assert result["content"] == "At x=2, x*x=4. General case was not checked."
    assert receipt["returned_artifacts"] == [{"artifact_id": "derivation_log__one_point", "artifact_type": "derivation_log",
                                             "version": 1, "content_hash": result["content_hash"]}]
    assert receipt["dispatch_id"] in _compact_run_node_result(json.dumps(out))
    args = {"assessment": "The relation holds at 2. Generality remains unresolved.", "disposition": "unresolved",
            "study_dispatch_id": receipt["dispatch_id"]}
    wrong_run = await execute("report_scientific_assessment", state, **{**args, "study_dispatch_id": "unrelated"})
    assert wrong_run["status"] == "error"
    first = await execute("report_scientific_assessment", state, **args)
    repeated = await execute("report_scientific_assessment", state, **args)
    assert first["status"] == repeated["status"] == "success"
    assert first["version"] == repeated["version"] == 1 and repeated["reused"]
    assert state.read_artifact(first["id"])["metadata"]["study_comparison_result"] == receipt
    corrected = await execute("report_scientific_assessment", state, **{**args, "assessment": "Only this point can be retained."})
    assert corrected["version"] == 2
