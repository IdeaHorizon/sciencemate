"""Research direction is an evidence-backed choice, distinct from executing a study."""
from types import SimpleNamespace

import pytest

from core.state import State
from nodes.analysis.hooks import _return_requested_assessment
from nodes.analysis.tools.scientific_assessment import _report_scientific_assessment, current_assessment_record


def analysis(tmp_path):
    return State(run_id="owner", node_type="analysis", root=tmp_path / "owner")


def choice(action="pivot"):
    return {
        "action": action,
        "selected_course": "Determine whether the apparent gain is a difference in measurement.",
        "alternative": "Measure the original aggregate more precisely.",
        "rationale": "The aggregate improved, but the two protocols measure different populations.",
    }


@pytest.mark.asyncio
async def test_direction_survives_in_versioned_report_without_creating_a_plan(tmp_path):
    state = analysis(tmp_path)
    ctx = SimpleNamespace(state=state)
    assert _return_requested_assessment(ctx) is None
    state.hook_state["node_inputs"] = {"task": "Choose the next question.", "reconsider_direction": True,
                                       "manuscript_artifact_id": "manuscript__draft"}
    assert "direction_choice" in _return_requested_assessment(ctx)[0].content
    inputs = {"assessment": "The current data generated an alternative; they do not independently test it.",
              "direction_choice": choice()}
    first = await _report_scientific_assessment(state, **inputs)
    again = await _report_scientific_assessment(state, **inputs)
    record = state.read_artifact(first["id"])
    assert first["version"] == again["version"] == 1 and again["reused"]
    assert record["metadata"]["direction_choice"] == choice()
    assert record["metadata"]["manuscript_artifact_id"] == "manuscript__draft"
    assert record["content"] == inputs["assessment"]
    assert _return_requested_assessment(ctx) is None
    assert not state.list_artifacts("research_plan") and not state.hook_state.get("scientific_replan_proposal")
    state.hook_state["node_inputs"]["task"] = "Reassess for the newly available cohort."
    assert _return_requested_assessment(ctx)


@pytest.mark.asyncio
async def test_investigation_names_discriminating_evidence_but_stopping_needs_no_experiment(tmp_path):
    state = analysis(tmp_path)
    saved = await _report_scientific_assessment(state, "The licensed dataset cannot support this comparison.",
                                                direction_choice=choice("stop"))
    assert saved["direction_choice"]["action"] == "stop"
    invalid = await _report_scientific_assessment(state, "Do another study.", direction_choice=choice("investigate"))
    assert invalid["status"] == "error" and "distinguishing_evidence" in invalid["error"]
    compare = {**choice("investigate"), "distinguishing_evidence": "On matched cases a persistent gain would weaken the population explanation."}
    good = await _report_scientific_assessment(state, "Use the existing matched cases.", direction_choice=compare)
    assert good["status"] == "success" and good["version"] == 2


@pytest.mark.asyncio
async def test_only_actual_unadjudicated_native_studies_are_returned_to_the_owner(tmp_path):
    state = analysis(tmp_path)
    ctx = SimpleNamespace(state=state)
    receipts = {
        key: {"analysis_run_id": state.run_id, "dispatch_id": key, "child_status": status}
        for key, status in (("comparison-A", "completed"), ("comparison-B", "incomplete"))
    }
    state.hook_state["returned_study_comparisons"] = receipts
    state.hook_state["returned_study_comparisons"]["foreign"] = {"analysis_run_id": "another-owner", "dispatch_id": "foreign"}
    prompt = _return_requested_assessment(ctx)[0].content
    assert "comparison-A" in prompt and "comparison-B" in prompt and "foreign" not in prompt
    bad = await _report_scientific_assessment(state, "Combined findings.", study_dispatch_ids=["comparison-A", "foreign"])
    assert bad["status"] == "error" and not state.list_artifacts("analysis_report")
    saved = await _report_scientific_assessment(state, "B ended early. A alone cannot distinguish the two routes.",
        study_dispatch_ids=["comparison-A", "comparison-B"])
    recorded = state.read_artifact(saved["id"])["metadata"]["study_comparison_results"]
    assert [row["dispatch_id"] for row in recorded] == ["comparison-A", "comparison-B"]
    assert recorded[1]["child_status"] == "incomplete" and _return_requested_assessment(ctx) is None


