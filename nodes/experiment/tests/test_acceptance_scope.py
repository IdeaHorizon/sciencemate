"""Same observations, different goals. No second run or new formal conditions."""
import json

import pytest

from core.task_outcome import task_outcome
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_060_natural_task_verification import _run, _state
from nodes.experiment.tools import finish, ledger, obligations


def _fixture(tmp_path, goal):
    state = _state(tmp_path, task=goal)
    path = _produce(state, ledger.open_ledger(state, write=True), "build/observed.json", b'{"count":3}')
    return state, {"kind": "file", "path": str(path)}


def _deliver(state, target, *checks, purpose=None, next_step=""):
    item = {"requirement": "The observed count equals ten", "checks": list(checks)}
    if purpose:
        item["purpose"] = purpose
    return _run(finish._finish_for_model(
        state, outcome="success", summary="Saved result.", deliverables=[{"path": target["path"]}],
        verification=[item] if checks else [], next_step=next_step,
    ))


@pytest.mark.parametrize("goal,purpose,expected", [
    ("Obtain ten observations", "support", "partial"),
    ("Find out whether the count is ten", "observe", "success"),
    ("Obtain ten observations", None, "partial"),
])
def test_verified_counterexample_and_negative_answer(tmp_path, goal, purpose, expected):
    state, target = _fixture(tmp_path, goal)
    checks = [{**target, "json_equals": {"/count": 10}}]
    before = obligations.frozen(state)
    result = _deliver(state, target, *checks, purpose=purpose)
    assert result["status"] == "success" and result["outcome"] == expected, result
    assert result["evidence_scope"]["concerns"][0]["reason"] == "field_mismatch"
    parent = task_outcome(state)
    assert parent["outcome"] == expected
    assert "pending" not in parent["findings"]
    assert parent["findings"]["counts"]["verification_concerns"] == 1
    assert parent["findings"]["detail_ref"]["field"] == "/evaluation/evidence_scope"
    if expected == "partial":
        assert "未证实" in parent["detail"]
        assert parent["findings"]["detail_ref"]["artifact_id"] == result["artifact_ids"]["clean_results"]
    assert obligations.frozen(state) == before
    clean = json.loads(state.read_artifact(result["artifact_ids"]["clean_results"])["content"])
    assert clean["evaluation"]["success_supported"] == (expected == "success")
    assert clean["delivery"]["outcome"] == expected
    assert clean["evaluation"]["checks"][0]["evidence"]["content_verification"]["failed_pointers"] == ["/count"]
    replay = _deliver(state, target, *checks, purpose=purpose)
    assert replay["reused_manifest"] and replay["evidence_scope"] == result["evidence_scope"]
    assert task_outcome(state)["findings"] == parent["findings"]


