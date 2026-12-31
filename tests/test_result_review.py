"""Integration at the real dispatch boundary. No scores or remote calls here."""
import asyncio
import json

import pytest

from core import child_dispatch, result_review, runtime_phase, study_feedback
from core.agent_loop import run_loop
from core.llm import LLMMessage, LLMResponse, is_framework_notice
from core.loader import load_harness
from core.research_intake import record_human_input, session_human_requests
from core.science_evidence import collect_science_evidence
from nodes.writing.tests.test_complete_work_owner_loop import response
from shared.lib.study_comparison import record_return
from tests import test_planned_task_proposals
from tests.test_study_feedback import _run

project = test_planned_task_proposals.project
ASSESSMENT_QUESTION = "Which claims can the available evidence support?"


async def commission_assessment(parent, monkeypatch, analyst, *, repeat=False,
                                yield_after_return=False, question=ASSESSMENT_QUESTION):
    """Exercise a real provider exchange, including the optional follow-up decision boundary."""
    offer, = result_review.offers(parent)
    ref = offer["assessment_ref"]
    args = {"node_type": "analysis", "assessment_ref": ref, "task": question}

    class Coordinator:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            assert self.calls <= 2 + int(repeat)
            if self.calls == 1:
                assert not analyst.calls
                assert any(is_framework_notice(m) and ref in m.content for m in messages)
                return response("run_node", args, call_id="assess")
            receipt, = [m for m in messages if m.role == "tool" and m.tool_call_id == "assess"]
            report = json.loads(receipt.content)
            # A large handoff can be paged. Check the complete receipt below.
            assert report.get("status") == "success", report
            assert report.get("returned_assessment") or report.get("result_ref")
            assert not result_review.offers(parent)
            if repeat and self.calls == 2:
                return response("run_node", args, call_id="repeat-assessment")
            return response(text="The available evidence limits the conclusion.")

    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: analyst)
    messages = [LLMMessage(role="user", content=session_human_requests(parent)[-1]["text"])]
    result = await run_loop(load_harness("_orchestrator"), parent, messages, Coordinator(),
                            yield_after_tools=("run_node",) if yield_after_return else ())
    assert result.status == ("suspended" if yield_after_return else "completed"), result.final_text
    assert not runtime_phase.load(parent)["phases"]
    assert not result_review.offers(parent)
    if repeat:
        error = result.tool_calls[1]["result"]
        assert error["error_code"] == "assessment_changed" and error["child_started"] is False
    receipt, = [m for m in result.messages if m.role == "tool" and m.tool_call_id == "assess"]
    assert receipt.name == "run_node" and analyst.calls == 2
    report = result.tool_calls[0]["result"]
    assert report["child_run_id"] and report["child_node_type"] == "analysis" and report["returned_assessment"]
    return report, result.messages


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
        assert current_state().hook_state["node_inputs"]["task_constraints"]["new_experiment_execution"] is False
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
    receipt, _ = await commission_assessment(parent, monkeypatch, Analyst(), repeat=True)
    status, = study_feedback.study_status(parent)
    assert status["action"] == "exploratory", receipt
    assert status["owed_by"] is None
    assert status["evidence_use"] == "diagnostic"
    parent.hook_state["_study_returned"] = True
    replay = []
    result_review.present(parent, replay)
    assert not replay
    assert not any("尚待 Analysis" in gap for gap in collect_science_evidence(parent)["gaps"])


