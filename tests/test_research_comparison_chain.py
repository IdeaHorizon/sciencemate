"""Keep a proposed discriminator visible until its own test is actually interpreted."""
import json

import pytest

from core import continuous_research as chain, research_followup, result_review, study_feedback
from core.agent_loop import run_loop
from core.conversation_store import restore_snapshot, state_snapshot
from core.llm import LLMMessage
from core.loader import load_harness
from nodes.writing.tests.test_complete_work_owner_loop import response
from tests import test_research_followup as followup, test_research_target as targets
from tests.test_continuous_research_decisions import opinion
from tests.test_result_review import commission_assessment

owner = followup.owner
project = followup.project


async def _diagnose(owner, monkeypatch, source, key):
    class Derivation:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response("save_artifact", {
                    "artifact_type": "derivation_log", "name": key,
                    "content": f"For {key}, both calibrations remove the reversal."
                }, call_id="save")
            return response(text="The sign depends on calibration.")

    class Coordinator:
        async def chat(self, messages, **kwargs):
            return response("run_node", {
                "node_type": "derivation", "task": "Cross the two calibrations.",
                "node_inputs": {"study_comparison": {
                    "source": source, "decision_rule": "A sign change refutes invariance.",
                    "scope_limit": "A diagnostic only.", "question_ids": [key],
                }},
            }, call_id="test-" + key)

    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: Derivation())
    out = await run_loop(load_harness("_orchestrator"), owner,
                         [LLMMessage(role="user", content=followup.QUESTION)], Coordinator(),
                         yield_after_tools=("run_node",))
    first = out.tool_calls[0]["result"]
    assert first.get("study_comparison_result"), first
    return first["study_comparison_result"]["dispatch_id"]


@pytest.mark.asyncio
async def test_only_the_right_probe_and_actual_assessment_close_the_chain(owner, monkeypatch):
    analyst = targets.start(owner)
    owner.hook_state["_callable_nodes"].append("derivation")
    await targets.save(analyst, targets.A, targets.B)
    assert (await targets.select(owner, targets.request(owner, ["A"])))["status"] == "success"
    await followup.review(owner, monkeypatch)
    plan = chain.current_replan(owner)
    assert plan["step"] == "test"
    assert followup.LEAD["distinguishing_evidence"] in chain.inspection(owner)
    sibling = await _diagnose(owner, monkeypatch, plan["source"], "B")
    assert chain.dispatch_stage(owner)["step"] == "test"
    assert research_followup.before_finish(owner)
    saved = json.loads(json.dumps(state_snapshot(owner)))
    restore_snapshot(owner, saved)
    primary = await _diagnose(owner, monkeypatch, plan["source"], "A")
    assert primary != sibling
    assert chain.dispatch_stage(owner)["step"] == "review"
    assert primary in chain.inspection(owner)
    assert not owner.hook_state["_research_followup"]["pending"]
    assert {r["dispatch_id"] for r in result_review._assignment(owner)} == {primary, sibling}
    assert not chain.note_child(owner, dict(replan_stage=chain.dispatch_stage(owner)),
                                opinion("uncited", study_action="stop", direction_choice={}))
    assert chain.dispatch_stage(owner)["step"] == "review"

    class Decision:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response("report_scientific_assessment", {
                    "assessment": "The sign change requires matched calibration.",
                    "disposition": "revise", "basis": "existing_evidence",
                    "study_dispatch_ids": [primary, sibling],
                })
            return response(text="Only the calibration dependency is supported.")

    await commission_assessment(owner, monkeypatch, Decision(), yield_after_return=True)
    assert not chain.current_replan(owner)
    assert not chain.inspection(owner)
    assert all(not r["owed_by"] for r in study_feedback.study_status(owner))


def _proposal(owner):
    owner.hook_state.update(autonomy_mode=chain.MODE, continuous_loop=True)
    result = opinion("proposed")
    ref = dict(artifact_id="proposal", version=1, content_hash="formal proposal")
    result["task_proposals"] = dict(proposals=[
        dict(reference=ref, status="ready",
             tasks=[dict(key=key, test_id="confirm-" + key, question_ids=[key])
                    for key in ("M", "S")])
    ])
    chain.note_child(owner, {"dispatch_id": "design"}, result)
    assert research_followup.consider(owner, result, {"reconsider_direction": True})
    launch = dict(dispatch_id="study", replan_stage=chain.dispatch_stage(owner),
                  study_goal_digest=study_feedback.available_goal_digest(owner),
                  execution=dict(human_intake_ref=owner.hook_state["human_intake_ref"]))
    return launch, ref


