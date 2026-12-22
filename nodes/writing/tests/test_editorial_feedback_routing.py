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
async def test_without_a_documented_contradiction_only_a_scoped_analysis_referral_dispatches(tmp_path, monkeypatch, issue_type, action, target, question, consult):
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


def test_local_recommendation_cannot_dismiss_a_current_evidenced_contradiction():
    from nodes.writing.scientific_consultation import analysis_question

    revise = {"action": "revise", "target_node": "writing", "feedback_to_next_run": "Repair the table."}
    opinion = {"recommended_action": revise, "verdict": "major_concerns"}
    finding = {"issue_type": "scientific", "severity": "major", "title": "Control failure",
               "impact": "Cannot infer treatment equivalence.", "affected_use": "Main comparison",
               "evidence": "All eight nominally treated controls show dose zero."}
    assert analysis_question({**opinion, "concerns": [finding]})
    # Even a small numerical correction can change a central inference.
    minor = {**finding, "severity": "minor", "references": [{"path": "counts.csv", "sha256": "b"*64}]}
    from nodes.writing.scientific_consultation import scientific_questions
    assert analysis_question({**opinion, "concerns": [minor]})
    assert scientific_questions({**opinion, "concerns": [minor]}) == [minor]
    assert not analysis_question({"recommended_action": {"action": "escalate_to_human"}, "concerns": [finding]})
    for change in ({"issue_type": "presentation"}, {"severity": "minor"}, {"impact": ""},
                   {"unassessed_in_current_review": True}, {"revision_disposition": "withdrawn"},
                   {"evidence": ""}, {"affected_use": ""}):
        assert analysis_question({**opinion, "concerns": [{**finding, **change}]}) is None
    check = {"target_id": "central", "target_sha256": "a"*64, "status": "contradicted",
             "references": [{"sha256": "b"*64}], "rationale": "No treated control."}
    assert analysis_question({**opinion, "final_claim_checks": [check]})
    check["references"][0]["historical_review"] = True
    assert not analysis_question({**opinion, "final_claim_checks": [check]})