@pytest.mark.asyncio
async def test_completed_assessment_recovers_on_its_original_call_without_another_child(project, monkeypatch):
    from shared.tools.run_node import _recover_run_node

    parent, _ = project
    parent.session_id = "recovery"
    record_human_input(parent, "Evaluate the returned experiment.")
    parent.hook_state["_callable_nodes"] = ["analysis"]
    measured(parent)
    analyst = Analyst()
    finish = child_dispatch.finished

    def interrupt_after_save(state, dispatch_id, result=None):
        saved = finish(state, dispatch_id, result)
        if state is parent and result is not None:
            raise asyncio.CancelledError("Parent stopped after saving the result")
        return saved

    with monkeypatch.context() as patch:
        patch.setattr(child_dispatch, "finished", interrupt_after_save)
        with pytest.raises(asyncio.CancelledError):
            await commission_assessment(parent, patch, analyst)
    saved = child_dispatch.checkpoint(parent)
    launch, = saved["child_dispatches"].values()
    call, = saved["messages"][-1]["tool_calls"]
    args = json.loads(call["function"]["arguments"])
    assert saved["hook_state"]["_assessments_dispatched"][args["assessment_ref"]] == launch["dispatch_id"]
    assert not result_review.offers(parent)
    for _ in range(2):
        recovered = await _recover_run_node(args, state=parent, tool_call_id=call["id"])
        assert recovered["result"]["child_run_id"] == launch["child_run_id"]
        assert recovered["result"]["returned_assessment"] == launch["finished"]["returned_assessment"]
    assert analyst.calls == 2
    assert not runtime_phase.load(parent)["phases"]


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


def test_changed_review_never_starts_or_interrupts_an_unrelated_turn(project):
    parent, _ = project
    parent.session_id = "current"
    record_human_input(parent, "Recheck this evidence.")
    parent.hook_state["_review_returns"] = {"expired": {
        "reviewer_run_id": "expired", "goal_digest": study_feedback.goal_digest(parent),
        "review_critique": {"artifact_id": "missing"}, "node_inputs": {}, "forward_artifact_ids": []}}
    messages = []
    result_review.present(parent, messages)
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
            dispatch, = child_dispatch.load(parent, "assess")
            assert dispatch["child_run_id"] == current_state().run_id
            assert dispatch["assessment_subject"]["blocked_run_id"] == child.run_id
            inputs = dispatch["execution"]["node_inputs"]
            assert "Input access denied" in inputs["task"]
            assert ASSESSMENT_QUESTION in inputs["task"]
            assert inputs["task_constraints"]["external_download"] is False
            if self.calls > 1:
                return LLMResponse(content="Keep the claim open.", tool_calls=[], finish_reason="stop", usage={})
            args = {"assessment": "No measurements. A simulation cannot test this claim.",
                    "basis": "insufficient_evidence", "disposition": "unresolved"}
            return LLMResponse(content="", tool_calls=[{"id": "route", "type": "function", "function": {
                "name": "report_scientific_assessment", "arguments": json.dumps(args)}}],
                finish_reason="tool_calls", usage={})

    parent.hook_state["_review_returns"] = {child.run_id: request}
    receipt, _ = await commission_assessment(parent, monkeypatch, Feasibility(), repeat=True)
    assert receipt["returned_assessment"]
    assert not list(study_feedback.study_status(parent))
    assert not parent.hook_state["_review_returns"]
    parent.hook_state["_review_returns"] = {child.run_id: request}
    assert not result_review.offers(parent)
    replay = []
    result_review.present(parent, replay)
    assert not replay and not parent.hook_state["_review_returns"]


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


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["coordinator", "user"])
async def test_continuous_study_first_read_keeps_only_the_user_question(project, monkeypatch, origin):
    from core.continuous_research import MODE

    parent, _ = project
    parent.session_id = "study"
    parent.hook_state.update(autonomy_mode=MODE, continuous_loop=True, _callable_nodes=["analysis"])
    user = "Assess the original prediction against the controls."
    question = user if origin == "user" else "Prepare a paper about the diagnostic errors."
    record_human_input(parent, user)
    measured(parent)

    class Reader(Analyst):
        async def chat(self, messages, **kwargs):
            if not self.calls:
                launch, = child_dispatch.load(parent, "assess")
                assert launch["requested_input_source"]["task"] == question
                task = launch["execution"]["node_inputs"]["task"]
                assert "Audit the main comparison" in task
                assert (question in task) is (origin == "user")
            return await super().chat(messages, **kwargs)

    await commission_assessment(parent, monkeypatch, Reader(), yield_after_return=True, question=question)
