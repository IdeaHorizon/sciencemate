"""Formal job inputs stay inputs on every terminal path, even when the job failed."""

import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from core import study_feedback
from core.llm import LLMMessage
from nodes.experiment.completion_admission import return_sealed_finish
from nodes.experiment.tools import execution_context, finish, job_settlement, ledger
from nodes.experiment.tools import study_measurement as measure
from tests.test_study_feedback import COMMAND, CONTRACT, _arm, _return, _run, _study
from tests.test_study_feedback import project as project


async def _submitted(project):
    parent, child, _ = await _study(project)
    base = child.project_worktree / "experiments"
    owner = ledger.open_ledger(child, write=True)
    context = execution_context.capture(child, execution_params={"scientific_params": CONTRACT["scientific_params"]})
    launch = measure.intent(child, COMMAND, str(base))
    owner.append("intent", nonce="job", scheduler="local", output_root=str(base),
                 output_roots=[str(base)], execution_context=context, **launch)
    owner.append("submission_attempted", nonce="job", scheduler="local",
                 output_baseline=job_settlement.capture_submission_outputs(child, "job"))
    owner.append("job_bound", nonce="job", scheduler="local", external_id="job-1")
    predictions = base / "out/result-0.json"
    predictions.write_text(json.dumps({"reference": _arm(400), "treatment": _arm(400)}))
    job = dict(scheduler="local", job_id="job-1", submission_nonce="job", command=COMMAND, workdir=str(base))
    return parent, child, base, job, predictions


@pytest.mark.asyncio
@pytest.mark.parametrize("name,rc", [("labels.json", 1), ("evaluate.py", 0)])
async def test_input_change_survives_exit_restoration_and_parent_return(project, name, rc):
    parent, child, base, job, predictions = await _submitted(project)
    path = base / name
    previous = path.read_bytes()
    path.write_bytes(b"changed")
    settled = job_settlement.settle_terminal(child, job, evidence={"exit_code": rc})
    assert settled["settled"]
    row = settled["record"]
    assert row["exit_code"] == rc
    assert row["derived_state"] == ("COMPLETED" if rc == 0 else "FAILED")
    measurement = row["study_measurement"]
    assert measurement["conformance"] == "missing"
    problem = measurement["input_integrity"]
    assert problem["status"] == "changed"
    assert problem["path"] == f"experiments/{name}"
    assert problem["expected_sha256"] == sha256(previous).hexdigest()
    assert problem["actual_sha256"] == sha256(b"changed").hexdigest()
    assert path.read_bytes() == b"changed"  # no automatic rollback or editing
    path.write_bytes(previous)
    assert job_settlement.settle_terminal(child, job, evidence={"exit_code": 0})["already"]
    assert len([r for r in ledger.open_ledger(child).records() if r["kind"] == "job_terminal"]) == 1
    receipt = _return(parent, child, status="failed" if rc else "completed")
    assert receipt["conformance"] == "missing" and receipt["evidence_use"] == "diagnostic"
    assert receipt["input_integrity"] == problem
    analyst = _run(parent, "analysis")
    assert study_feedback.resolve_return(analyst, "d-1")["input_integrity"] == problem
    result = await finish._finish(child, outcome="success", summary="Other files are present.",
                                  deliverables=[{"path": str(predictions)}])
    assert result["status"] == "success_unsupported"
    assert any(c.get("input_integrity") == problem for c in result["contradictions"])
    closed = await finish._finish(child, outcome="partial", summary="Inputs require reconciliation.")
    assert closed["status"] == "success"
    assert any(c.get("input_integrity") == problem for c in closed["delivery"]["contradictions"])
    receipt = finish._model_finish_receipt(closed, state=child)
    assert name in receipt["sealed_limitations"][0]
    call = {"id": "done", "type": "function", "function": {"name": "finish", "arguments": "{}"}}
    return_sealed_finish(SimpleNamespace(state=child, messages=[
        LLMMessage(role="assistant", tool_calls=[call]),
        LLMMessage(role="tool", name="finish", tool_call_id="done", content=json.dumps(receipt)),
    ]))
    assert name in child.hook_state["_loop_terminal"]["final_text"]


