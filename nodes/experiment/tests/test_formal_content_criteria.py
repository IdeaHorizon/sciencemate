"""A formal JSON condition belongs to the original output, independent of model checks."""
import json

import pytest

from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_060_natural_task_verification import _run, _state
from nodes.experiment.tools import finish, ledger, obligations


def _start(tmp_path, *criteria):
    def outputs(state):
        target = {"kind": "file", "path": str(state.root / "build/results.json")}
        return [{"id": f"result_{i}", **({} if "kind" in fields else target), **fields}
                for i, fields in enumerate(criteria)]

    state = _state(tmp_path, task="Produce the requested results.", formal_required=outputs)
    return state, ledger.open_ledger(state, write=True)


def _close(state, outcome="success", verification=None):
    return _run(finish._finish(state, outcome=outcome, summary="Results", verification=verification))


def _observe(path, assertions):
    return [{"requirement": "Inspect count", "checks": [
        {"kind": "file", "path": str(path), "json_equals": assertions}]}]


@pytest.mark.parametrize("data", [b'{"count":3}', b'{"count":true}', b'{}', b'not JSON'])
def test_existing_file_does_not_satisfy_a_failed_or_unreadable_condition(tmp_path, data):
    state, led = _start(tmp_path, {"json_equals": {"/count": 1}})
    _produce(state, led, "build/results.json", data)
    result = _close(state)
    assert result["status"] == "success_unsupported"
    assert result["required_satisfied"] == "0/1"
    gap, = result["gaps"]
    assert gap["obligation"] == "result_0" and gap["gap"] == "content_unverified"
    assert not gap["evidence"]["content_verification"]["passed"]


def test_correct_content_survives_replay_and_changed_content_invalidates_success(tmp_path):
    criterion = {"json_equals": {"/phase": "gas"}, "json_value": "/count"}
    state, led = _start(tmp_path, criterion)
    _produce(state, led, "build/results.json", b'{"count":3,"phase":"gas"}')
    result = _close(state)
    assert result["outcome"] == "success" and result["required_satisfied"] == "1/1"
    raw = json.loads(state.read_artifact(result["artifact_ids"]["raw_results"])["content"])
    clean = json.loads(state.read_artifact(result["artifact_ids"]["clean_results"])["content"])
    row, = raw["obligations"]
    assert row["source"] == "node_inputs.required_outputs"
    assert row["json_equals"] == criterion["json_equals"] and row["json_value"] == "/count"
    check, = [c for c in clean["evaluation"]["checks"] if c["name"] == row["id"]]
    assert check["required"] and check["source"] == row["source"]
    observation = check["evidence"]["content_verification"]
    assert observation["json_value"] == 3 and observation["matched_pointers"] == ["/phase"]
    assert _close(state)["reused_manifest"]
    assert sum(r["kind"] == "action_started" for r in led.records()) == 1
    _produce(state, led, "build/results.json", b'{"count":3,"phase":"ice"}')
    changed = _close(state)
    assert changed["status"] == "success_unsupported"
    assert changed["gaps"][0]["evidence"]["content_verification"]["failed_pointers"] == ["/phase"]


@pytest.mark.parametrize("snapshot_available", [True, False])
def test_formal_and_model_comparisons_keep_separate_results(tmp_path, monkeypatch, snapshot_available):
    if not snapshot_available:
        def unavailable(state):
            raise OSError("snapshot unavailable")

        monkeypatch.setattr(obligations, "freeze", unavailable)
    state, led = _start(tmp_path, {"json_equals": {"/count": 10}}, {"json_value": "/count"})
    assert obligations.obligations_path(state).exists() == snapshot_available
    path = _produce(state, led, "build/results.json", b'{"count":3}')
    original = obligations.frozen(state)
    state.hook_state["node_inputs"]["required_outputs"][0]["json_equals"]["/count"] = 3
    method = _observe(path, {"/count": 3})
    result = _close(state, verification=method)
    assert result["status"] == "success_unsupported" and result["required_satisfied"] == "1/2"
    assert result["gaps"][0]["obligation"] == "result_0"
    partial = _close(state, "partial", method)
    assert partial["outcome"] == "partial"
    clean = json.loads(state.read_artifact(partial["artifact_ids"]["clean_results"])["content"])
    checks = [row for row in clean["evaluation"]["checks"] if "content_verification" in row["evidence"]]
    assert [(r["source"], r["required"], r["passed"]) for r in checks] == [
        ("node_inputs.required_outputs", True, False),
        ("node_inputs.required_outputs", True, True),
        ("model_interpretation", False, True),
    ]
    assert _close(state, "partial", method)["reused_manifest"]
    assert _close(state)["status"] == "success_unsupported"
    assert obligations.frozen(state) == original


