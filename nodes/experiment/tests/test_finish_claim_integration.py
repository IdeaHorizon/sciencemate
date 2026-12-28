"""Check which claims a real Experiment delivery exposes to Core."""

import asyncio
import io
import json
import shlex
import sys

import pytest

from core.materials import place
from core.prereg_commitments import declared_discharges, declared_measurements, frozen_questions, unfulfilled_items
from core.project_workspace import _git
from core.state import State
from core.task_contract import PreregAssignment
from nodes.experiment.tests.test_060_delivery_revisions import _manifest as legacy_manifest
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_060_formal_task_authority import _bind
from nodes.experiment.tools import delivery_transaction, finish, ledger, run_bootstrap


PROTOCOL = """## Research Questions
### Q1: Sample coverage
```yaml
- metric: sample_count
  comparison: ">"
  threshold: 200
```
"""
DATA = b'{"sample_count":42,"unrelated":999}\n'


def _bound_state(tmp_path, *, project=None, existing_only=False, statement=False, formal_checks=None):
    state = State.new(
        "experiment", tmp_path / "runs", project_id="sample-count",
        session_id="owner", project_worktree=project,
    )
    protocol_text = PROTOCOL
    if statement:
        protocol_text = PROTOCOL.replace("  threshold: 200\n", "  threshold: 200\n- statement: Verify exactly 42 samples qualified.\n")
    protocol = state.save_artifact(
        "pre_registration", "samples", protocol_text,
        metadata={"execution_contract": {"version": 1, "scientific_params": {}, "runtime_params": {}}},
    )
    state.mark_frozen(protocol["id"], {"freeze_reason": "Use this protocol"})
    bound = state.read_artifact(protocol["id"])
    inputs = {
        "experiment_spec": "Read the result and report the observed sample count.",
        "prereg_assignment": {
            "kind": "bound", "artifact_id": protocol["id"], "version": bound["version"],
            "content_hash": bound["content_hash"],
        },
    }
    if existing_only:
        inputs["acceptance_mode"] = "existing_results_only"
    if formal_checks:
        inputs["required_outputs"] = formal_checks(state)
    state.hook_state["node_inputs"] = inputs
    result = asyncio.run(run_bootstrap.establish(state))
    assert ledger.bootstrap_phase(state) == "ready", result
    return state


def _produce_result(state):
    return _produce(state, ledger.open_ledger(state, write=True), "build/count.json", DATA)


def _methods(path):
    return [{
        "requirement": "Report the observed sample count.",
        "commitment": "sample_count",
        "checks": [{"kind": "file", "path": str(path), "json_value": "/sample_count"}],
    }]


def _close(state, methods, *, outcome="success"):
    return asyncio.run(finish._finish_for_model(
        state, outcome=outcome, summary="Sample-count evidence", verification=methods,
    ))


def _evidence_index(log):
    return log.split("## 证据索引", 1)[1].split("\n## ", 1)[0]


def test_one_readable_report_locates_execution_and_field_in_the_same_delivery(tmp_path):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    receipt = _close(state, _methods(path))
    ids = receipt["artifact_ids"]
    assert set(ids) == {"experiment_log", "clean_results", "raw_results"}
    clean = json.loads(state.read_artifact(ids["clean_results"])["content"])
    raw = json.loads(state.read_artifact(ids["raw_results"])["content"])
    report = state.read_artifact(ids["experiment_log"])["content"]
    assert raw["delivery"] == clean["delivery"] and clean["delivery"]["delivery_id"] in report
    assert report.index("## 科学报告") < report.index("Sample-count evidence") < report.index("## 工程报告")
    assert report.index("## 工程报告") < report.index("## 证据索引") < report.index("## Formal input")
    assert report.count("## 证据索引") == 1 and "/sample_count` = 42" in report
    assert "工具操作 1 项" in report and "退出码为 0 的有 1 项" in report
    assert "clean_results.actions" in report and "raw_results.ledger_records" in report
    assert "写入记录 `actions[0]`" in report
    observed = clean["evaluation"]["claim_evidence"]["items"][0]["observations"][0]
    assert observed["producer"] == clean["actions"][0]["action_id"]
    assert clean["delivery"]["formal_input"]["binding"]["content_hash"][:12] in report
    assert clean["actions"][0]["command"] == "make" and path.read_bytes() == DATA
    assert not any(r.get("tool") == "finish.check" for r in raw["ledger_records"])


