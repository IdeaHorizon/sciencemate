"""A comparator may be corrected. A different expected value is not proof of a different task."""
import json

import pytest

from core.task_outcome import task_outcome
from nodes.experiment.tests.test_060_core_completion_handoff import _finalize
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_060_natural_task_verification import _python_command, _run, _state
from nodes.experiment.tools import finish, ledger


def _start(tmp_path, task, raw, name="metrics.json"):
    state = _state(tmp_path, task=task)
    path = _produce(state, ledger.open_ledger(state, write=True), "build/" + name, raw)
    return state, path


def _close(state, path, expected=None, purpose=None, declare=True, field="/phase"):
    methods = []
    if expected is not None:
        item = {"requirement": "Inspect the produced value", "checks": [
            {"kind": "file", "path": str(path), "json_equals": {field: expected}}]}
        if purpose:
            item["purpose"] = purpose
        methods.append(item)
    result = _run(finish._finish_for_model(
        state, outcome="success", summary="Completed.", verification=methods,
        deliverables=[{"path": str(path)}] if declare else []))
    assert result["status"] == "success", result
    assert task_outcome(state)["outcome"] == result["outcome"]
    return result


@pytest.mark.parametrize("purpose", [None, "support", "observe"])
@pytest.mark.parametrize("declare", [False, True])
def test_self_consistent_check_does_not_redefine_task(tmp_path, purpose, declare):
    state, path = _start(tmp_path, "Produce metrics.json with phase set to liquid.", b'{"phase":"gas"}')
    result = _close(state, path, "gas", purpose, declare)
    assert result["outcome"] == "partial"
    assert result["evidence_scope"]["concerns"][0]["reason"] == "task_value_mismatch"
    assert result["verification_observations"]["not_passed"] == 0
    assert "phase" in task_outcome(state)["detail"]


@pytest.mark.parametrize("goal,expected", [("solid", "partial"), ("liquid", "success")])
def test_identical_revisions_depend_on_frozen_goal(tmp_path, goal, expected):
    state, path = _start(tmp_path, f"Write metrics.json with phase set to {goal}.", b'{"phase":"liquid"}')
    original = path.stat().st_mtime_ns
    first = _close(state, path, "solid")
    assert first["outcome"] == ("partial" if goal == "solid" else "success")
    state.hook_state["node_inputs"]["experiment_spec"] = "Produce metrics.json with phase set to liquid."
    _close(state, path, declare=False)
    result = _close(state, path, "liquid", "support")
    assert result["outcome"] == expected
    assert _close(state, path, "liquid", "support")["reused_manifest"]
    assert path.stat().st_mtime_ns == original
    assert sum(r["kind"] == "action_started" for r in ledger.open_ledger(state).records()) == 1


@pytest.mark.parametrize("actual,expected", [(b"yes", "success"), (b"no!", "partial"), (b"yes\n", "partial")])
def test_exact_bytes_do_not_depend_on_delivery_list(tmp_path, actual, expected):
    state, path = _start(tmp_path, 'Create readout containing exactly 3 bytes "yes".', actual, "readout")
    assert _close(state, path, declare=False)["outcome"] == expected


@pytest.mark.parametrize("declare", [False, True])
@pytest.mark.parametrize("prior_failure", [False, True])
@pytest.mark.parametrize("suffix,actual,expected", [
    ("", b"ready", "success"), ("", b"wrong", "partial"), ("", b"ready\n", "partial"),
    (" followed by a newline", b"ready\n", "success"),
    (" followed by a newline", b"ready\r\n", "success"),
    (" followed by a newline", b"ready\n\n", "partial"),
    (" followed by a newline", b"ready", "partial"),
])
def test_original_text_has_one_verdict_across_execution_histories(tmp_path, declare, prior_failure, suffix,
                                                                   actual, expected):
    state = _state(tmp_path, task=f"Create status.txt containing exactly ready{suffix}.")
    led = ledger.open_ledger(state, write=True)
    if prior_failure:
        _attempt(led, effect_class="experiment")
    path = _produce(state, led, "build/status.txt", actual)
    receipt = _close(state, path, declare=declare)
    assert receipt["outcome"] == expected
    assert receipt["evidence_scope"]["basis_counts"]["task_literal"] == 1
    assert receipt["evidence_scope"]["content_reads"] == 1
    assert path.read_bytes() == actual