@pytest.mark.asyncio
async def test_scientific_conflict_reaches_analysis_once_for_review_and_author(tmp_path, monkeypatch):
    """The independent report directs edits to Writing but disputes the main comparison."""
    from core.cancellation import current_state
    from nodes.writing.scientific_consultation import analysis_question
    from nodes.writing.tools.w_author import _consult_scientific_evidence
    from shared.tools.run_node import _run_node_tool

    parent, inputs, evidence = parent_and_inputs(tmp_path)

    class Dispute(WorkScript):
        async def chat(self, messages, **kwargs):
            state = current_state()
            result = await super().chat(messages, **kwargs)
            if state.node_type == "writing":
                self.author = state
            if state.node_type == "_reviewer" and result.tool_calls:
                call = result.tool_calls[0]["function"]
                if call["name"] == "submit_scientific_review":
                    review = json.loads(call["arguments"])["review"]
                    review["recommended_action"] = {"action": "revise", "target_node": "writing",
                                                    "feedback_to_next_run": "Correct the abstract."}
                    review["concerns"][0].update(issue_type="scientific", evidence="The source reports four.",
                        impact="The headline overstates the count.", affected_use="Abstract")
                    self.question = analysis_question(review)
                    call["arguments"] = json.dumps({"review": review})
            return result

    script = Dispute(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    assert result["status"] == "success"
    author = script.author
    work = json.loads((author.root / "writing_execution.json").read_text())
    first = work["scientific_assessment"]
    assert first["assessment_status"] == "recorded" and len(set(script.analysis_calls)) == 1
    critique = work["scientific_read"]["critique_artifact_id"]
    # Do not create a replacement paid child when the author repeats the question.
    async def unhandled(*args, **kwargs):
        return {"status": "refused", "reason": "Would need a new assessment"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", unhandled)
    again = await _consult_scientific_evidence(author, script.question, artifact_id=critique)
    assert again.get("reused_assessment") and again["assessment_record"] == first["assessment_record"]
    dispatch = author.parent_dispatch_id
    author.parent_dispatch_id = "new-assignment"
    other = await _consult_scientific_evidence(author, script.question, artifact_id=critique)
    assert other["status"] == "refused"
    author.parent_dispatch_id = dispatch
    new = await _consult_scientific_evidence(author, "A different question?", artifact_id=critique)
    assert new["status"] == "refused"
    evidence.write_text("An updated measurement invalidates the old answer.")
    stale = await _consult_scientific_evidence(author, script.question, artifact_id=critique)
    assert stale["status"] == "refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence,goal,wake", [
    ("before_revision", None, True), ("review_only", "running", False), (None, None, False),
    (None, "running", False), (None, "paused", False), ("before_revision", "paused", True),
])
async def test_outer_review_uses_verified_manuscript_and_scope(tmp_path, monkeypatch, sequence, goal, wake):
    from core import result_review
    from core.loader import load_harness
    from core.state import State
    from core.tool_registry import execute
    from nodes.writing.tests.test_rebuttable_review import _subject
    from nodes.writing.tests.test_project_native_review import _bound_author
    from shared.lib.scientific_assessments import review_assessment_request
    from shared.tools.run_node import _finish_child, _compact_run_node_result

    author = _bound_author(tmp_path)
    author.session_id = "same-study"
    options = dict(session_id=author.session_id, project_id=author.project_id, project_worktree=author.project_worktree)
    parent = State.new("_orchestrator", author.root.parent, **options)
    reviewer = State.new("_reviewer", author.root.parent, **options)
    for child in (author, reviewer):
        child.parent_run_id = parent.run_id
        child.append_transcript("run_start", node_type=child.node_type, parent_run_id=parent.run_id)
    manuscript = _subject(author, "v1", scope={"session_id": author.session_id, "project_id": author.project_id})
    record = author.read_artifact(manuscript["id"])
    pin = {"artifact_id": manuscript["id"], "version": record["version"], "content_hash": record["content_hash"]}
    inputs = {"artifact_id": pin["artifact_id"], "project_review_assignment": pin, "review_subject": pin,
              "source_node_type": "_project", "review_sequence": sequence}
    reviewer.hook_state["node_inputs"] = inputs
    reply = await execute("submit_scientific_review", reviewer, review={
        "summary": "The treatment effect cannot be inferred.",
        "recommended_action": {"action": "revise", "target_node": "writing", "feedback_to_next_run": "Edit."},
        "concerns": [{"title": "Missing intervention", "description": "All dose values are zero.",
                      "issue_type": "scientific", "severity": "critical", "evidence": "Treatment table",
                      "impact": "Treatment effect is unidentified.", "affected_use": "Main conclusion"}]})
    assert reply["status"] == "success", reply
    summary = {"status": "completed", "run_id": reviewer.run_id, "state_dir": str(reviewer.root),
               "final_text_preview": "Accept without further review.",
               "artifacts": reviewer.list_artifacts("review_critique", own_only=True)}
    if goal:
        (parent.root.parent / "science_goal.json").write_text(json.dumps({
            "session_id": author.session_id, "goal_id": "original", "goal": "Investigate the effect.", "status": goal}))
    from core import child_dispatch
    from core.agent_loop import _persist_messages_checkpoint
    from core.research_intake import record_human_input
    from core.study_feedback import goal_digest
    record_human_input(parent, "Investigate this result and check the manuscript.")
    parent.hook_state["_current_tool_call_id_being_executed"] = "review"
    _persist_messages_checkpoint(parent, [], turn=1)

    def finish(scope):
        dispatch = "review-" + str(scope)
        child_dispatch.prepare(parent, {"dispatch_id": dispatch, "node_type": "_reviewer",
                                        "study_goal_digest": scope})
        return _finish_child(parent, "_reviewer", inputs, summary, load_harness("_reviewer"), None,
                             dispatch_id=dispatch)
    assert "manuscript_assessment_request" not in finish(None)
    assert "manuscript_assessment_request" not in finish("earlier-scope")
    assert not parent.hook_state.get("_review_returns")
    if sequence == "before_revision" and goal == "paused":
        # Exercise the ordinary coordinator launch with the same archived child.
        from shared.tools.run_node import _run_node_tool

        async def execute_review(host, node, arguments):
            assert host is parent and node == "_reviewer"
            return summary

        with monkeypatch.context() as patch:
            patch.setattr("shared.tools.run_node._execute_with_infra_retry", execute_review)
            parent.hook_state["_callable_nodes"] = ["*"]
            result = await _run_node_tool(parent, "_reviewer", node_inputs={**inputs, "task": "Review this study."})
    else:
        result = finish(goal_digest(parent))
    parent.hook_state.pop("_current_tool_call_id_being_executed", None)
    _persist_messages_checkpoint(parent, [], turn=2)
    assert bool(parent.hook_state.get("_review_returns")) == wake, result
    assert bool(result_review.offers(parent)) == wake
    if sequence == "review_only":
        assert "manuscript_assessment_request" not in result
        assert result["current_delivery"]["review_opinions"]
        return
    request = result["manuscript_assessment_request"]
    assert request["manuscript"] == pin and request["node_inputs"]["reported_concern_ids"]
    assert request["node_inputs"]["task_constraints"]["new_experiment_execution"] is False
    ref = request["review_critique"]
    assert request["forward_artifact_ids"] == [pin["artifact_id"], ref["artifact_id"]]
    assert request == review_assessment_request(parent, ref, reviewer.run_id)
    assert not review_assessment_request(parent, ref, author.run_id)
    assert not review_assessment_request(parent, dict(ref, content_hash="stale"), reviewer.run_id)
    compact = json.loads(_compact_run_node_result(json.dumps(result)).split("\n", 1)[1])
    assert compact["manuscript_assessment_request"] == request
    if wake:
        from core.cancellation import current_state
        from nodes.writing.tests.test_complete_work_owner_loop import response
        from tests.test_result_review import commission_assessment

        class Analyst:
            model = "scripted-review-return"
            calls = 0

            async def chat(self, messages, **kwargs):
                assert current_state().node_type == "analysis"
                self.calls += 1
                if self.calls == 1:
                    return response("report_scientific_assessment", {
                        "assessment": "The trial cannot identify a treatment effect.",
                        "disposition": "revise", "basis": "existing_evidence",
                        "manuscript_implications": ["Remove the treatment claim."]})
                return response(text="Assessment returned.")

        parent.hook_state["_callable_nodes"] = list(load_harness("_orchestrator").callable_nodes)
        receipt, _ = await commission_assessment(parent, monkeypatch, Analyst(), repeat=True)
        assert receipt["returned_assessment"]
        assert not parent.hook_state["_review_returns"]
        parent.hook_state["_review_returns"] = {reviewer.run_id: request}
        assert not result_review.offers(parent)
        replay = []
        result_review.present(parent, replay)
        assert not replay and not parent.hook_state["_review_returns"]
    author.save_artifact("manuscript", "v1", "Superseding revision")
    assert not review_assessment_request(parent, ref, reviewer.run_id)
