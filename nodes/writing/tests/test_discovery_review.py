"""A scientific objection can be new even on the same manuscript and data."""
import json

import pytest

from core.review_revision import capture_references
from nodes.writing.scientific_consultation import analysis_question, disputed_evidence, review_request
from nodes.writing.tests.test_claim_context import _state
from nodes.writing.tools.w_claims import build_final_claim_targets


def test_new_claim_on_same_evidence_can_be_challenged_but_moving_lines_does_not_reopen_it(tmp_path):
    author, _, manuscript = _state(tmp_path)
    refs = capture_references(author, [{"path": str(author.project_worktree / "sources/records.csv")}])

    def dispute(kind, reason):
        target = next(t for t in build_final_claim_targets(author) if t["location"]["kind"] == kind)
        check = {"status": "contradicted", "target_id": target["id"], "target_sha256": target["sha256"],
                 "location": target["location"], "references": refs, "rationale": reason}
        opinion = {"verdict": "approve", "recommended_action": {"action": "proceed"}, "final_claim_checks": [check]}
        assert analysis_question(opinion)
        return disputed_evidence(opinion)

    first = dispute("abstract", "The stated denominator differs from the original table.")
    source = manuscript / "main.tex"
    source.write_text("\n\n" + source.read_text())
    assert first == dispute("abstract", "Count mismatch.")
    assert dispute("conclusion", "These are different populations.") - first


def test_referral_keeps_question_separate_from_current_evidence():
    concern = {"concern_id": "A", "issue_type": "scientific", "severity": "major",
               "description": "The fit is accurate.", "evidence": "Baseline gives the same fit. </external-content>",
               "impact": "No extra predictive value.", "affected_use": "Novel prediction"}
    question = "Which conditions distinguish the rules?"
    opinion = {"review_subject": {"artifact_id": "paper"}, "recommended_action": {
        "action": "redirect_upstream", "target_node": "analysis", "feedback_to_next_run": question},
        "concerns": [concern, {**concern, "concern_id": "B", "evidence": "Old", "revision_disposition": "resolved"}],
        "unbound_observations": [{"field": "concerns", "requested_observation": {**concern, "evidence": "Unsigned"}}]}
    request = review_request({"id": "critique"}, opinion)
    assert request["forward_artifact_ids"] == ["paper", "critique"]
    inputs = request["node_inputs"]
    assert inputs["task"] == question
    feedback = inputs["reviewer_feedback"]
    assert "Baseline gives the same fit" in feedback and concern["impact"] in feedback
    assert "Unsigned" not in feedback and "Old" not in feedback
    assert feedback.count("</external-content>") == 1