@pytest.mark.parametrize("actual,observed", [(b"ok", "matched"), (b"not ok", "mismatch")])
def test_plain_text_is_also_observed_without_a_finish_call(tmp_path, actual, observed):
    state, _ = _start(tmp_path, "Create sample.txt containing exactly ok.", actual, "sample.txt")
    final = _finalize(state)
    assert final["completion_admission"]["facts"]["content"][observed] == 1
    if observed == "mismatch":
        assert final["node_task_outcome"]["outcome"] == "partial"


def test_typo_in_model_method_does_not_defeat_the_original_condition(tmp_path):
    state, path = _start(tmp_path, "生成 metrics.json，要求 /samples = 12。", b'{"samples":12}')
    result = _close(state, path, 21, field="/samples")
    assert result["outcome"] == "success"
    assert result["verification_observations"]["not_passed"] == 1
    assert result["evidence_scope"]["concerns"][0]["reason"] == "method_expectation_conflict"


@pytest.mark.parametrize("declare", [True, False])
def test_matching_an_inferred_standard_does_not_certify_its_origin(tmp_path, declare):
    state, path = _start(tmp_path, "Report the phase according to the submitted protocol.", b'{"phase":"gas"}')
    result = _close(state, path, "gas", "support", declare)
    assert result["outcome"] == "success"
    assert result["evidence_scope"]["model_only_matches"] == 1
    assert "模型自拟" in task_outcome(state)["detail"]


@pytest.mark.parametrize("goal", [
    "Determine whether metrics.json has phase set to liquid.",
    "Do not write metrics.json with phase set to liquid.",
    "Example: write metrics.json with phase set to liquid.",
    "Write metrics.json with phase set to liquid or gas.",
    "Write metrics.json with phase set to liquid if requested.",
    "Run the inventory. Write metrics.json with phase set to liquid only if possible.",
    "Examples: write metrics.json with phase set to liquid.",
])
def test_question_example_or_condition_does_not_become_a_target(tmp_path, goal):
    state, path = _start(tmp_path, goal, b'{"phase":"gas"}')
    assert _close(state, path, "liquid", "observe")["outcome"] == "success"


def test_same_basename_is_not_enough_to_choose_a_producer(tmp_path):
    state, path = _start(tmp_path, "Write metrics.json with phase set to gas.", b'{"phase":"gas"}')
    _produce(state, ledger.open_ledger(state, write=True), "build/other/metrics.json", b'{"phase":"liquid"}')
    result = _close(state, path, "gas", declare=False)
    assert result["outcome"] == "partial"
    assert result["evidence_scope"]["concerns"][0]["reason"] == "task_target_unresolved"


def test_the_only_suffix_match_can_still_be_the_wrong_object(tmp_path):
    state, path = _start(tmp_path, "Produce final/metrics.json with phase set to gas.",
                         b'{"phase":"gas"}', "archive/final/metrics.json")
    result = _close(state, path, "gas")
    assert result["outcome"] == "partial"
    assert result["evidence_scope"]["concerns"][0]["reason"] == "task_target_unresolved"


@pytest.mark.parametrize("expected,actual,ok", [
    ("1", "1.0000000000000001", False), ("1.0000000000000001", "1", False),
    ("1.0000000000000001", "1.0000000000000001", True), ("1.25e-2", "0.012500", True),
    ("0", "1e-400", False), ('"1"', "1", False),
])
def test_numeric_assignment_is_not_rounded_to_a_binary_float(tmp_path, expected, actual, ok):
    state, path = _start(tmp_path, f"Write metrics.json with gain set to {expected}.",
                         ('{"gain":' + actual + '}').encode())
    result = _close(state, path)
    assert result["evidence_scope"]["basis_counts"]["task_literal"] == 1
    assert result["outcome"] == ("success" if ok else "partial")


def test_later_correction_needs_its_own_claim_and_no_reexecution(tmp_path):
    state, path = _start(tmp_path, "Produce metrics.json with phase set to gas.", b'{"phase":"solid"}')
    assert _finalize(state)["node_task_outcome"]["outcome"] == "partial"
    _produce(state, ledger.open_ledger(state, write=True), "build/metrics.json", b'{"phase":"gas"}')
    # The new producer resolves the measured discrepancy, not unrelated work.
    assert _finalize(state)["completion_admission"]["facts"]["content"]["matched"] == 1
    assert _close(state, path)["outcome"] == "success"
    assert _finalize(state)["node_task_outcome"]["outcome"] == "success"
    assert sum(r["kind"] == "action_started" for r in ledger.open_ledger(state).records()) == 2


