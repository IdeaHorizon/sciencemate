"""Actual native review routing; no claim that the model classified correctly."""
import json
import sys
from types import ModuleType

import pytest

from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, WorkScript


def test_revision_keeps_unassessed_history_addressable_without_reassigning_it():
    from core.review_observations import review_observations
    from nodes.writing.scientific_consultation import scientific_questions

    previous = {"concern_id": "old", "severity": "major", "title": "Old instrument calibration",
                "unassessed_in_current_review": True, "revision_disposition": "unverified"}
    reaffirmed = {"concern_id": "rechecked", "severity": "major", "title": "Reference standard still differs",
                  "unassessed_in_current_review": False, "revision_disposition": "unresolved"}
    new = {"concern_id": "new", "severity": "major", "title": "Control condition is absent"}
    opinion = {"concerns": [previous, reaffirmed, new]}
    view = review_observations(opinion)
    index = view["concern_index"]
    assert index["row_count"] == 3 and index["unassessed_previous_count"] == 1
    assert index["entries"][0]["index"] == 0 and index["entries"][0]["unassessed_in_current_review"]
    assert [(r["index"], r.get("unassessed_in_current_review")) for r in view["findings"]] == [
        (1, None), (2, None), (0, True)]
    assert scientific_questions({"concerns": [previous]}) == []
    assert scientific_questions(opinion) == [reaffirmed, new]
    assert scientific_questions(opinion, include_unassessed_previous=True) == opinion["concerns"]


@pytest.mark.asyncio
@pytest.mark.parametrize("issue_type,consult", [
    ("verdict_only", False), ("exposition", False), ("presentation", False), ("metadata", False),
    ("scientific", True), ("citation_support", True), (None, True), ("unrecognized_annotation", True),
])
async def test_major_editorial_repairs_return_to_author_while_scientific_or_unknown_disputes_reach_analysis(tmp_path, monkeypatch, issue_type, consult):
    from core.cancellation import current_state
    from shared.tools.run_node import _run_node_tool
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    class Classified(WorkScript):
        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type == "analysis" and not consult:
                pytest.fail("Purely editorial repair must not launch automatic research adjudication")
            result = await super().chat(messages, **kwargs)
            if state.node_type == "_reviewer" and result.tool_calls:
                call = result.tool_calls[0]["function"]
                if call["name"] == "submit_scientific_review":
                    args = json.loads(call["arguments"])
                    args["review"]["verdict"] = "major_concerns"
                    if issue_type == "verdict_only":
                        args["review"]["concerns"] = []
                    elif issue_type is not None:
                        args["review"]["concerns"][0]["issue_type"] = issue_type
                    call["arguments"] = json.dumps(args)
            return result
    visual = ModuleType("nodes.writing.visual_work")
    async def no_pdf(state, *, phase_key):
        return {"status": "unavailable", "pages_observed": []}
    visual.inspect_final_document = no_pdf
    monkeypatch.setitem(sys.modules, "nodes.writing.visual_work", visual)
    script = Classified(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success", result
    assert bool(script.analysis_calls) == consult
    assert len({identifier for identifier, _ in script.author_calls}) == 1
    work = json.loads((parent.root.parent / result["child_run_id"] / "writing_execution.json").read_text())
    assert work["scientific_assessment"]["scientific_approval_implied"] is False
    if not consult:
        assert work["scientific_assessment"]["status"] == "not_requested"

    if issue_type == "scientific":
        # On resume, the originally accepted phase owns both its inputs and result.
        # Reinterpreting the opinion after an upgrade could drop a paid/in-flight child.
        from core.state import State
        from core.runtime_phase import load
        from nodes.writing.scientific_consultation import assess_reported_science
        author = State.reopen("writing", parent.root.parent, result["child_run_id"],
            project_id=parent.project_id, tenant_id=parent.tenant_id,
            session_id=parent.session_id, project_worktree=parent.project_worktree)
        phase = load(author)["phases"]["scientific_consultation"]
        calls = len(script.analysis_calls)
        async def unexpected_reread(*args):
            pytest.fail("An accepted consultation must reconcile its saved dispatch")
        monkeypatch.setattr("nodes.writing.tools.w_deliver.read_native_critique", unexpected_reread)
        recovered = await assess_reported_science(
            author, review=work["scientific_read"], owner_digest=phase["intent"]["request_identity"])
        assert recovered["child_run_id"] == phase["result"]["child_run_id"]
        assert len(script.analysis_calls) == calls
