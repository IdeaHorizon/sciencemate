"""Optional method errors are local to their group and its evidence dependencies."""

import json

import pytest

from core.prereg_commitments import declared_measurements
from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
from nodes.experiment.tests.test_finish_claim_integration import (
    _bound_state, _close, _methods, _produce_result,
)
from nodes.experiment.tools import finish, ledger


def _field(path, pointer="/sample_count"):
    return {"kind": "file", "path": str(path), "json_value": pointer}


def _deliver(state, methods):
    receipt = _close(state, methods)
    assert receipt["status"] == "success", receipt
    artifacts = receipt["artifact_ids"]
    raw = json.loads(state.read_artifact(artifacts["raw_results"])["content"])
    assert raw["finish_request"]["verification"] == methods
    return json.loads(state.read_artifact(artifacts["clean_results"])["content"])["evaluation"]


@pytest.mark.parametrize("bad_index", [0, 1, 2])
def test_skip_whole_invalid_group_but_preserve_required_check_and_independent_metric(
        tmp_path, monkeypatch, bad_index):
    def formal_checks(state):
        return [{"id": "required_count", "kind": "file", "path": str(state.root / "build/count.json")}]

    state = _bound_state(tmp_path, formal_checks=formal_checks)
    path = _produce_result(state)
    commands = []

    async def runner(state, obligation):
        commands.append(obligation["command"])
        return {"exit_code": 0, "stdout_tail": "ok", "stderr_tail": "", "error": None}

    monkeypatch.setattr(finish, "_check_runner", runner)
    methods = _methods(path) + [{"requirement": "Independent probe",
                                 "checks": [{"kind": "check", "command": "echo valid"}]}]
    methods.insert(bad_index, {
        "requirement": "A malformed comparison about an unrelated field",
        "checks": [{"kind": "check", "command": "echo invalid"},
                   {**_field(path, "/unrelated"), "agree": True}],
    })
    evaluation = _deliver(state, methods)
    assert commands == ["echo valid"]
    assert declared_measurements(state)["sample_count"]["value"] == 42
    plan = evaluation["task_verification"]
    assert plan["submitted_groups"] == 3
    assert [s["index"] for s in plan["skipped_groups"]] == [bad_index]
    assert f"verification[{bad_index}].agree" in plan["issues"][0]
    actual = {check["name"]: check for check in evaluation["checks"]}
    assert actual["required_count"]["passed"] and actual["required_count"]["required"]
    assert len(plan["checks"]) == 2
    assert all(actual[method["id"]]["passed"] for method in plan["checks"])


@pytest.mark.parametrize("dependency", ["field", "commitment"])
def test_skipping_a_comparison_cannot_create_a_measurement(tmp_path, dependency):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    other = _produce(state, ledger.open_ledger(state, write=True), "build/other.json",
                     b'{"sample_count":99,"unrelated":10}')
    rejected = {"requirement": "Check agreement",
                "checks": [_field(path if dependency == "field" else other),
                           {**_field(other, "/unrelated"), "agree": True}]}
    if dependency == "commitment":
        rejected["commitment"] = "sample_count"
    methods = _methods(path) + [rejected, {"requirement": "Independent result",
                                         "checks": [_field(path, "/unrelated")]}]
    evaluation = _deliver(state, methods)
    assert not declared_measurements(state)
    claims = {item["requirement"]: item for item in evaluation["claim_evidence"]["items"]}
    assert claims[methods[0]["requirement"]]["status"] == "unverified"
    assert claims["Independent result"]["status"] == "observed_result"
    assert len(evaluation["task_verification"]["checks"]) == 2


@pytest.mark.parametrize("valid_comparison_first", [True, False])
def test_valid_conflict_survives_other_malformed_comparison_and_keeps_trigger_unknown(
        tmp_path, valid_comparison_first):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    other = _produce(state, ledger.open_ledger(state, write=True), "build/different.json",
                     b'{"sample_count":300}')
    valid = {"requirement": "Compare counts", "agree": True, "checks": [_field(path), _field(other)]}
    bad = {"requirement": "Misplaced flag", "checks": [{**_field(path), "agree": True}, _field(other)]}
    order = [valid, bad] if valid_comparison_first else [bad, valid]
    conditional = {"requirement": "Fallback", "when": {"path": str(other), "json_value": "/sample_count",
                                                       "below": 200},
                   "checks": [_field(path, "/unrelated")]}
    evaluation = _deliver(state, [*order, conditional, *_methods(path)])
    statuses = {item["requirement"]: item["status"] for item in evaluation["claim_evidence"]["items"]}
    assert statuses["Compare counts"] == "conflicting"
    assert statuses["Fallback"] == "trigger_unknown"
    assert not declared_measurements(state)


@pytest.mark.parametrize("threshold", [20, 200])
def test_skipped_comparison_alone_prevents_a_linked_trigger_from_deciding_either_way(tmp_path, threshold):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    alias = f"{path.parent}/./{path.name}"
    peer = _produce(state, ledger.open_ledger(state, write=True), "build/peer.json",
                    b'{"sample_count":42}')
    # Peer==count is observed. Count==unrelated is proposed incorrectly and never tested.
    # Consequently neither an observed disagreement nor a usable trigger is established.
    methods = [
        {"requirement": "Fallback", "when": {"path": str(peer), "json_value": "/sample_count",
                                             "below": threshold},
         "checks": [_field(path, "/unrelated")]},
        {"requirement": "Linked counts", "agree": True, "checks": [_field(peer), _field(path)]},
        {"requirement": "Skipped pair",
         "checks": [_field(alias), {**_field(path, "/unrelated"), "agree": True}]},
    ]
    evaluation = _deliver(state, methods)
    claims = {item["requirement"]: item for item in evaluation["claim_evidence"]["items"]}
    assert claims["Fallback"]["status"] == "trigger_unknown"
    assert not claims["Fallback"]["condition"]["disputed"]
    assert claims["Linked counts"]["status"] == "unverified"
    assert len(evaluation["task_verification"]["checks"]) == 4


@pytest.mark.parametrize("malformed", ["json_equals", "single_method", "same_metric"])
def test_skipped_dependencies_cannot_certify_another_method_or_decide_its_trigger(tmp_path, malformed):
    state = _bound_state(tmp_path)
    path = _produce_result(state)
    other = _produce(state, ledger.open_ledger(state, write=True), "build/other.json",
                     b'{"sample_count":300}')
    rejected = {"requirement": "Rejected comparison"}
    if malformed == "json_equals":
        rejected["checks"] = [{"kind": "file", "path": str(path),
                               "json_equals": {"/sample_count": 42}, "agree": True}, _field(other)]
    elif malformed == "single_method":
        rejected.update(agree=True, checks=_field(path))
    else:
        rejected.update(commitment="sample_count", checks=[_field(other), {"kind": "invalid"}])
    methods = [
        *_methods(path),
        {"requirement": "Fallback", "when": {"path": str(path), "json_value": "/sample_count",
                                             "below": 20},
         "checks": [_field(path, "/unrelated")]},
        rejected,
        {"requirement": "Independent result", "checks": [_field(path, "/unrelated")]},
    ]
    evaluation = _deliver(state, methods)
    assert not declared_measurements(state)
    claims = {item["requirement"]: item for item in evaluation["claim_evidence"]["items"]}
    assert claims[methods[0]["requirement"]]["status"] == "unverified"
    assert claims["Fallback"]["status"] == "trigger_unknown"
    assert not claims["Fallback"]["condition"]["disputed"]
    assert claims["Independent result"]["status"] == "observed_result"