def test_the_same_false_field_is_not_counted_twice_and_repair_is_possible(tmp_path):
    state, path = _start(tmp_path, "Write metrics.json with phase set to gas.", b'{"phase":"solid"}')
    first = _close(state, path, "gas")
    assert first["outcome"] == "partial" and first["evidence_scope"]["claims_unconfirmed"] == 1
    _produce(state, ledger.open_ledger(state, write=True), "build/metrics.json", b'{"phase":"gas"}')
    assert _close(state, path, "gas")["outcome"] == "success"


@pytest.mark.parametrize("executed,marker,purpose", [
    (True, None, "support"), (False, "check", "support"), (None, "check", "support"),
    (True, " ", "support"), (True, "check", "observe"), (True, "check", "support"),
    (True, "check", None)])
def test_bare_exit_or_absent_self_test_does_not_erase_a_failed_execution(tmp_path, monkeypatch, executed, marker, purpose):
    state = _state(tmp_path, task="Run the requested computation.")
    led = ledger.open_ledger(state, write=True)
    led.append("action_started", action_id="attempt", tool="safe_run_bash", effect_class="experiment")
    led.append("action_settled", action_id="attempt", state="settled", exit_code=7)

    async def checked(*_):
        return {"executed": executed, "exit_code": 0, "stdout_tail": "check passed", "stderr_tail": ""}

    monkeypatch.setattr(finish, "_check_runner", checked)
    method = {"kind": "check", "command": "probe"}
    if marker:
        method["expect_stdout_contains"] = marker
    group = {"requirement": "Run the requested computation.", "checks": [method]}
    if purpose:
        group["purpose"] = purpose
    result = _run(finish._finish_for_model(state, outcome="success", summary="done", verification=[group]))
    assert result["outcome"] == "partial"
    assert task_outcome(state)["outcome"] == "partial"
    assert result["evidence_scope"]["concerns"][0]["reason"] == "only_failed_executions"
    if executed is not True:
        assert result["verification_observations"]["not_passed"] == 1


def _attempt(led, key="failed", code=7, **fields):
    led.append("action_started", action_id=key, tool="safe_run_bash", **fields)
    led.append("action_settled", action_id=key, state="settled", exit_code=code)


@pytest.mark.parametrize("variant", ["before", "after", "failed_job", "mixed_jobs", "legacy", "support_only"])
def test_unrelated_success_does_not_settle_a_failed_computation(tmp_path, monkeypatch, variant):
    from nodes.experiment.tests.test_060_finish_terminal_history import job

    task = "Run the requested computation. Its command must exit with code 0."
    state = _state(tmp_path, task=task)
    led = ledger.open_ledger(state, write=True)
    if variant == "before":
        _attempt(led, "probe", 0, effect_class="experiment")
    if variant in {"failed_job", "mixed_jobs"}:
        job(led)
        if variant == "mixed_jobs":
            job(led, "different-job", "COMPLETED", 0)
    elif variant == "legacy":
        _attempt(led)
    else:
        _attempt(led, effect_class="support" if variant == "support_only" else "experiment")
    if variant == "after":
        _attempt(led, "probe", 0, effect_class="experiment")

    async def echo(*_):
        return {"executed": True, "exit_code": 0, "stdout_tail": "ready"}

    monkeypatch.setattr(finish, "_check_runner", echo)
    method = {"kind": "check", "command": "printf ready", "expect_stdout_contains": "ready"}
    expected = "success" if variant == "support_only" else "partial"
    result = _run(finish._finish_for_model(state, outcome="success", summary="done",
        verification=[{"requirement": task, "purpose": "support", "checks": [method]}]))
    clean = json.loads(state.read_artifact(result["artifact_ids"]["clean_results"])["content"])
    assert result["outcome"] == clean["delivery"]["outcome"] == task_outcome(state)["outcome"] == expected
    assert clean["evaluation"]["success_supported"] is (expected == "success")
    assert _finalize(state)["node_task_outcome"]["outcome"] == expected


