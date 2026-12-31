"""Scientific investment signals are scoped and cannot approve a claim."""

import pytest

from core import continuous_research as research
from core import research_followup, research_progress
from tests import test_research_followup as followup
from tests.test_continuous_research_turn_recovery import advance, ongoing

owner = followup.owner
project = followup.project
LEAD = followup.LEAD


def opinion(name, **fields):
    report = dict(
        artifact_id=name, version=1, content_hash=name, direction_choice=LEAD, disposition="retain"
    )
    report.update(fields)
    return dict(
        status="success",
        child_status="completed",
        child_node_type="analysis",
        child_run_id=name,
        returned_assessment=report,
        current_delivery=dict(workspace_paths=[name + ".md"], artifact_ids=[name]),
    )


@pytest.mark.parametrize("parallel", [False, True])
def test_reissued_opinions_on_same_evidence_do_not_reset_the_watch(tmp_path, monkeypatch, parallel):
    state = ongoing(tmp_path)
    digest = "raw matrix"

    def pinned(state, report):
        return {
            "metadata": {
                "evidence_observations": [
                    {
                        "status": "available",
                        "sha256": digest,
                        "path": report["artifact_id"] + ".tsv",
                    },
                    {"status": "unverified", "path": "missing"},
                ]
            }
        }

    monkeypatch.setattr("shared.lib.scientific_assessments.pinned_assessment", pinned)
    for i in range(research_progress.RECONSIDER + 1):
        out = opinion(str(i), finding=f"Still no change, summary {i}")
        research.note_child(state, {}, out)
        call = (
            dict(name="run_nodes_parallel", result=dict(status="success", results=[out]))
            if parallel
            else dict(name="run_node", result=out)
        )
        research_progress.note_batch(state, [call])
        reminder = advance(state, calls=[call], busy=True)
    assert research.needs_action(state)
    assert "在途任务" in reminder and not research.current_replan(state)
    # The same report revisited after an independent sample deserves attention.
    digest = "independent sample"
    research.note_child(state, {}, out)
    assert not research.needs_action(state)
    for _ in range(research_progress.RECONSIDER):
        advance(state, busy=True)
    assert research.needs_action(state)
    research.note_child(state, {}, opinion("correction", disposition="revise"))
    assert not research.needs_action(state)
    assert "_manuscript_evidence_review" not in state.hook_state


def test_stop_one_branch_preserves_a_pending_independent_probe(owner):
    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    lead = opinion("new-evidence")
    assert research_followup.consider(owner, lead, {"reconsider_direction": True})
    stopped = opinion("old-route", study_action="stop", direction_choice=dict(LEAD, action="stop"))
    assert "停止决定" in research.note_child(owner, {}, stopped)
    assert not research.current_replan(owner)
    assert research_followup.has_alternative(owner, "old-route")
    assert "重新调研文献" in research.note_child(
        owner, {}, opinion("new-evidence", direction_choice=dict(LEAD, action="stop"))
    )


@pytest.mark.parametrize("formal", [True, False])
def test_a_concrete_pivot_can_go_straight_to_its_own_comparison(tmp_path, formal):
    state = ongoing(tmp_path)
    proposal = {"artifact_id": "pre-registered-plan", "content_hash": "bytes", "version": 1}
    alternative = opinion(
        "proposal", study_action="stop", direction_choice=dict(LEAD, action="pivot")
    )
    alternative["task_proposals"] = {"proposals": [{"status": "ready", "reference": proposal}]}
    assert "最小推导" in research.note_child(state, {}, alternative)
    assert research.dispatch_stage(state)["step"] == "test"
    launch = {
        "dispatch_id": "D",
        "replan_stage": research.dispatch_stage(state),
        "execution": {"human_intake_ref": state.hook_state["human_intake_ref"]},
    }
    receipt = {
        "dispatch_id": "D",
        "child_run_id": "probe",
        "conformance": "passed",
        "comparison": {"source": {"artifact_id": "unrelated"}, "decision_rule": "compare"},
        "returned_artifacts": [{"artifact_id": "obs"}],
    }
    result = dict(
        child_status="completed",
        child_run_id="probe",
        child_node_type="experiment",
        study_comparison_result=receipt,
    )
    assert not research.note_child(state, launch, result)
    if formal:
        receipt["proposal"] = proposal
    else:
        receipt["comparison"]["source"] = {
            k: alternative["returned_assessment"][k]
            for k in ("artifact_id", "version", "content_hash")
        }
    assert not research.note_child(state, dict(launch, dispatch_id="other"), result)
    assert not research.note_child(state, dict(launch, execution={}), result)
    assert not research.note_child(state, dict(launch, study_goal_digest="stale"), result)
    receipt["conformance"] = "missing"
    assert not research.note_child(state, launch, result)
    receipt["conformance"] = "passed"
    assert "核对原始结果" in research.note_child(state, launch, result)
    assert not research.note_child(state, launch, result)


def test_measured_output_versions_do_not_depend_on_their_filenames(tmp_path):
    state = ongoing(tmp_path)

    def measured(name, digest):
        research.note_child(
            state,
            {},
            dict(
                child_status="completed",
                child_node_type="experiment",
                child_run_id=name,
                current_delivery={"artifact_ids": [name]},
                study_comparison_result={
                    "returned_artifacts": [dict(artifact_id=name, content_hash=digest)]
                },
            ),
        )

    for i in range(research_progress.RECONSIDER):
        measured(f"copy-{i}", "same-seed")
        advance(state, busy=True)
    assert research.needs_action(state)
    measured("copy-0", "different-seed")
    assert not research.needs_action(state)


def test_unpinned_replays_cannot_keep_research_alive_by_changing_the_id(tmp_path):
    state = ongoing(tmp_path)
    for i in range(research_progress.RECONSIDER):
        out = opinion(str(i))
        out["returned_assessment"].pop("content_hash")
        research.note_child(state, {}, out)
        reminder = advance(state)
    assert "新证据" in reminder
    assert research.needs_action(state)


def test_rebinding_a_target_fences_out_previous_tests_even_in_the_same_stage(tmp_path, monkeypatch):
    state = ongoing(tmp_path)
    research.report_blocker(state, "A matched comparison is needed.", [], "")
    monkeypatch.setattr("core.research_target.binding", lambda state: "target-a")
    launch = {"replan_stage": research.dispatch_stage(state)}
    receipt = dict(
        child_run_id="probe",
        comparison={"decision_rule": "precision improved"},
        returned_artifacts=[{"artifact_id": "results"}],
        conformance="not_applicable",
    )
    result = dict(
        child_status="completed",
        child_run_id="probe",
        child_node_type="observation",
        study_comparison_result=receipt,
    )
    monkeypatch.setattr("core.research_target.binding", lambda state: "target-b")
    assert not research.note_child(state, launch, result)
    assert research.dispatch_stage(state)["step"] == "literature"
