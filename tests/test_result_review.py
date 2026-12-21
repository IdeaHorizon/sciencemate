"""Integration at the real dispatch boundary. No scores or remote calls here."""
import json

import pytest

from core import result_review, runtime_phase, study_feedback
from core.llm import LLMMessage, LLMResponse
from core.loader import load_harness
from core.research_intake import record_human_input
from core.science_evidence import collect_science_evidence
from shared.lib.study_comparison import record_return
from tests import test_planned_task_proposals
from tests.test_study_feedback import _run

project = test_planned_task_proposals.project


def measured(parent, dispatch="first"):
    child = _run(parent, "experiment")
    child.save_artifact("raw_results", dispatch, "Observed controls.")
    child.save_artifact("clean_results", dispatch, "Failed prediction. No overlap.")
    return record_return(parent, "experiment", {"task": "Check the budget"},
                         {"run_id": child.run_id, "status": "completed",
                          "artifacts": child.list_artifacts(own_only=True)}, dispatch,
                         {"clean_results", "raw_results"}, dispatch_scope=study_feedback.goal_digest(parent))


class Analyst:
    calls = 0

    async def chat(self, messages, **kwargs):
        from core.cancellation import current_state

        self.calls += 1
        if self.calls > 1:
            assert not result_review.assigned_studies(current_state())
            return LLMResponse(content="No supported effect.", tool_calls=[], finish_reason="stop", usage={})
        assert list(result_review.assigned_studies(current_state())) == ["first"]
        args = {"assessment": "No overlap in measured controls. Cannot infer equivalence.",
                "basis": "supplemented_evidence", "disposition": "revise",
                "study_dispatch_id": "first", "artifact_ids": ["clean_results__first"]}
        return LLMResponse(content="", tool_calls=[{"id": "ret", "type": "function",
            "function": {"name": "report_scientific_assessment", "arguments": json.dumps(args)}}],
            finish_reason="tool_calls", usage={})


@pytest.mark.asyncio
@pytest.mark.parametrize("old_switch", [None, "ready", "paused"])
async def test_real_dispatch_commits_once_and_does_not_certify_evidence(project, monkeypatch, old_switch):
    parent, _ = project
    parent.session_id = "current"
    record_human_input(parent, "Evaluate the returned experiment.")
    parent.hook_state["_callable_nodes"] = ["analysis"]
    if old_switch:
        (parent.root.parent / "science_goal.json").write_text(json.dumps({
            "session_id": parent.session_id, "goal_id": "abandoned", "goal": "", "status": old_switch,
        }))
    measured(parent)
    assert any("Analysis" in gap for gap in collect_science_evidence(parent)["gaps"])
    llm = Analyst()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **k: llm)
    msgs = [LLMMessage(role="user", content="Evaluate the returned experiment.")]
    for _ in range(2):
        parent.hook_state["_study_returned"] = True
        await result_review.hand_back(parent, load_harness("_orchestrator"), msgs, llm, 1)
    status, = study_feedback.study_status(parent)
    assert status["action"] == "exploratory", str(msgs[-1].content)[:1400]
    assert status["owed_by"] is None
    assert status["evidence_use"] == "diagnostic"
    phase, = runtime_phase.load(parent)["phases"].values()
    assert phase["result"]["child_run_id"] and phase["intent"]["node_type"] == "analysis"
    assert phase["intent"]["node_inputs"]["task_constraints"]["new_experiment_execution"] is False
    assert not any("尚待 Analysis" in gap for gap in collect_science_evidence(parent)["gaps"])


@pytest.mark.asyncio
async def test_later_observation_is_a_hint_not_a_retroactive_assignment(project):
    from nodes.analysis.tools.research_state import _update_research_state

    parent, _ = project
    analyst = _run(parent, "analysis")
    child = _run(parent, "experiment")
    child.save_artifact("clean_results", "older", "Measured.")
    saved = await _update_research_state(analyst, verdict="continue",
                                         hypotheses=[{"id": "H1", "status": "active"}])
    assert saved["status"] == "success"
    assert not result_review.later_measurements(parent)
    child.save_artifact("clean_results", "latest", "Counterexample.")
    assert result_review.later_measurements(parent) == ["clean_results__latest@1"]
    assert not result_review._assignment(parent)
    assert not list(study_feedback.study_status(parent))


@pytest.mark.asyncio
async def test_changed_review_never_starts_or_interrupts_an_unrelated_turn(project):
    parent, _ = project
    parent.session_id = "current"
    record_human_input(parent, "Recheck this evidence.")
    parent.hook_state["_review_returns"] = {"expired": {
        "reviewer_run_id": "expired", "goal_digest": study_feedback.goal_digest(parent),
        "review_critique": {"artifact_id": "missing"}, "node_inputs": {}, "forward_artifact_ids": []}}
    messages = []
    await result_review.hand_back(parent, load_harness("_orchestrator"), messages, Analyst(), 1)
    assert not runtime_phase.load(parent)["phases"]
    assert "changed before dispatch" in messages[-1].content
    assert not parent.hook_state["_review_returns"]