@pytest.mark.parametrize("formal", [False, True])
def test_authority_of_a_check_is_independent_of_its_output(tmp_path, monkeypatch, formal):
    check = {"kind": "check", "command": "run-tests", "expect_stdout_contains": "OK"}
    state = _state(tmp_path, task="Run the designated software test.", formal_required=[check] if formal else [])
    _attempt(ledger.open_ledger(state, write=True), effect_class="experiment")

    async def run(*_):
        return {"executed": True, "exit_code": 0, "stdout_tail": "OK"}

    monkeypatch.setattr(finish, "_check_runner", run)
    for purpose in ("observe", "support", None):
        group = {"requirement": "Run the designated software test.", "checks": [check]}
        if purpose:
            group["purpose"] = purpose
        receipt = _run(finish._finish_for_model(state, outcome="success", summary="done", verification=[group]))
        assert receipt["outcome"] == ("success" if formal else "partial")
        assert task_outcome(state)["outcome"] == receipt["outcome"]


@pytest.mark.parametrize("task,program,expected", [
    ("验证 7 * 3 等于 21。", "assert 7 * 3 == 21", "success"),
    ("Verify that 31 - 3 == 28.", "assert 31-3==28; print('done')", "success"),
    ("Check that 2 + 2 equals 5.", "assert 2 + 2 == 5, exit(0)", "partial"),
    ("Verify that 33 > 31.", "assert 1 == 1", "partial"),
    ("确认 7 * 3 等于 21。", "print('assert 7 * 3 == 21')", "partial"),
    ("检查 7 * 3 等于 21。", "if False: assert 7 * 3 == 21", "partial"),
    ("Run the simulation. Verify that 7 * 3 == 21.", "assert 7*3==21", "partial"),
])
def test_only_an_executed_standalone_task_condition_can_stand_on_its_own(tmp_path, monkeypatch, task, program, expected):
    state = _state(tmp_path, task=task)
    _attempt(ledger.open_ledger(state, write=True), effect_class="experiment")

    async def run(*_):
        return {"executed": True, "exit_code": 0, "stdout_tail": ""}

    monkeypatch.setattr(finish, "_check_runner", run)
    result = _run(finish._finish_for_model(state, outcome="success", summary="done", verification=[
        {"requirement": "independent self check", "checks": [{"kind": "check", "command": _python_command(program)}]}]))
    assert result["outcome"] == expected
    assert ("independent_check" in result["evidence_scope"]) is (expected == "success")


@pytest.mark.parametrize("task,expected", [
    ("Run the simulation to normal exit.", "partial"),
    ("Create trace.txt containing exactly down.", "partial"),
    ("Create trace.txt containing exactly up.", "success"),
    ("Run the simulation to normal exit. This run must write trace.txt containing exactly up.", "partial"),
    ("Create trace.txt.", "success"),
    ("Write trace.txt with analysis and run the simulation.", "partial"),
])
@pytest.mark.parametrize("formal,declare", [(False, True), (True, True), (True, False)])
def test_a_declared_file_cannot_assign_itself_to_a_failed_task(tmp_path, task, expected, formal, declare):
    state = _state(tmp_path, task=task, formal_required=lambda s: [
        {"kind": "file", "path": str(s.root / "build/trace.txt")}] if formal else [])
    led = ledger.open_ledger(state, write=True)
    _attempt(led, effect_class="experiment")
    path = _produce(state, led, "build/trace.txt", b"up")
    receipt = _close(state, path, declare=declare)
    assert receipt["outcome"] == expected
    assert receipt["evidence_scope"]["verified_objects"] == 1


@pytest.mark.parametrize("kind", ["file", "glob", "json"])
def test_ancillary_formal_output_does_not_prove_execution(tmp_path, kind):
    def requirements(state):
        path = state.root / "build/metadata.json"
        if kind == "glob":
            return [{"kind": "glob", "pattern": str(path.parent / "*.json"), "min_count": 1}]
        return [{"kind": "file", "path": str(path), **(
            {"json_equals": {"/format": 1}} if kind == "json" else {})}]

    state = _state(tmp_path, task="Run the simulation to normal exit.", formal_required=requirements)
    led = ledger.open_ledger(state, write=True)
    _attempt(led, effect_class="experiment")
    path = _produce(state, led, "build/metadata.json", b'{"format":1}')
    receipt = _close(state, path, declare=False)
    assert receipt["outcome"] == "partial"
    assert receipt["evidence_scope"]["concerns"][0]["reason"] == "execution_result_unconfirmed"
    assert any("exit 7" in item for item in receipt["sealed_limitations"])