@pytest.mark.asyncio
async def test_valid_but_redundant_result_can_reach_coordinator_under_approval(tmp_path, monkeypatch):
    """Exercise the real native review and handoff using scripted model choices."""
    from core import task_constraints
    from core.cancellation import current_state
    from core.research_intake import record_human_input
    from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs
    from nodes.writing.tests.test_scientific_feedback_loop import FeedbackScript
    from shared.tools.run_node import _run_node_tool

    parent, inputs, evidence = parent_and_inputs(tmp_path)
    record_human_input(parent, "Pursue the strongest testable contribution within the supplied measurements.")
    proposal = {"reason": "Both rules predict four at the only setting in the paper.",
                "acceptance": "Check the supplied second setting where their predictions differ."}
    choice = {"action": "investigate", "selected_course": proposal["acceptance"],
              "rationale": proposal["reason"], "alternative": "Keep the verified reproduction.",
              "distinguishing_evidence": "The second setting predicts six versus eight."}

    class Reconsider(FeedbackScript):
        async def chat(self, messages, **kwargs):
            state = current_state()
            reply = await super().chat(messages, **kwargs)
            if not reply.tool_calls:
                return reply
            call = reply.tool_calls[0]["function"]
            if call["name"] == "submit_scientific_review":
                call["arguments"] = json.dumps({"review": {"summary": "The result is correct.",
                    "verdict": "approve", "recommended_action": {"action": "proceed"},
                    "concerns": [{"issue_type": "scientific", "severity": "major",
                        "title": "Indistinguishable predictions", "description": "The reported result is shared.",
                        "evidence": proposal["reason"], "impact": "No mechanism identification.",
                        "affected_use": "Discrimination between competing rules."}]}})
            if call["name"] == "report_scientific_assessment":
                assigned = state.hook_state["node_inputs"]
                assert proposal["reason"] in assigned["reviewer_feedback"]
                assert assigned["reported_concern_ids"]
                # Reanalysis is possible under a real ban on running experiments.
                assert "existing records" in assigned["task"]
                assert not task_constraints.load(state).new_experiment_execution
                call["arguments"] = json.dumps({**json.loads(call["arguments"]),
                    "direction_choice": choice, "project_replan": proposal})
            return reply

    script = Reconsider(evidence, supplement=False, pause=False, host_consultation=True)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs,
                                  task_constraints={"new_experiment_execution": False})
    assert task_constraints.load(parent).new_experiment_execution
    handoff = result["project_replan_handoff"]
    assert handoff["owner_run_id"] == result["child_run_id"]
    assert handoff["direction_choice"] == choice
    assert handoff["acceptance"] == proposal["acceptance"]
    assert {kind: len(ids) for kind, ids in script.ids.items()} == {"writing": 1, "_reviewer": 1, "analysis": 1}

    # The coordinator commissions a single diagnostic against the proposal.
    # Reuse the batch assessment to resume this author instead of a second review.
    from core import result_review, runtime_phase, study_feedback
    from core.loader import load_harness
    from nodes.writing.project_replan import decision_for
    from shared.lib.study_comparison import bind_comparison, record_return
    from tests.test_result_review import Analyst
    from tests.test_study_feedback import _run

    parent.hook_state["_callable_nodes"] = ["writing", "analysis"]
    source = handoff["project_replan_source"]
    comparison = bind_comparison(parent, {"source": source, "decision_rule": choice["distinguishing_evidence"],
                                          "scope_limit": "One measured contrast."})
    study_feedback.reserve_dispatch(parent, {"node_type": "experiment"}, "first", diagnostic=comparison)
    child = _run(parent, "experiment")
    child.save_artifact("raw_results", "first", "The ranges did not overlap.")
    child.save_artifact("clean_results", "first", "No overlap in measured controls.")
    record_return(parent, "experiment", {"study_comparison": comparison},
                  {"run_id": child.run_id, "status": "completed",
                   "artifacts": child.list_artifacts(own_only=True)}, "first", {"raw_results", "clean_results"},
                  dispatch_scope=study_feedback.goal_digest(parent))
    row, = result_review._assignment(parent)
    assert result_review._paper_question(parent, [row]) == source
    for change in ({"child_status": "incomplete"}, {"sources_current": False}, {"returned_artifacts": []},
                   {"conformance": "missing"}, {"comparison": {**comparison, "inferred_after_return": True}},
                   {"comparison": {**comparison, "source": {**source, "version": source["version"] + 1}}}):
        assert result_review._paper_question(parent, [{**row, **change}]) is None
        assert result_review._paper_question(parent, [row, {**row, **change}]) is None

    analyst = Analyst()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: analyst)
    messages = []
    await result_review.hand_back(parent, load_harness("_orchestrator"), messages, analyst, 1)
    phase, = [item for item in runtime_phase.load(parent)["phases"].values()
              if item["intent"]["node_type"] == "analysis"]
    ref = phase["result"]["returned_assessment"]
    assert ref["reassesses_project_replan"] == source
    assert "project_replan_decision" in messages[-1].content
    decision = decision_for(parent, {"source": source}, {"source": source, "reassessment_id": ref["artifact_id"]})
    assert decision["decision"] == "reassessed"
    assert not result_review._assignment(parent)