@pytest.mark.asyncio
async def test_same_question_from_another_contract_or_adhoc_dispatch_cannot_complete_a_new_task(tmp_path):
    state = analysis(tmp_path)
    state.hook_state["node_inputs"] = {"task": "Reassess the contribution.", "reconsider_direction": True}
    state.task_instance_uuid, state.task_contract_digest = "instance", "first"
    state.parent_dispatch_id = "dispatch-one"
    first = await _report_scientific_assessment(state, "Initial finding.", direction_choice=choice())
    assert current_assessment_record(state)["id"] == first["id"]
    state.parent_dispatch_id = "dispatch-two"
    assert current_assessment_record(state) is None
    state.parent_dispatch_id = "dispatch-one"
    state.task_contract_digest = "later"
    assert current_assessment_record(state) is None
    assert _return_requested_assessment(SimpleNamespace(state=state))
    state.task_instance_uuid = state.task_contract_digest = None
    state.parent_dispatch_id = "adhoc"
    later = await _report_scientific_assessment(state, "Changed finding.", direction_choice=choice())
    assert current_assessment_record(state)["version"] == later["version"]
    state.parent_dispatch_id = "different"
    assert current_assessment_record(state) is None


@pytest.mark.asyncio
async def test_anonymous_report_only_returns_in_this_execution(tmp_path):
    state = analysis(tmp_path)
    await _report_scientific_assessment(state, "Answer to a questionless ad hoc consultation.")
    assert current_assessment_record(state)
    assert current_assessment_record(analysis(tmp_path)) is None


