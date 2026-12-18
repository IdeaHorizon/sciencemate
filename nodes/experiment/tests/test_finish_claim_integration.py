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
    assert not declared_measurements(state)
    records = ledger.open_ledger(state).records()
    assert not any(row["kind"] == "action_started" for row in records)
    assert material.absolute_path.read_bytes() == DATA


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