def test_core_reads_count_observed_in_produced_file_even_below_threshold(tmp_path):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    receipt = _close(state, _methods(path))
    assert receipt["status"] == "success", receipt
    observed = declared_measurements(state)["sample_count"]
    assert observed["value"] == 42
    assert observed["status"] == "measured"
    assert receipt["claim_observations"]["measurements_visible_in_core"] == 1
    assert receipt["claim_observations"]["missing_or_different_in_core"] == []
    assert not declared_discharges(state)
    for artifact_id in receipt["artifact_ids"].values():
        assert state.read_artifact(artifact_id)["metadata"]["frozen"]
    assert path.read_bytes() == DATA


def test_engineering_summary_bounds_history_preserves_unknowns_and_does_not_copy_commands():
    from copy import deepcopy
    from nodes.experiment.tools import delivery_report

    sample = {
        "delivery": {"outcome": "blocked", "formal_input": {"status": "none"},
                     "gaps": [{"name": "x"}], "contradictions": []},
        "actions": [{"tool": "safe_run_bash", "command": "secret", "exit_code": 1}] * 500
                   + [{"tool": "finish.check", "exit_code": None}],
        "jobs": [{"state": "unknown", "terminal": {"derived_state": "COMPLETED", "exit_code": 0}},
                 {"state": "absent"}, {"state": "terminal", "terminal": {"derived_state": "CANCELLED"}}],
        "evaluation": {"required_total": 0, "checks": [
            {"source": "model_interpretation", "passed": False, "evidence": {"executed": False}},
            {"source": "model_interpretation", "passed": False, "evidence": {"executed": None}},
            {"source": "model_interpretation", "passed": False, "applicable": False},
        ]},
    }
    before = deepcopy(sample)
    section = "\n".join(delivery_report.engineering(sample))
    assert sample == before and "secret" not in section and len(section) < 1300
    assert "非零 500 项" in section and "actions[500]" in section
    assert "状态未知" in section and "确认未入队" in section and "COMPLETED" not in section
    assert "终态 CANCELLED，未记录退出码" in section and "1 项还不能确认" in section
    assert "确认执行 0 项，确认未执行 1 项，执行情况未知 1 项" in section
    assert "补充核查通过 0/2 项" in section and "0/0" not in section