def test_only_actual_return_can_trigger_an_analysis_handoff(project):
    parent, _ = project
    parent.session_id = "current"
    record_human_input(parent, "Evaluate the returned experiment.")
    measured(parent)
    identity = result_review._identity(result_review._assignment(parent))
    runtime_phase._validate_subject(parent, identity, node_type="analysis")
    with pytest.raises(ValueError):
        runtime_phase._validate_subject(parent, identity, node_type="experiment")
    with pytest.raises(ValueError):
        runtime_phase._validate_subject(parent, {"study_returns": {"first": "fake"}}, node_type="analysis")
    record_human_input(parent, "Do not continue the experiment.")
    assert not any("尚待 Analysis" in gap for gap in collect_science_evidence(parent)["gaps"])
    assert next(study_feedback.study_status(parent))["owed_by"] == "analysis"
    with pytest.raises(ValueError):
        runtime_phase._validate_subject(parent, identity, node_type="analysis")


def test_missing_current_intake_cannot_fall_back_to_earlier_work(project):
    parent, _ = project
    parent.session_id = "current"
    record_human_input(parent, "Check this comparison.")
    measured(parent)
    assert result_review._assignment(parent)
    parent.hook_state["human_intake_ref"]["index"] = None
    assert not study_feedback.available_goal_digest(parent)
    assert not result_review._assignment(parent)
    assert "Historical or unbound" in study_feedback.pending_study_context(parent)


@pytest.mark.asyncio
async def test_only_live_owner_supplies_legacy_amendments_to_children(project):
    from core.cancellation import execution_for
    from tests.test_science_goal import legacy_worker, policy

    parent, _ = project
    parent.session_id = "current"
    record_human_input(parent, "Check the current comparison.")
    ordinary = study_feedback.available_goal_digest(parent)
    goal = legacy_worker(parent, parent.root.parent)
    goal.declare(policy(2, amendments=[{"text": "Existing data only."}]))
    goal.begin(policy(2), "run_unattended")
    child = _run(parent, "analysis")
    sibling = _run(parent, "analysis")
    execution_for(child).attach(execution_for(parent))
    try:
        assert study_feedback.available_goal_digest(sibling) == ordinary
        assert study_feedback.available_goal_digest(parent) != ordinary
        assert study_feedback.available_goal_digest(child) == study_feedback.available_goal_digest(parent)
        assert study_feedback.user_scope(child)["amendments"] == [{"text": "Existing data only."}]
        goal.declare(policy(3, enabled=False))
        assert not study_feedback.available_goal_digest(child)
        assert study_feedback.available_goal_digest(sibling) == ordinary
    finally:
        child.execution.finish("completed")


def blocked_input(parent):
    parent.session_id = "current"
    record_human_input(parent, "Determine which study is feasible and assess the controls.")
    child = _run(parent, "experiment")
    child.append_transcript("run_start", parent_run_id=parent.run_id, node_type="experiment")
    summary = dict(project_id=parent.project_id, session_id=parent.session_id, node_type="experiment",
                   status="blocked", run_id=child.run_id,
                   blockers=[dict(category="permission", summary="Input access denied", kind="capability_not_granted",
                                  reported_by="framework:capability_grants", blocker_id="first")])
    (child.root / "summary.json").write_text(json.dumps(summary))
    return child, summary


@pytest.mark.asyncio
async def test_blocked_prerequisite_gets_one_route_review_without_inventing_a_comparison(project, monkeypatch):
    parent, _ = project
    child, summary = blocked_input(parent)
    parent.hook_state["_callable_nodes"] = ["analysis"]
    request = result_review.resource_review(parent, child.run_id)
    assert request and request["node_inputs"]["task_constraints"]["external_download"] is False
    assert not result_review.infer_diagnostic(summary)

    class Feasibility:
        calls = 0

        async def chat(self, messages, **kwargs):
            from core.cancellation import current_state

            self.calls += 1
            assert current_state().node_type == "analysis"
            assert not result_review.assigned_studies(current_state())
            if self.calls > 1:
                return LLMResponse(content="Keep the claim open.", tool_calls=[], finish_reason="stop", usage={})
            args = {"assessment": "No measurements. A simulation cannot test this claim.",
                    "basis": "insufficient_evidence", "disposition": "unresolved"}
            return LLMResponse(content="", tool_calls=[{"id": "route", "type": "function", "function": {
                "name": "report_scientific_assessment", "arguments": json.dumps(args)}}],
                finish_reason="tool_calls", usage={})

    client = Feasibility()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **k: client)
    messages = []
    for _ in range(2):
        parent.hook_state["_review_returns"] = {child.run_id: request}
        await result_review.hand_back(parent, load_harness("_orchestrator"), messages, client, 1)
    phase, = runtime_phase.load(parent)["phases"].values()
    assert phase["result"]["returned_assessment"]
    assert phase["intent"]["subject_identity"]["blocked_run_id"] == child.run_id
    assert not list(study_feedback.study_status(parent))
    assert not parent.hook_state["_review_returns"]


def test_resource_assessment_requires_real_current_blocked_child(project):
    parent, _ = project
    child, summary = blocked_input(parent)
    identity = result_review._review_identity(result_review.resource_review(parent, child.run_id))
    runtime_phase._validate_subject(parent, identity, node_type="analysis")
    assert not result_review.resource_review(parent, "../fake")
    for change in [dict(status="completed"), dict(session_id="sibling"), dict(blockers=[]),
                   dict(blockers=[{"category": "environment", "summary": "another cause"}])]:
        (child.root / "summary.json").write_text(json.dumps({**summary, **change}))
        with pytest.raises(ValueError):
            runtime_phase._validate_subject(parent, identity, node_type="analysis")
    (child.root / "summary.json").write_text(json.dumps(summary))
    record_human_input(parent, "Stop the study.")
    with pytest.raises(ValueError):
        runtime_phase._validate_subject(parent, identity, node_type="analysis")