@pytest.mark.parametrize("formal", [True, False])
@pytest.mark.parametrize("fault", [
    "child", "dispatch", "stage", "intake", "binding", "goal", "rule", "inferred",
    "status", "side", "question", "issue", "changed_rule", "conformance",
])
def test_bad_probe_does_not_clear_either_obligation(owner, monkeypatch, formal, fault):
    from copy import deepcopy

    monkeypatch.setattr("core.research_target.current",
                        lambda state: dict(required_all=["M"], required_issues=["control"]))
    launch, ref = _proposal(owner)
    source = chain.current_replan(owner)["source"]
    comparison = dict(source={"artifact_id": "protocol"} if formal else source,
                      question_ids=["M"], issue_ids=["control"], decision_rule="Matched contrast")
    receipt = dict(comparison=comparison, dispatch_id="study", child_run_id="child",
                   conformance="passed" if formal else "not_applicable",
                   question_ids=["M"], returned_artifacts=[{"artifact_id": "measurement"}])
    if formal:
        receipt.update(proposal=ref, task_key="M", test_id="confirm-M")
    result = dict(child_node_type="experiment", child_status="completed", child_run_id="child",
                  study_comparison_result=receipt)
    clean = deepcopy((launch, result))
    if fault == "child":
        receipt["child_run_id"] = "other"
    if fault == "dispatch":
        receipt["dispatch_id"] = "other"
    if fault == "stage":
        launch["replan_stage"]["id"] = "other"
    if fault == "intake":
        launch["execution"]["human_intake_ref"] = {"id": "other"}
    if fault == "binding":
        launch["research_target_binding"] = "other"
    if fault == "goal":
        launch["study_goal_digest"] = "other"
    if fault == "rule":
        comparison["decision_rule"] = "  "
    if fault == "inferred":
        comparison["inferred_after_return"] = True
    if fault == "status":
        result["child_status"] = "incomplete"
    if fault == "side":
        comparison["question_ids"] = receipt["question_ids"] = ["S"]
        receipt.update(task_key="S", test_id="confirm-S")
    if fault == "question":
        receipt["question_ids"] = ["S"]
    if fault == "issue":
        comparison["issue_ids"] = ["unrelated"]
    if fault == "changed_rule":
        launch["execution"]["node_inputs"] = dict(study_comparison=dict(comparison, decision_rule="other"))
    if fault == "conformance":
        receipt["conformance"] = "missing"
    assert not research_followup.note_comparison(owner, result)
    assert not chain.note_child(owner, launch, result)
    assert chain.current_replan(owner)["step"] == "test"
    assert owner.hook_state["_research_followup"]["pending"]
    assert chain.note_child(owner, *clean)
    assert not owner.hook_state["_research_followup"]["pending"]
    assert chain.current_replan(owner)["step"] == "review"
    assert not chain.note_child(owner, *clean)


def test_a_documented_change_of_course_retires_only_its_own_probe(owner):
    launch, _ = _proposal(owner)
    sibling = opinion("sibling")
    research_followup.consider(owner, sibling, {"reconsider_direction": True})
    research_followup.resolve(owner, "sibling", "The design is not identifiable.")
    assert chain.dispatch_stage(owner) == launch["replan_stage"]
    owner._child_dispatches = {"in-flight": dict(launch, node_type="experiment")}
    reminder = chain.inspection(owner)
    assert "in-flight" in reminder
    assert followup.LEAD["distinguishing_evidence"] in reminder
    assert json.dumps(chain.current_replan(owner)["source"]) in reminder
    assert "decision_rule" in reminder and "勿重复派单" in reminder
    owner._child_dispatches = {}
    assert "in-flight" not in chain.inspection(owner)
    research_followup.resolve(owner, "proposed", "Another test already covers the same contrast.")
    assert not chain.current_replan(owner)