def test_a_passing_command_cannot_hide_invalid_numeric_content(tmp_path, monkeypatch):
    state, led = _start(tmp_path, {"json_value": "/count"}, {"kind": "check", "command": "smoke"})
    _produce(state, led, "build/results.json", b'{"count":"3"}')

    async def run(state, method):
        return {"exit_code": 0, "stdout_tail": "ok", "stderr_tail": ""}

    monkeypatch.setattr(finish, "_check_runner", run)
    result = _close(state)
    assert result["status"] == "success_unsupported" and result["required_satisfied"] == "1/2"
    gap, = result["gaps"]
    assert gap["obligation"] == "result_0"
    assert "finite number" in gap["evidence"]["content_verification"]["reason"]
    assert sum(r.get("tool") == "finish.check" for r in led.records()) == 1


@pytest.mark.parametrize("invalid", [
    {"json_equals": {}}, {"json_equals": {"count": 3}}, {"json_value": 3},
    {"json_equals": {"/count": 3}, "json_value": "/bad~pointer"},
])
def test_bad_formal_selector_keeps_other_results_and_allows_partial_delivery(tmp_path, invalid):
    state, led = _start(tmp_path, invalid, {"json_equals": {"/count": 3}})
    _produce(state, led, "build/results.json", b'{"count":3}')
    result = _close(state)
    assert result["status"] == "success_unsupported" and result["required_satisfied"] == "1/2"
    gap, = result["gaps"]
    assert gap["obligation"] == "result_0" and gap["gap"] == "content_unverified"
    assert "JSON Pointer" in gap["evidence"]["content_verification"]["reason"]
    assert _close(state, "partial")["outcome"] == "partial"
    assert _close(state, "partial")["reused_manifest"]


def test_a_matching_input_observation_does_not_prove_output_provenance(tmp_path):
    state, led = _start(tmp_path, {"json_equals": {"/count": 3}})
    path = state.root / "build/results.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"count":3}')
    state.hook_state["path_roles"] = {
        "source_baseline_root": {"path": str(path.parent), "writable": False}}
    evaluation = _run(finish.evaluate(state, led, verification=_observe(path, {"/count": 3})))
    formal, optional = [c for c in evaluation["checks"] if "content_verification" in c["evidence"]]
    assert optional["passed"] and optional["evidence"]["object_kind"] == "existing_input_reference"
    assert not formal["passed"] and formal["evidence"]["content_verification"]["reason"] == "unattributed"
    assert not evaluation["success_supported"]


@pytest.mark.parametrize("extra,expected,reason", [
    ({}, "success", "method_expectation_conflict"),
    ({"/phase": "gas"}, "partial", "field_mismatch"),
])
def test_satisfied_formal_condition_only_resolves_a_mistake_on_the_same_field(tmp_path, extra, expected, reason):
    state, led = _start(tmp_path, {"json_equals": {"/count": 3}})
    path = _produce(state, led, "build/results.json", b'{"count":3,"phase":"ice"}')
    result = _close(state, verification=_observe(path, {"/count": 10, **extra}))
    assert result["outcome"] == expected and result["required_satisfied"] == "1/1"
    clean = json.loads(state.read_artifact(result["artifact_ids"]["clean_results"])["content"])
    assert clean["evaluation"]["evidence_scope"]["concerns"][0]["reason"] == reason
    checks = [row for row in clean["evaluation"]["checks"] if "content_verification" in row["evidence"]]
    assert [(c["required"], c["passed"]) for c in checks] == [(True, True), (False, False)]