@pytest.mark.parametrize("formal_file", [False, True])
def test_a_matched_output_clause_never_erases_a_separate_failed_run(tmp_path, formal_file):
    task = "Execute ./driver. The job must produce metrics.json with score set to 3."
    state = _state(tmp_path, task=task, formal_required=lambda s: [
        {"kind": "file", "path": str(s.root / "build/metrics.json")}] if formal_file else [])
    led = ledger.open_ledger(state, write=True)
    _attempt(led, effect_class="experiment")
    path = _produce(state, led, "build/metrics.json", b'{"score":3}')
    result = _close(state, path)
    assert result["outcome"] == "partial"
    assert result["evidence_scope"]["content_reads"] == 1
    assert result["evidence_scope"]["concerns"][0]["reason"] == "execution_result_unconfirmed"


@pytest.mark.parametrize("actual,status", [(b"abc", "matched"), (b"ab\n", "mismatch")])
def test_direct_exit_compares_only_the_designated_output(tmp_path, actual, status, monkeypatch):
    state, path = _start(tmp_path, 'Execute ./driver --mode A. The job must write build/out with exactly 3 bytes abc.',
                         actual, "out")
    _produce(state, ledger.open_ledger(state, write=True), "build/input", b"abc")
    monkeypatch.setattr(finish, "_check_evidence", lambda *_: pytest.fail("no checker on direct exit"))
    monkeypatch.setattr(finish, "evaluate", lambda *_: pytest.fail("no report on direct exit"))
    summary = _finalize(state)
    facts = summary["completion_admission"]["facts"]
    assert facts["content"][status] == 1, summary
    assert facts["delivery_status"] == "unsealed" and facts["quality_status"] == "unverified"
    assert not state.list_artifacts("clean_results", own_only=True) and path.read_bytes() == actual
    if status == "mismatch":
        assert summary["node_task_outcome"]["outcome"] == "partial"
        assert summary["status"] == "incomplete"
    else:
        assert summary["node_task_outcome"] is None


@pytest.mark.parametrize("data,status", [
    (b'{"k":2}', "matched"), (b'{"k":3}', "mismatch"), (b'{}', "unverified"),
    pytest.param(b'{' + b' ' * 1048576 + b'"k":3}', "unverified", id="beyond-read-budget"),
])
def test_direct_observation_cannot_execute_a_formal_command(tmp_path, data, status, monkeypatch):
    state = _state(tmp_path, task="Prepare the outputs.", formal_required=lambda s: [
        {"kind": "file", "path": str(s.root / "build/metrics.json"), "json_equals": {"/k": 2}},
        {"kind": "check", "command": "exit 7"}])
    _produce(state, ledger.open_ledger(state, write=True), "build/metrics.json", data)
    monkeypatch.setattr(finish, "_check_evidence", lambda *_: pytest.fail("no checker on direct exit"))
    summary = _finalize(state)
    assert summary["completion_admission"]["facts"]["content"][status] == 1
    if status == "mismatch":
        assert summary["node_task_outcome"]["outcome"] == "partial"
    else:
        assert summary["node_task_outcome"] is None
    assert not any(row.get("tool") == "finish.check" for row in ledger.open_ledger(state).records())


@pytest.mark.parametrize("variant", ["undeclared", "other_failed_job", "other_producer", "legacy"])
def test_confirmed_stop_needs_its_own_planned_job_and_current_output(tmp_path, monkeypatch, variant):
    from nodes.experiment.tests.test_060_finish_terminal_history import job
    from nodes.experiment.tests.test_v3_confirmed_cancel_settlement import _prepared, _terminals
    from nodes.experiment.tools import resource_manager as rm

    state, record, product, _ = _prepared(tmp_path, monkeypatch, planned=variant != "undeclared",
                                         legacy_binding=variant == "legacy")
    result = _run(rm._cancel_job(state, "local", record["job_id"], reason="requested smoke stop"))
    assert result["status"] == "success", result
    terminal, = _terminals(state)
    assert terminal["derived_state"] == "CANCELLED" and terminal["exit_code"] is None
    assert str(product) in terminal["output_files"]
    led = ledger.open_ledger(state, write=True)
    if variant == "other_failed_job":
        job(led)
    elif variant == "other_producer":
        # The original path is still present, but the worker no longer owns its bytes.
        _produce(state, led, product.name, b"replacement heartbeat\n", work_root=".")

    receipt = _run(finish._finish(state, outcome="success", summary="Observed heartbeat, then stopped worker."))
    assert receipt["status"] == "success", receipt
    expected = "success" if variant == "legacy" else "partial"
    assert receipt["outcome"] == task_outcome(state)["outcome"] == expected
