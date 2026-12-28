"""A successful operation may still have material verification limits."""
import asyncio
import json

import pytest

from core.state import State
from core.task_outcome import record_task_outcome, task_outcome
from nodes.experiment.tests.test_060_core_completion_handoff import _finalize
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tools import delivery_transaction, finish, ledger, run_bootstrap


def _report(tmp_path, *, category="toolchain_build", formal_check=False):
    state = State.new("experiment", tmp_path / "runs", project_id="p", session_id="owner")
    path = state.root / "build/observed.json"
    inputs = {
        "experiment_spec": "Record the observed count and investigate any discrepancy.",
        "prereg_assignment": {"kind": "none", "reason": "fixture"},
        "required_outputs": [{"kind": "file", "path": str(path)}],
    }
    if category:
        inputs.update(scope="operation", operation_category=category)
    if formal_check:
        inputs["required_outputs"][0]["json_equals"] = {"/count": 3}
    state.hook_state["node_inputs"] = inputs
    asyncio.run(run_bootstrap.establish(state))
    _produce(state, ledger.open_ledger(state, write=True), "build/observed.json", b'{"count":3}')
    return state, {"kind": "file", "path": str(path)}


@pytest.mark.parametrize("category", [None, "format_validation"])
def test_formal_file_identity_does_not_hide_unverified_contents(tmp_path, category):
    state, _ = _report(tmp_path, category=category)
    receipt = asyncio.run(finish._finish_for_model(state, outcome="success", summary="Recorded."))
    assert receipt["outcome"] == "success" and receipt["required_satisfied"] == "1/1"
    assert "未检查具体内容" in receipt["evidence_scope"]["verification_notice"]
    assert receipt["evidence_scope"]["verification_notice"] in task_outcome(state)["detail"]
    assert not receipt["sealed_next_step"] and "findings" not in task_outcome(state)


def test_verified_formal_field_needs_no_extra_method_or_content_warning(tmp_path):
    state, _ = _report(tmp_path, category="format_validation", formal_check=True)
    receipt = asyncio.run(finish._finish_for_model(state, outcome="success", summary="Recorded."))
    assert receipt["outcome"] == "success"
    assert receipt["evidence_scope"]["content_reads"] == 1
    assert not receipt["sealed_next_step"] and "findings" not in task_outcome(state)


def test_invalid_diagnostic_survives_a_successful_formal_check(tmp_path):
    state, _ = _report(tmp_path, formal_check=True)
    receipt = asyncio.run(finish._finish_for_model(
        state, outcome="success", summary="Recorded.",
        verification=[{"requirement": "Inspect an optional diagnostic",
                       "checks": [{"kind": "check", "command": "diagnostic", "timeout_s": 0}]}]))
    assert receipt["outcome"] == "success"
    assert receipt["verification_observations"]["invalid_methods"] == 1
    assert receipt["evidence_scope"]["checks_executed"] == 0
    parent = task_outcome(state)
    assert "无法确认" in parent["detail"]
    assert parent["findings"]["counts"]["invalid_methods"] == 1
    assert "pending" not in parent["findings"]


@pytest.mark.parametrize("exit_code", [0, 1, None])
def test_operation_forwards_check_limits_and_replays_without_rerunning(tmp_path, monkeypatch, exit_code):
    state, target = _report(tmp_path)
    calls = []

    async def check(_state, method):
        calls.append(method["command"])
        if exit_code is None:
            raise OSError("checker unavailable")
        return {"executed": True, "exit_code": exit_code, "stdout_tail": "", "stderr_tail": ""}

    monkeypatch.setattr(finish, "_check_runner", check)
    args = dict(outcome="success", summary="Recorded.", next_step="Compare the original logs.",
                verification=[{"requirement": "Inspect the result", "purpose": "observe",
                               "checks": [target, {"kind": "check", "command": "diagnostic"}]}])
    receipt = asyncio.run(finish._finish_for_model(state, **args))
    assert receipt["outcome"] == "success"
    assert receipt["evidence_scope"]["content_reads"] == 0
    assert receipt["evidence_scope"]["checks_executed"] == int(exit_code is not None)
    parent = task_outcome(state)
    assert parent["outcome"] == "success"
    findings = parent["findings"]
    note = "检查命令" if exit_code == 0 else "未通过"
    assert findings["pending"] == args["next_step"]
    assert note in parent["detail"]
    ref = findings["detail_ref"]
    assert ref["artifact_id"] == receipt["artifact_ids"]["clean_results"]
    assert ref["field"] == ("/delivery" if exit_code == 0 else "/evaluation/evidence_scope")
    clean = json.loads(state.read_artifact(ref["artifact_id"])["content"])
    assert note in clean["evaluation"]["evidence_scope"]["verification_notice"]
    assert findings["pending"] == clean["delivery"]["next_step"] == receipt["sealed_next_step"]

    reopened = State.reopen("experiment", tmp_path / "runs", state.run_id, project_id="p", session_id="owner")
    reopened.hook_state["node_inputs"] = dict(state.hook_state["node_inputs"])
    replay = asyncio.run(finish._finish_for_model(reopened, **args))
    assert replay["reused_manifest"] and replay["revision"] == ref["version"] == 1
    assert _finalize(reopened)["node_task_outcome"] == parent
    assert calls == ["diagnostic"]