@pytest.mark.asyncio
async def test_already_observed_change_is_not_erased_before_settlement(project):
    _, child, base, job, _ = await _submitted(project)
    path = base / "labels.json"
    old = path.read_bytes()
    path.write_bytes(b"changed")
    observed = job_settlement._output_diff(child, "job")
    path.write_bytes(old)
    result = job_settlement.settle_terminal(child, job, evidence={"exit_code": 0},
                                            output_observation=observed)
    measurement = result["record"]["study_measurement"]
    assert measurement["conformance"] == "missing"
    assert measurement["input_integrity"]["actual_sha256"] == sha256(b"changed").hexdigest()


@pytest.mark.asyncio
async def test_observed_deletion_survives_restore_without_attributing_an_unrelated_job(project):
    _, child, base, job, _ = await _submitted(project)
    path = base / "labels.json"
    original = path.read_bytes()
    path.unlink()
    observed = job_settlement._output_diff(child, "job")
    path.write_bytes(original)
    unrelated = measure.terminal(child, "other", job, observed, "FAILED", 1)
    assert "input_integrity" not in unrelated.get("study_measurement", {})
    result = job_settlement.settle_terminal(child, job, evidence={"exit_code": 0},
                                            output_observation=observed)
    issue = result["record"]["study_measurement"]["input_integrity"]
    assert issue["status"] == "unverifiable" and issue["actual_sha256"] is None


@pytest.mark.asyncio
async def test_input_change_does_not_turn_cancel_into_a_process_failure(project):
    _, child, base, job, _ = await _submitted(project)
    (base / "evaluate.py").write_bytes(b"changed")
    result = job_settlement.settle_terminal(child, job, evidence={"sandbox_status": "cancelled"})
    row = result["record"]
    assert row["derived_state"] == "CANCELLED" and row["exit_code"] is None
    assert row["study_measurement"]["input_integrity"]["path"] == "experiments/evaluate.py"


@pytest.mark.asyncio
async def test_remote_observation_does_not_name_local_inputs(project):
    _, child, base, job, _ = await _submitted(project)
    observation = {"coordinate_space": "slurm_remote", "deleted": [str(base / "labels.json")]}
    result = measure.terminal(child, "job", job, observation, "FAILED", 1)
    assert result["study_measurement"]["conformance"] == "missing"
    assert "input_integrity" not in result["study_measurement"]


@pytest.mark.asyncio
async def test_missing_input_is_not_reported_as_confirmed_content_change(project):
    parent, child, base, job, _ = await _submitted(project)
    (base / "labels.json").unlink()
    record = job_settlement.settle_terminal(child, job, evidence={"exit_code": 1})["record"]
    issue = record["study_measurement"]["input_integrity"]
    assert issue["status"] == "unverifiable"
    assert issue["actual_sha256"] is None
    assert _return(parent, child)["input_integrity"] == issue


@pytest.mark.asyncio
@pytest.mark.parametrize("rc", [0, 1])
async def test_working_edits_and_ordinary_job_failures_are_not_input_changes(project, rc):
    parent, child, base, job, _ = await _submitted(project)
    scratch = base / "working-copy.py"
    scratch.write_text("draft")
    scratch.write_text("revision")
    (base / "labels.json").touch()
    row = job_settlement.settle_terminal(child, job, evidence={"exit_code": rc})["record"]
    measured = row["study_measurement"]
    assert "input_integrity" not in measured
    assert measured["conformance"] == ("passed" if not rc else "missing")
    assert "input_integrity" not in _return(parent, child)
    assert scratch.read_text() == "revision"


@pytest.mark.asyncio
async def test_native_preparation_rechecks_the_bound_files_not_an_edited_list(project):
    from core.planned_task_proposal import ProposalPending

    _, child, base, _, _ = await _submitted(project)
    launch = next(r["study_launch"] for r in ledger.open_ledger(child).records() if r.get("study_launch"))
    assert set(measure.pinned_inputs(child, launch)) == {base / "labels.json", base / "evaluate.py"}
    with pytest.raises(ProposalPending) as conflict:
        measure.pinned_inputs(child, {**launch, "files": {}})
    assert conflict.value.code == "study_assignment_changed"
    (base / "labels.json").write_bytes(b"revised")
    with pytest.raises(ProposalPending) as changed:
        measure.pinned_inputs(child, launch)
    assert changed.value.code == "study_input_changed"
    assert changed.value.facts["input_integrity"]["path"] == "experiments/labels.json"