@pytest.mark.parametrize("advice", ["", "Repeat with an independent calibration."])
def test_file_identity_alone_is_not_a_content_check(tmp_path, advice):
    state, target = _fixture(tmp_path, "Write the file")
    receipt = _deliver(state, target, next_step=advice)
    assert receipt["outcome"] == "success"
    scope = receipt["evidence_scope"]
    assert scope["verified_objects"] == 1
    assert scope["content_reads"] == scope["checks_executed"] == 0
    assert receipt["verification_observations"]["semantic_coverage"] == "not_assessed"
    assert any("没有核对内容字段" in text for text in receipt["sealed_limitations"])
    assert receipt["sealed_next_step"] == advice
    clean = json.loads(state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"])
    assert clean["delivery"]["next_step"] == (advice or None)
    if advice:
        assert task_outcome(state)["findings"]["pending"] == advice
    else:
        assert "findings" not in task_outcome(state)


@pytest.mark.parametrize("purpose,expected", [("observe", "success"), ("support", "partial")])
def test_verification_concerns_preserve_the_authors_check(tmp_path, purpose, expected):
    state, target = _fixture(tmp_path, "Report count")
    advice = "Compare independent measurements."
    receipt = _deliver(state, target, {**target, "json_equals": {"/unknown": 5}},
                       purpose=purpose, next_step=advice)
    assert receipt["outcome"] == expected
    assert receipt["sealed_next_step"] == advice
    info = task_outcome(state)["findings"]
    assert info["pending"] == advice
    assert info["counts"]["verification_concerns"] == 1
    assert info["detail_ref"]["artifact_id"] == receipt["artifact_ids"]["clean_results"]


def test_duplicate_alias_does_not_prove_the_declared_agreement(tmp_path):
    state, target = _fixture(tmp_path, "Compare two measurements")
    path = state.root / "build"
    checks = [{**target, "path": name, "json_value": "/count"}
              for name in [target["path"], f"{path}/./observed.json"]]
    methods = [{"requirement": "Both counts agree", "agree": True, "purpose": "support", "checks": checks}]
    receipt = _run(finish._finish_for_model(state, outcome="success", summary="Agrees", verification=methods))
    assert receipt["outcome"] == "partial" and receipt["claim_observations"]["counts"] == {"unverified": 1}


def test_an_unrelated_field_in_the_same_group_cannot_reject_the_delivered_file(tmp_path):
    state, target = _fixture(tmp_path, "Record three observations")
    other = _produce(state, ledger.open_ledger(state, write=True), "build/other.json", b'{"count":4}')
    receipt = _deliver(state, target, target, {"kind": "file", "path": str(other), "json_equals": {"/count": 3}})
    assert receipt["outcome"] == "success"
    assert receipt["evidence_scope"]["concerns"][0]["limits_claim"] is False


def test_missing_diagnostic_field_is_not_an_observed_value(tmp_path):
    state, target = _fixture(tmp_path, "Record three observations")
    receipt = _deliver(state, target, {**target, "json_equals": {"/unknown": 5}})
    assert receipt["outcome"] == "success"
    assert receipt["evidence_scope"]["content_reads"] == 0
    assert receipt["evidence_scope"]["concerns"][0]["reason"] == "check_not_verified"


@pytest.mark.parametrize("same_group", [True, False])
def test_bad_optional_method_cannot_erase_a_valid_read(tmp_path, same_group):
    state, target = _fixture(tmp_path, "Obtain ten observations")
    field = {**target, "json_equals": {"/count": 10}}
    invalid = {"kind": "check", "command": "printf diagnostic", "timeout_s": 0}
    methods = [{"requirement": "Ten observations", "checks": [field]}]
    if same_group:
        methods[0]["checks"].append(invalid)
    else:
        methods.append({"requirement": "A diagnostic", "checks": [invalid]})
    receipt = _run(finish._finish_for_model(state, outcome="success", summary="Saved",
                   deliverables=[{"path": target["path"]}], verification=methods))
    assert receipt["outcome"] == "partial"
    assert receipt["verification_observations"]["invalid_methods"] == 1
    assert receipt["evidence_scope"]["checks_executed"] == 0
    assert receipt["evidence_scope"]["content_reads"] == 1


@pytest.mark.parametrize("revision", ["drop_check", "drop_both", "relabel"])
def test_removing_a_check_is_not_a_correction_but_rechecking_does_not_rerun_the_payload(tmp_path, revision):
    state, target = _fixture(tmp_path, "Record three observations")
    first = _deliver(state, target, {**target, "json_equals": {"/count": 4}})
    assert first["outcome"] == "partial"
    if revision == "drop_both":
        omitted = _run(finish._finish_for_model(state, outcome="success", summary="Done"))
    elif revision == "relabel":
        omitted = _deliver(state, target, {**target, "json_equals": {"/count": 4}}, purpose="observe")
    else:
        omitted = _deliver(state, target)
    assert omitted["outcome"] == "partial"
    assert omitted["evidence_scope"]["concerns"][0]["previous_delivery"] == first["closure_id"]
    corrected = _deliver(state, target, {**target, "json_equals": {"/count": 3}})
    assert corrected["outcome"] == "success"
    assert corrected["revision"] == 3
    assert sum(r["kind"] == "action_started" for r in ledger.open_ledger(state).records()) == 1


@pytest.mark.parametrize("code", [2, 74])
def test_exit_alone_does_not_certify_a_result_or_identify_a_script_failure(tmp_path, code):
    state = _state(tmp_path, task="Produce the requested result.")
    led = ledger.open_ledger(state, write=True)
    led.append("action_started", action_id="attempt", tool="safe_run_bash", effect_class="experiment")
    led.append("action_settled", action_id="attempt", state="settled", exit_code=code)
    result = _run(finish._finish_for_model(state, outcome="success", summary="Done"))
    assert result["outcome"] == "partial"
    assert result["evidence_scope"]["concerns"] == [{"reason": "only_failed_executions", "limits_claim": True}]
    assert "shell_script_crlf" not in result["sealed_summary"]


@pytest.mark.parametrize("marker,executed,code,stdout,frozen,expected", [
    ("SUM=21", True, 0, "SUM=21", True, "success"),
    ("SUM=21", True, 0, "SUM=21", False, "partial"),
    ("SUM=21", True, 1, "SUM=21", False, "partial"),
    ("SUM=21", False, 0, "SUM=21", False, "partial"),
    ("SUM=21", True, 0, "SUM=12", False, "partial"),
    (None, True, 0, "diagnostic", False, "partial"),
    (" ", True, 0, "diagnostic only", False, "partial"),
])
def test_file_free_check_after_a_failed_attempt_needs_actual_positive_evidence(
        tmp_path, monkeypatch, marker, executed, code, stdout, frozen, expected):
    task = "Verify the sum from one through six."
    check = {"kind": "check", "command": "python selftest.py"}
    if marker is not None:
        check["expect_stdout_contains"] = marker
    state = _state(tmp_path, task=task, formal_required=[check] if frozen else None)
    led = ledger.open_ledger(state, write=True)
    led.append("action_started", action_id="attempt", tool="safe_run_bash", effect_class="experiment")
    led.append("action_settled", action_id="attempt", state="settled", exit_code=7)

    async def run(_state, method):
        return {"exit_code": code, "executed": executed, "stdout_tail": stdout}

    monkeypatch.setattr(finish, "_check_runner", run)
    receipt = _run(finish._finish_for_model(
        state, outcome="success", summary="Inspected the result.",
        verification=[{"requirement": task, "checks": [check]}],
    ))
    assert receipt["outcome"] == expected
    assert any("attempt (exit 7)" in text for text in receipt["sealed_limitations"])
    scope = receipt["evidence_scope"]
    assert any(item["reason"] == "only_failed_executions" for item in scope["concerns"]) == (expected == "partial")


@pytest.mark.parametrize("other", [
    {"kind": "file", "path": "missing.json"},
    {"kind": "check", "command": "python primary.py", "expect_stdout_contains": "DONE"},
])
def test_unrelated_passing_marker_cannot_hide_a_missing_output_or_failed_check(tmp_path, monkeypatch, other):
    state = _state(tmp_path, task="Verify the primary result.")
    led = ledger.open_ledger(state, write=True)
    led.append("action_started", action_id="attempt", tool="safe_run_bash", effect_class="experiment")
    led.append("action_settled", action_id="attempt", state="settled", exit_code=7)
    auxiliary = {"kind": "check", "command": "python probe.py", "expect_stdout_contains": "READY"}

    async def run(_state, method):
        if method["command"] == auxiliary["command"]:
            return {"exit_code": 0, "executed": True, "stdout_tail": "READY"}
        return {"exit_code": 1, "executed": True, "stdout_tail": ""}

    monkeypatch.setattr(finish, "_check_runner", run)
    receipt = _run(finish._finish_for_model(
        state, outcome="success", summary="Probe passed.",
        verification=[{"requirement": "Verify the primary result.", "checks": [other, auxiliary]}],
    ))
    assert receipt["outcome"] == "partial"
    assert any(item["reason"] == "only_failed_executions" for item in receipt["evidence_scope"]["concerns"])


@pytest.mark.parametrize("purpose,linked,expected", [
    ("observe", True, "success"), (None, False, "success"), (None, True, "success"),
    ("support", True, "partial"),
])
def test_retains_failed_advisory_without_inventing_an_output_mismatch(tmp_path, monkeypatch, purpose, linked, expected):
    state, target = _fixture(tmp_path, "Record count")
    calls = []

    async def run(_state, method):
        calls.append(method["command"])
        return {"exit_code": 1, "executed": True, "stderr_tail": "", "stdout_tail": ""}

    monkeypatch.setattr(finish, "_check_runner", run)
    checks = [target] if linked else []
    checks.append({"kind": "check", "command": "grep -q value result"})
    result = _deliver(state, target, *checks, purpose=purpose)
    assert result["outcome"] == expected, result
    assert result["evidence_scope"]["concerns"][0]["reason"] == "check_not_verified"
    assert len(calls) == 1
    second = _deliver(state, target, {**target, "json_equals": {"/count": 3}}, purpose="support")
    assert second["revision"] == 2 and second["outcome"] == "success"
    assert second["evidence_scope"]["content_reads"] == 1
    assert len(calls) == 1
    assert sum(r.get("kind") == "action_started" and r.get("tool") == "safe_run_bash"
               for r in ledger.open_ledger(state).records()) == 1