@pytest.mark.parametrize("proposal", [True, False])
def test_unbound_branch_uses_the_new_design_not_historical_critical_issues(owner, monkeypatch, proposal):
    owner.hook_state.update(autonomy_mode=chain.MODE, continuous_loop=True)
    old_issue = dict(role="critical", id="old-control", question_id="A")
    monkeypatch.setattr("core.research_issues.current", lambda *a, **kw: {"issues": [old_issue]})
    cited = dict(question_ids=["A" if proposal else "B"])
    monkeypatch.setattr("shared.lib.scientific_assessments.pinned_assessment",
                        lambda *a: dict(metadata=dict(study_comparison_result=cited)))
    lead = opinion("new-test")
    if proposal:
        lead["task_proposals"] = dict(proposals=[dict(
            status="ready", reference={"artifact_id": "new-proposal"}, tasks=[dict(question_ids=["B"])],
        )])
    chain.note_child(owner, {"dispatch_id": "design"}, lead)
    plan = chain.current_replan(owner)
    assert plan["questions"] == ["B"] and not plan["issues"]
    launch = dict(dispatch_id="measure", replan_stage=chain.dispatch_stage(owner))
    receipt = dict(dispatch_id="measure", child_run_id="child", conformance="not_applicable",
                   returned_artifacts=[{"artifact_id": "out"}])
    result = dict(child_node_type="observation", child_run_id="child",
                  child_status="completed", study_comparison_result=receipt)
    for question in ["A", "B"]:
        receipt["comparison"] = dict(source=plan["source"], decision_rule="Contrast", question_ids=[question])
        assert bool(chain.note_child(owner, launch, result)) == (question == "B")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["revise", "stop"])
async def test_changed_evidence_cannot_strand_a_settled_review_or_authorize_a_paper(owner, monkeypatch, action):
    from core import manuscript_evidence
    from tests.test_study_feedback import _run

    analyst = targets.start(owner)
    owner.hook_state["_callable_nodes"].append("derivation")
    await targets.save(analyst, targets.A)
    assert (await targets.select(owner, targets.request(owner, ["A"])))["status"] == "success"
    await followup.review(owner, monkeypatch)
    first_stage = chain.dispatch_stage(owner)
    primary = await _diagnose(owner, monkeypatch, chain.current_replan(owner)["source"], "A")
    assert chain.dispatch_stage(owner)["step"] == "review"
    _run(owner, "derivation").save_artifact("derivation_log", "A", "The underlying sample changed.")
    item, = result_review._assignment(owner)
    assert item["dispatch_id"] == primary and not item["sources_current"]
    owner.hook_state[manuscript_evidence._REVIEW] = {"obsolete": True}

    class Decision:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response("report_scientific_assessment", {
                    "assessment": "The previous comparison no longer has a verifiable measurement.",
                    "disposition": "revise", "basis": "existing_evidence", "study_action": action,
                    "study_dispatch_id": primary,
                })
            return response(text="No effect is certified.")

    await commission_assessment(owner, monkeypatch, Decision(), yield_after_return=True)
    row, = [r for r in study_feedback.study_status(owner) if r["dispatch_id"] == primary]
    assert not row["sources_current"] and not row["owed_by"]
    assert manuscript_evidence._REVIEW not in owner.hook_state
    plan = chain.current_replan(owner)
    assert plan["step"] == ("literature" if action == "stop" else "test")
    assert plan["id"] != first_stage["id"]
    assert not plan.get("tested_dispatch")


@pytest.mark.asyncio
async def test_incomplete_assessment_gets_a_new_ref_only_for_its_current_main_probe(owner, monkeypatch):
    analyst = targets.start(owner)
    owner.hook_state["_callable_nodes"].append("derivation")
    await targets.save(analyst, targets.A)
    await targets.select(owner, targets.request(owner, ["A"]))
    await followup.review(owner, monkeypatch)
    source = chain.current_replan(owner)["source"]
    primary = await _diagnose(owner, monkeypatch, source, "A")
    assert chain.current_replan(owner)["tested_dispatch"] == primary
    seen = []
    for number in (1, 2):
        result_review.present(owner, [])
        offer, = result_review.offers(owner)
        ref = offer["assessment_ref"]
        assert ref not in seen
        seen.append(ref)
        identity, _, _ = result_review.select(owner, ref)
        launch = dict(dispatch_id=f"attempt-{number}", replan_stage=chain.dispatch_stage(owner),
                      assessment_subject=identity, requested_input_source={"assessment_ref": ref})
        owner.hook_state.update(result_review.accepted(owner, launch))
        assert not result_review.offers(owner)
        result_review.incomplete_review(owner, {**launch, "replan_stage": None})
        assert not result_review.offers(owner)
        result_review.incomplete_review(owner, launch)
        if number == 1:
            previous = launch
        result_review.incomplete_review(owner, previous)
        restore_snapshot(owner, json.loads(json.dumps(state_snapshot(owner))))
        assert chain.current_replan(owner)["tested_dispatch"] == primary
        renewal, = result_review.offers(owner)
        assert renewal["assessment_ref"] not in seen
        for expired in seen:
            with pytest.raises(result_review.AssignmentChanged):
                result_review.select(owner, expired)