def test_verified_measurement_and_comparison_audit_share_the_frozen_delivery(tmp_path):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    comparisons = [{
        "label": "Changed recipe",
        "baseline_ref": "baseline",
        "candidate_ref": "candidate",
        "claimed_attribution_kind": "single_factor",
        "claimed_factor": "method",
        "changed_conditions": ["method", "sample_window"],
    }]
    receipt = asyncio.run(finish._finish_for_model(
        state, outcome="success", summary="Measured count with attribution limits",
        verification=_methods(path), comparisons=comparisons,
    ))
    assert receipt["status"] == "success", receipt
    clean = json.loads(state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"])
    audit = clean["evaluation"]["comparison_attribution"]
    assert audit["flagged_count"] == 1
    assert audit["blocking"] is False
    assert audit["comparisons"][0]["effective_attribution_kind"] == "bundled_multi_factor"
    assert clean["evaluation"]["claim_evidence"]["measured_metrics"]["sample_count"]["value"] == 42
    assert declared_measurements(state)["sample_count"]["value"] == 42
    log = state.read_artifact(receipt["artifact_ids"]["experiment_log"])
    assert "bundled_multi_factor" in log["content"]
    assert log["metadata"]["frozen"]
    assert path.read_bytes() == DATA


@pytest.mark.parametrize("has_assignment", [True, False])
def test_dispatch_assignment_controls_projection_despite_opposite_node_hint(tmp_path, has_assignment):
    state = State.new("experiment", tmp_path / "runs", project_id="sample-count", session_id="owner")
    artifact = state.save_artifact(
        "pre_registration", "samples", PROTOCOL,
        metadata={"execution_contract": {"version": 1, "scientific_params": {}, "runtime_params": {}}},
    )
    state.mark_frozen(artifact["id"])
    bound = state.read_artifact(artifact["id"])
    exact = PreregAssignment.exact(artifact["id"], version=str(bound["version"]), content_hash=bound["content_hash"])
    _bind(state, exact if has_assignment else PreregAssignment.none("Software acceptance only"))
    state.hook_state["node_inputs"] = {
        "experiment_spec": "Verify the recorded count.",
        "prereg_assignment": (
            {"kind": "none", "reason": "Stale node hint"} if has_assignment else
            {"kind": "bound", "artifact_id": artifact["id"], "version": bound["version"], "content_hash": bound["content_hash"]}
        ),
    }
    asyncio.run(run_bootstrap.establish(state))
    assert ledger.bootstrap_phase(state) == "ready"
    assert ("Q1" in frozen_questions(state)) is has_assignment
    assert [item["key"] for item in unfulfilled_items(state, "Q1")] == (["sample_count"] if has_assignment else [])
    receipt = _close(state, _methods(_produce_result(state)))
    assert receipt["status"] == "success", receipt
    assert receipt["claim_observations"]["measurements_visible_in_core"] == int(has_assignment)
    assert not unfulfilled_items(state, "Q1")
    observed = declared_measurements(state)
    if has_assignment:
        assert observed["sample_count"]["value"] == 42
        assert observed["sample_count"]["prereg_binding"]["artifact_id"] == artifact["id"]
    else:
        assert "sample_count" not in observed


def test_earlier_core_measurement_is_not_overwritten_or_reported_as_this_delivery(tmp_path):
    state = _bound_state(tmp_path)
    old = state.save_artifact(
        "experiment_log", "prior", "Earlier measurement",
        metadata={"measured_metrics": {"sample_count": {"status": "measured", "value": 17}}},
    )
    state.mark_frozen(old["id"])
    receipt = _close(state, _methods(_produce_result(state)))
    assert receipt["status"] == "success", receipt
    new = state.read_artifact(receipt["artifact_ids"]["experiment_log"])
    assert new["metadata"]["measured_metrics"]["sample_count"]["value"] == 42
    assert declared_measurements(state)["sample_count"]["value"] == 17
    assert receipt["claim_observations"]["measurements_visible_in_core"] == 0
    assert receipt["claim_observations"]["missing_or_different_in_core"] == ["sample_count"]
    assert state.read_artifact(old["id"])["metadata"]["measured_metrics"]["sample_count"]["value"] == 17


@pytest.mark.parametrize("formal_id,expected", [("Q1#2", "discharged"), ("other_check", "observed_result")])
def test_only_a_bound_statement_with_its_own_formal_check_is_visible_in_core(tmp_path, formal_id, expected):
    def formal_checks(state):
        path = str(state.root / "build/count.json")
        program = (
            f"import json; from pathlib import Path; value=json.loads(Path({path!r}).read_bytes()); "
            "assert value['sample_count']==42; print('COUNT_CONFIRMED')"
        )
        return [{"id": formal_id, "kind": "check", "command": f"{shlex.quote(sys.executable)} -c {shlex.quote(program)}",
                 "expect_exit": 0, "expect_stdout_contains": "COUNT_CONFIRMED", "timeout_s": 20}]

    state = _bound_state(tmp_path, statement=True, formal_checks=formal_checks)
    path = _produce_result(state)
    methods = [{"requirement": "Verify that exactly 42 samples qualified.", "commitment": "Q1#2",
                "checks": [{"kind": "file", "path": str(path), "json_value": "/sample_count"}]}]
    receipt = _close(state, methods)
    assert receipt["status"] == "success", receipt
    claims = receipt["claim_observations"]
    assert claims["counts"] == {expected: 1}
    assert claims["discharges_visible_in_core"] == int(expected == "discharged")
    if expected == "discharged":
        got = declared_discharges(state)["Q1#2"]
        assert got["status"] == "discharged"
        assert got["check_action"]
        assert got["raw_results_artifact_id"] == receipt["artifact_ids"]["raw_results"]
    else:
        assert not declared_discharges(state)
    assert path.read_bytes() == DATA


def test_changed_produced_json_is_rechecked_and_original_delivery_is_preserved(tmp_path):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    first = _close(state, _methods(path))
    assert first["claim_observations"]["measurements_visible_in_core"] == 1
    log_id = first["artifact_ids"]["experiment_log"]
    first_log = state.read_artifact(log_id)
    assert first_log["metadata"]["measured_metrics"]["sample_count"]["value"] == 42
    _produce(state, ledger.open_ledger(state, write=True), "build/count.json", b'{"sample_count":83}')
    revised = _close(state, _methods(path))
    assert revised["status"] == "success" and revised["revision"] == 2, revised
    assert not revised["reused_manifest"]
    assert revised["claim_observations"]["measurements_visible_in_core"] == 1
    assert declared_measurements(state)["sample_count"]["value"] == 83
    previous = next(row for row in state.artifact_versions(log_id) if row["version"] == first_log["version"])
    assert previous["content"] == first_log["content"]
    assert "/sample_count` = 42" in _evidence_index(previous["content"])
    current = _evidence_index(state.read_artifact(log_id)["content"])
    assert "/sample_count` = 83" in current and "= 42" not in current
    assert "本轮产物" in current and "count.json" in current


@pytest.mark.parametrize("same_measurement", [False, True])
def test_replayed_receipt_reads_its_own_report_not_the_current_head(tmp_path, monkeypatch, same_measurement):
    from core import approvals, prereg_commitments

    state = _bound_state(tmp_path)
    path = _produce_result(state)
    args = dict(outcome="success", summary="First count", verification=_methods(path))
    state._tool_dispatches = {"first": "original-dispatch"}
    with approvals.invocation(state, "finish", args, call_id="first"):
        first = asyncio.run(finish._finish(state, **args))
    original = finish._model_finish_receipt(first, state=state)
    assert original["claim_observations"]["measurements_visible_in_core"] == 1
    new_bytes = b'{"sample_count":42}' if same_measurement else b'{"sample_count":83}'
    _produce(state, ledger.open_ledger(state, write=True), "build/count.json", new_bytes)
    revised = _close(state, _methods(path) if same_measurement else [], outcome="partial")
    assert revised["revision"] == 2 and revised["artifact_ids"] == first["artifact_ids"]
    if same_measurement:
        assert declared_measurements(state)["sample_count"]["value"] == 42
    monkeypatch.setattr(prereg_commitments, "declared_measurements",
                        lambda state: pytest.fail("A historical claim cannot use the live Core projection"))
    replay = finish._model_finish_receipt(first, state=state)
    recovered = finish._recover_finish(args, state=state, tool_call_id="first")["result"]
    assert recovered["claim_observations"] == replay["claim_observations"]
    assert recovered["verification_observations"] == replay["verification_observations"]
    assert replay["claim_observations"]["counts"] == original["claim_observations"]["counts"]
    assert replay["verification_observations"] == original["verification_observations"]
    assert replay["claim_observations"]["core_visibility"] == "not_assessed"
    assert "measurements_visible_in_core" not in replay["claim_observations"]
    assert replay["verification_observations"]["details_version"] == 1
    assert (replay["verification_observations"]["details_sha256"]
            == first["artifact_identities"]["clean_results"]["content_hash"])
    assert path.read_bytes() == new_bytes
    assert len([r for r in ledger.open_ledger(state).records() if r["kind"] == "finish"]) == 2


def test_report_projection_fails_visibly_without_falling_back_to_current_body(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    first = asyncio.run(finish._finish(
        state, outcome="success", summary="First count", verification=_methods(_produce_result(state))))
    clean_id = first["artifact_ids"]["clean_results"]
    clean = state.artifact_version(clean_id, 1)
    for bad, reason in [
        (None, "report_unavailable"),
        ({**clean, "content": ""}, "report_unavailable"),
        ({**clean, "version": 2}, "report_identity_mismatch"),
        ({**clean, "name": "other"}, "report_identity_mismatch"),
        ({**clean, "produced_by_run_id": "other"}, "report_identity_mismatch"),
        ({**clean, "metadata": {**clean["metadata"], "frozen": False}}, "report_identity_mismatch"),
        ({**clean, "metadata": {**clean["metadata"], "delivery_id": "other"}}, "report_identity_mismatch"),
        ({**clean, "content_hash": "0" * 64}, "report_hash_mismatch"),
        ({**clean, "content": clean["content"] + " "}, "report_hash_mismatch"),
    ]:
        monkeypatch.setattr(state, "artifact_version", lambda *args: bad)
        receipt = finish._model_finish_receipt(first, state=state)
        assert receipt["status"] == "success" and "claim_observations" not in receipt
        assert receipt["verification_observations"]["reason"] == reason
    legacy = finish._model_finish_receipt({**first, "artifact_identities": {}}, state=state)
    assert legacy["verification_observations"]["status"] == "unavailable"
    assert "claim_observations" not in legacy


def test_resume_of_prepared_legacy_manifest_does_not_retroactively_attach_new_claims(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    prepared = legacy_manifest(state)
    original_clean = prepared["artifacts"]["clean_results"]["content"]
    assert "claim_evidence" not in json.loads(original_clean).get("evaluation", {})

    class Interrupted(BaseException):
        pass

    def before_freeze(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(delivery_transaction, "_freeze", before_freeze)
        with pytest.raises(Interrupted):
            delivery_transaction.settle_delivery(state, led, prepared)
    receipt = _close(state, _methods(state.root / "build/never-read.json"))
    assert receipt["status"] == "success" and receipt["outcome"] == "failed", receipt
    assert "claim_observations" not in receipt
    assert not declared_measurements(state) and not declared_discharges(state)
    clean = state.read_artifact(receipt["artifact_ids"]["clean_results"])
    assert clean["content"] == original_clean


def test_unrelated_passing_command_cannot_count_as_a_measurement(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    seen = []

    async def check_runner(state, obligation):
        seen.append(obligation["command"])
        return {"exit_code": 0, "stdout_tail": "READY\n", "stderr_tail": "", "error": None}

    monkeypatch.setattr(finish, "_check_runner", check_runner)
    unrelated = {"kind": "check", "command": "echo READY", "expect_stdout_contains": "READY"}
    methods = [{"requirement": "Sample count", "commitment": "sample_count", "checks": [unrelated]}]
    receipt = _close(state, methods, outcome="partial")
    assert receipt["status"] == "success" and receipt["outcome"] == "partial", receipt
    assert seen == ["echo READY"]
    assert not declared_measurements(state)
    assert receipt["claim_observations"]["counts"] == {"unverified": 1}
    assert path.read_bytes() == DATA


def test_registered_old_source_can_be_inspected_without_claiming_a_new_measurement(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q")
    _git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
         "commit", "--allow-empty", "-qm", "Fixture")
    material, _ = place(project, "old_count.json", io.BytesIO(DATA), uploaded_by="fixture")
    state = _bound_state(tmp_path, project=project, existing_only=True)
    receipt = _close(state, _methods(material.absolute_path), outcome="partial")
    assert receipt["status"] == "success" and receipt["outcome"] == "partial", receipt
    clean = json.loads(state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"])
    checked = clean["evaluation"]["checks"]
    entry = next(row["evidence"] for row in checked if row["name"] == "task_verification_0")
    assert entry["object_kind"] == "existing_input_reference"
    assert entry["input_reference"]["role"] == "session_material"
    assert entry["content_verification"]["json_value"] == 42
    report = state.read_artifact(receipt["artifact_ids"]["experiment_log"])["content"]
    preview = _evidence_index(report)
    assert "没有工具操作或受管作业记录" in report and "部分交付" in report
    assert "已复现" not in report and "0/0" not in report
    assert "已有输入" in preview and "本轮产物" not in preview
    assert entry["identity_now"]["sha256"][:12] in preview
    assert not declared_measurements(state)
    records = ledger.open_ledger(state).records()
    assert not any(row["kind"] == "action_started" for row in records)
    assert material.absolute_path.read_bytes() == DATA


def test_finite_field_in_nonstandard_json_is_locatable_but_never_recorded_as_a_reading(tmp_path):
    state = _bound_state(tmp_path)
    path = _produce(state, ledger.open_ledger(state, write=True), "build/old_grid.json",
                    b'{"sample_count":42,"degenerate":Infinity}')
    receipt = _close(state, _methods(path), outcome="partial")
    assert receipt["status"] == "success", receipt
    content = state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"]
    evaluation = json.loads(content)["evaluation"]
    i = next(i for i, row in enumerate(evaluation["checks"]) if row["name"] == "task_verification_0")
    assert not evaluation["checks"][i]["passed"]
    preview = _evidence_index(state.read_artifact(receipt["artifact_ids"]["experiment_log"])["content"])
    assert "old_grid.json" in preview and "/sample_count" in preview and f"evaluation.checks[{i}]" in preview
    assert "未核实" in preview and "= 42" not in preview and not declared_measurements(state)


@pytest.mark.parametrize("diagnostic_count,expected_status", [(0, "conflicting"), (321, "observed_result")])
def test_matching_totals_do_not_hide_conflicting_group_counts(tmp_path, diagnostic_count, expected_status):
    state = _bound_state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    main = _produce(state, led, "build/main.json", b'{"total":773,"organized":321,"isolated":452}')
    diagnostic = _produce(
        state, led, "build/diagnostic.json",
        json.dumps({"total": 773, "organized": diagnostic_count, "isolated": 773 - diagnostic_count}).encode(),
    )
    methods = [
        {"requirement": "The two reported " + field + " counts agree.", "agree": True,
         "checks": [{"kind": "file", "path": str(path), "json_value": "/" + field}
                    for path in (main, diagnostic)]}
        for field in ("total", "organized")
    ]
    receipt = _close(state, methods, outcome="partial" if diagnostic_count == 0 else "success")
    assert receipt["status"] == "success", receipt
    clean = json.loads(state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"])
    total, organized = clean["evaluation"]["claim_evidence"]["items"]
    assert total["status"] == "observed_result"
    assert organized["status"] == expected_status
    assert [o["json_value"] for o in organized["observations"]] == [321, diagnostic_count]
    log = state.read_artifact(receipt["artifact_ids"]["experiment_log"])["content"]
    preview = _evidence_index(log)
    assert "items[1]" in preview and "main.json" in preview and "diagnostic.json" in preview
    assert "/organized` = 321" in preview and f"/organized` = {diagnostic_count}" in preview
    assert ("读数冲突" in preview) == (diagnostic_count == 0)
    assert json.loads(log.split("## Observed claim evidence\n\n", 1)[1]) == [total, organized]
    assert receipt["claim_observations"]["counts"]["observed_result"] == (1 if diagnostic_count == 0 else 2)


@pytest.mark.parametrize(
    "sample_count,has_fallback,outcome,status,not_passed",
    [(42, False, "partial", "missing_branch_evidence", 1),
     (83, True, "success", "observed_result", 0),
     (200, False, "success", "not_triggered", 0)],
)
def test_conditional_result_and_untriggered_missing_file_in_model_receipt(
        tmp_path, sample_count, has_fallback, outcome, status, not_passed):
    state = _bound_state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    path = _produce(state, led, "build/strict.json",
                    json.dumps({"sample_count": sample_count, "strict": 5}).encode())
    fallback = path.with_name("fallback.json")
    if has_fallback:
        _produce(state, led, "build/fallback.json", b'{"fallback":3}')
    methods = [{
        "requirement": "When fewer than 200 samples qualify, report both estimates.",
        "when": {"path": str(path), "json_value": "/sample_count", "below": 200},
        "checks": [
            {"kind": "file", "path": str(path), "json_value": "/strict"},
            {"kind": "file", "path": str(fallback), "json_value": "/fallback"},
        ],
    }]
    receipt = _close(state, methods, outcome=outcome)
    assert receipt["status"] == "success" and receipt["outcome"] == outcome, receipt
    assert receipt["verification_observations"]["not_passed"] == not_passed
    assert receipt["claim_observations"]["counts"] == {status: 1}
    preview = _evidence_index(state.read_artifact(receipt["artifact_ids"]["experiment_log"])["content"])
    assert "条件读数" in preview and f"/sample_count` = {sample_count}" in preview
    assert ("补做证据不足" in preview) == (sample_count == 42)
    assert ("未触发" in preview) == (sample_count == 200)
    assert ("/fallback` = 3" in preview) == has_fallback
    assert not declared_discharges(state)


def test_interrupted_freeze_recovers_the_same_claim_without_running_checks_again(tmp_path, monkeypatch):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    methods = _methods(path)

    class Interrupted(BaseException):
        pass

    def before_freeze(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(delivery_transaction, "_freeze", before_freeze)
        with pytest.raises(Interrupted):
            _close(state, methods)

    def evaluation_after_recovery(*args, **kwargs):
        pytest.fail("Prepared delivery was evaluated again")

    monkeypatch.setattr(finish, "evaluate", evaluation_after_recovery)
    receipt = _close(state, methods)
    assert receipt["status"] == "success", receipt
    assert declared_measurements(state)["sample_count"]["value"] == 42
    assert sum(row["kind"] == "finish" for row in ledger.open_ledger(state).records()) == 1
    assert path.read_bytes() == DATA