@pytest.mark.parametrize("purpose,expected", [("observe", "success"), ("support", "partial")])
def test_negative_observation_and_unsupported_claim_survive_finalization(tmp_path, purpose, expected):
    state, target = _report(tmp_path)
    receipt = asyncio.run(finish._finish_for_model(
        state, outcome="success", summary="Count was three.",
        verification=[{"requirement": "Count is ten", "purpose": purpose,
                       "checks": [{**target, "json_equals": {"/count": 10}}]}]))
    assert receipt["outcome"] == expected
    summary = _finalize(state)
    assert summary["node_task_outcome"]["outcome"] == expected
    findings = summary["node_task_outcome"]["findings"]
    assert "pending" not in findings and not receipt["sealed_next_step"]
    assert findings["counts"]["verification_concerns"] == 1
    assert findings["detail_ref"]["field"] == "/evaluation/evidence_scope"
    assert summary["status"] == ("completed" if expected == "success" else "incomplete")


@pytest.mark.parametrize("outcome", [None, "success", "partial"])
def test_same_output_without_finish_preserves_independent_result(tmp_path, outcome):
    state, _ = _report(tmp_path)
    if outcome:
        record_task_outcome(state, outcome, detail="Observed three.", reported_by="inspection")
    recorded = task_outcome(state)
    summary = _finalize(state)
    assert summary["node_task_outcome"] == recorded
    assert summary["status"] == ("incomplete" if outcome == "partial" else "completed")
    assert summary["completion_admission"]["facts"]["quality_status"] == "unverified"
    assert delivery_transaction.read_manifest(state) is None


@pytest.mark.parametrize("task,independent_failure,expected", [
    ("Run the simulation to normal exit.", False, "partial"),
    ("Produce at least one new valid text result.", True, "partial"),
    ("Generate at least two files.", False, "partial"),
    ("Generate at least one hundred files.", False, "partial"),
    ("Generate at least one CSV file.", False, "partial"),
    ("Generate at least one file. Run the simulation, extra trials are optional.", False, "partial"),
    ("Generate at least one file. Extra trials are optional: run the simulation.", False, "partial"),
    ("Generate at least one file. Extra trials are optional.", False, "success"),
    ("至少生成一份有效文本结果。", False, "success"),
    ("至少生成两份有效文本结果。", False, "partial"),
    ("至少生成一份有效文本结果。还要运行模拟。", False, "partial"),
])
def test_selected_glob_cannot_clear_an_independent_failure(tmp_path, task, independent_failure, expected):
    state = State.new("experiment", tmp_path / "runs", project_id="p", session_id="owner")
    state.hook_state["node_inputs"] = {"experiment_spec": task}
    asyncio.run(run_bootstrap.establish(state))
    led = ledger.open_ledger(state, write=True)
    _produce(state, led, "build/a_failed.txt", b"failed attempt", exit_code=7)
    good = _produce(state, led, "build/z_good.txt", b"valid candidate")
    if independent_failure:
        _produce(state, led, "build/independent.log", b"independent failure", exit_code=3)

    receipt = asyncio.run(finish._finish_for_model(
        state, outcome="success", summary="One text file was selected.",
        verification=[{"requirement": task, "checks": [
            {"kind": "glob", "pattern": str(good.parent / "*.txt"), "min_count": 1}]}]))
    clean = json.loads(state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"])
    glob = next(c for c in clean["evaluation"]["checks"] if "selected_objects" in c["evidence"])
    assert glob["passed"] and glob["evidence"]["selected"] == [str(good)]
    assert glob["evidence"]["matched"] == 2
    assert receipt["outcome"] == clean["delivery"]["outcome"] == task_outcome(state)["outcome"] == expected
