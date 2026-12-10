"""Actual native review routing; no claim that the model classified correctly."""
import json
import sys
from types import ModuleType

import pytest

from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, WorkScript


def test_revision_keeps_unassessed_history_addressable_without_reassigning_it():
    from core.review_observations import review_observations
    from nodes.writing.scientific_consultation import revision_questions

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
    assert revision_questions({"concerns": [previous]}) == []
    assert revision_questions(opinion) == [reaffirmed, new]
    assert revision_questions(opinion, include_unassessed_previous=True) == opinion["concerns"]


@pytest.mark.asyncio
@pytest.mark.parametrize("issue_type,action,target,question,consult", [
    ("citation_support", None, None, "", False),  # major finding without a referral
    ("citation_support", "revise", "writing", "Correct the delivery statement or supply the code.", False),
    ("scientific", "redirect_upstream", "literature", "Check the cited edition.", False),
    ("scientific", "redirect_upstream", "analysis", "  ", False),
    ("scientific", "redirect_upstream", "analysis", "Recompute the paired interval.", True),
])
async def test_only_a_scoped_analysis_referral_dispatches(tmp_path, monkeypatch, issue_type, action, target, question, consult):
    from core.cancellation import current_state
    from shared.tools.run_node import _run_node_tool
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    class Classified(WorkScript):
        author_saw_package_issue = False

        async def chat(self, messages, **kwargs):
            state = current_state()
            if state.node_type == "writing":
                self.author_saw_package_issue |= any("Promised code is missing" in (m.content or "") for m in messages)
            if state.node_type == "analysis":
                assert consult, "The native review did not refer a concrete question to Analysis"
                assert any(question in (m.content or "") for m in messages)
            result = await super().chat(messages, **kwargs)
            if state.node_type == "_reviewer" and result.tool_calls:
                call = result.tool_calls[0]["function"]
                if call["name"] == "submit_scientific_review":
                    args = json.loads(call["arguments"])
                    args["review"]["verdict"] = "major_concerns"
                    concern = args["review"]["concerns"][0]
                    concern["issue_type"] = issue_type
                    if issue_type == "citation_support":
                        args["review"].pop("verdict", None)  # An incomplete opinion is still actionable.
                        concern.update(title="Promised code is missing from the reader package",
                                       description="The manuscript says code is attached; the supplied ZIP contains none.")
                    args["review"].pop("recommended_action", None)
                    if action:
                        args["review"]["recommended_action"] = {"action": action, "feedback_to_next_run": question}
                        if target:
                            args["review"]["recommended_action"]["target_node"] = target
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
    if issue_type == "citation_support":
        assert script.author_saw_package_issue
    assert len({identifier for identifier, _ in script.author_calls}) == 1
    work = json.loads((parent.root.parent / result["child_run_id"] / "writing_execution.json").read_text())
    assert work["scientific_assessment"]["scientific_approval_implied"] is False
    if not consult:
        assert work["scientific_assessment"]["status"] == "not_requested"

    if consult:
        # On resume, the originally accepted phase owns both its inputs and result.
        # Reinterpreting the opinion after an upgrade could drop a paid/in-flight child.
        from core.state import State
        from core.runtime_phase import load
        from nodes.writing.scientific_consultation import assess_reported_science
        author = State.reopen("writing", parent.root.parent, result["child_run_id"],
            project_id=parent.project_id, tenant_id=parent.tenant_id,
            session_id=parent.session_id, project_worktree=parent.project_worktree)
        phase = load(author)["phases"]["scientific_consultation"]
        assert phase["intent"]["node_inputs"]["task"] == question
        answer = author.read_artifact(work["scientific_assessment"]["assessment_record"]["artifact_id"])
        assert answer["metadata"]["question"] == question
        calls = len(script.analysis_calls)
        async def unexpected_reread(*args):
            pytest.fail("An accepted consultation must reconcile its saved dispatch")
        monkeypatch.setattr("nodes.writing.tools.w_deliver.read_native_critique", unexpected_reread)
        recovered = await assess_reported_science(
            author, review=work["scientific_read"], owner_digest=phase["intent"]["request_identity"])
        assert recovered["child_run_id"] == phase["result"]["child_run_id"]
        assert len(script.analysis_calls) == calls

def test_local_repair_requires_current_independent_revision_request():
    from nodes.writing.scientific_consultation import local_revision_findings
    current = {"severity": "minor", "description": "Table caption and main-text uncertainty differ"}
    carried = {**current, "unassessed_in_current_review": True}
    suggested = {**current, "severity": "suggestion"}
    opinion = {"concerns": [carried, current, suggested], "verdict": "approve_with_revisions"}
    assert local_revision_findings(opinion) == [current]
    assert not local_revision_findings({**opinion, "verdict": "approve"})
    assert not local_revision_findings({**opinion, "recommended_action": {
        "action": "proceed", "feedback_to_next_run": "No more revision needed."}})

def test_evidenced_scientific_redirect_reaches_analysis_despite_minor_label():
    from nodes.writing.scientific_consultation import scientific_questions
    issue = {"severity": "minor", "issue_type": "scientific", "summary": "Shared units change the estimand",
             "references": [{"path": "study.csv", "sha256": "a"*64}]}
    opinion = {"concerns": [issue], "recommended_action": {"action": "redirect_upstream", "target_node": "analysis"}}
    assert scientific_questions(opinion) == [issue]
    assert not scientific_questions({**opinion, "concerns": [{**issue, "issue_type": "presentation"}]})