@pytest.mark.asyncio
async def test_decision_exposes_actual_source_separately_from_the_interpretation(tmp_path):
    import hashlib
    state = analysis(tmp_path)
    path = tmp_path / "calculation.py"
    text = "# source\npossible = truth in candidates\n"
    path.write_text(text)
    premise = {"interpretation": "The output measured membership, not an independent selection.",
               "if_wrong": "The follow-up measurement may no longer be necessary.",
               "source": {"path": str(path), "start_line": 2, "end_line": 2}}
    inputs = dict(direction_choice={**choice(), "decisive_premise": premise})
    first = await _report_scientific_assessment(state, "Compare the two observable definitions.", **inputs)
    bound = first["direction_choice"]["decisive_premise"]
    assert bound["source"]["status"] == "located" and bound["source"]["text"] == text.splitlines(keepends=True)[1]
    assert bound["source"]["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert first["scientific_approval_implied"] is False
    path.write_text("# only one line now\n")
    second = await _report_scientific_assessment(state, "Compare the two observable definitions.", **inputs)
    assert second["status"] == "success" and second["direction_choice"]["decisive_premise"]["source"]["status"] == "unverified"
    assert second["version"] > first["version"]


@pytest.mark.asyncio
async def test_paired_definitions_are_counted_from_the_same_cases_without_dropping_disagreements(tmp_path):
    import hashlib

    state = analysis(tmp_path)
    table = tmp_path / "paired.jsonl"
    table.write_text('{"case_id": "test:1", "in_set": true, "selected": false}\n'
                     '{"case_id": "test:2", "in_set": true, "selected": true}\n')
    premise = {"interpretation": "One score measures availability.", "if_wrong": "Revisit the investment.",
               "paired_measurement": {"path": str(table), "left": "in_set", "right": "selected"}}
    result = await _report_scientific_assessment(state, "Compare the scores.", direction_choice={**choice(), "decisive_premise": premise})
    comparison = result["direction_choice"]["decisive_premise"]["paired_measurement"]
    assert comparison["status"] == "counted"
    assert comparison["sha256"] == hashlib.sha256(table.read_bytes()).hexdigest()
    assert comparison["counts"] == {"both": 1, "left_only": 1, "right_only": 0, "neither": 0}
    assert comparison["disagreements"]["left_only"] == [{"line": 1, "case_id": "test:1"}]
    record = current_assessment_record(state)
    assert record["content"] == "Compare the scores."
    assert record["metadata"]["direction_choice"]["decisive_premise"]["paired_measurement"] == comparison
    assert result["scientific_approval_implied"] is False


@pytest.mark.parametrize("extra", ['{"case_id": 1, "a": true, "b": true}', '{"case_id": 2, "a": true}',
                                   '{"case_id": 2, "a": 1, "b": false}', 'invalid'])
def test_invalid_paired_measurement_remains_unverified(tmp_path, extra):
    from nodes.analysis.tools.paired_measurement import compare_measurements

    table = tmp_path / "pairs.jsonl"
    table.write_text('{"case_id": 1, "a": true, "b": false}\n' + extra)
    result = compare_measurements(analysis(tmp_path), {"path": str(table), "left": "a", "right": "b"})
    assert result["status"] == "unverified" and "counts" not in result


@pytest.mark.asyncio
async def test_new_direction_retrieves_prior_substantive_comparator_and_skips_repeat_dispatches(tmp_path):
    from nodes.analysis.assessment_window import prior_direction_context

    state = analysis(tmp_path)
    state.session_id = "same-research-session"
    state.hook_state["node_inputs"] = {"reconsider_direction": True, "task": "What should receive the next investment?"}
    for index, action in enumerate(("pivot", "continue", "continue", "stop"), 1):
        state.parent_dispatch_id = f"dispatch-{index}"
        c = {**choice(action), "rationale": f"finding from decision {index}"}
        if action == "pivot":
            c["rationale"] = "A previously observed simple grouping explained the entire apparent improvement."
        await _report_scientific_assessment(state, "Recorded independent cases.", direction_choice=c)
    state.parent_dispatch_id = "new-dispatch"
    notice = prior_direction_context(state)
    assert len(notice) == 1
    assert "A previously observed simple grouping" in notice[0].content
    assert "finding from decision 4" in notice[0].content
    assert "finding from decision 2" not in notice[0].content
    assert prior_direction_context(state) == []
    state.parent_dispatch_id = "bare-continuation"
    state.hook_state["_analysis_dispatch_assignment"] = {"parent_dispatch_id": "bare-continuation", "reconsider_direction": False}
    assert "A previously observed simple grouping" in prior_direction_context(state)[0].content
    assert state.hook_state["_analysis_dispatch_assignment"]["reconsider_direction"] is False
    state.parent_dispatch_id = "another-discipline"
    state.session_id = "separate-session"
    assert prior_direction_context(state) == []


@pytest.mark.asyncio
async def test_unchanged_recommendation_retains_a_changed_empirical_basis(tmp_path):
    from nodes.analysis.assessment_window import prior_direction_context

    state = analysis(tmp_path)
    state.session_id = "same-session"
    state.hook_state["node_inputs"] = {"task": "Which study warrants investment?", "reconsider_direction": True}
    recommendation = {**choice("investigate"), "distinguishing_evidence": "Compare the matched task outcomes."}
    for number, condition in enumerate(("Test the time trend.", "Test a held-out control.", "Test a held-out control."), 1):
        state.parent_dispatch_id = f"decision-{number}"
        result = await _report_scientific_assessment(state, "Preserve the signed evidence.", direction_choice={
            **recommendation, "decisive_premise": {"interpretation": "The effect varies across tasks.", "if_wrong": condition}})
        assert result["status"] == "success", result
    state.parent_dispatch_id = "next-investment"
    notice = prior_direction_context(state)[0].content
    assert recommendation["selected_course"] in notice
    assert notice.count("Test a held-out control.") == 1
    assert "Test the time trend." in notice
