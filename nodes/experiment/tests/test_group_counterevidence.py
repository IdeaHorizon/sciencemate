"""Keep independent reads without admitting an invalid verification group."""
import json

import pytest

from nodes.experiment.tools import task_verification as tv


@pytest.mark.parametrize("control", ["agree", "when", "commitment"])
@pytest.mark.parametrize("misplaced", [True, False])
def test_bad_dependency_is_never_split_into_readable_fragments(monkeypatch, control, misplaced):
    monkeypatch.setattr(tv.obligations, "task_source", lambda _: "Check the file.")
    monkeypatch.setattr(tv.obligations, "frozen", lambda _: [])
    value = {"kind": "file", "path": "data.json", "json_value": "/n"}
    invalid = {"kind": "check", "command": "false", "timeout_s": 0}
    group = {"requirement": "Compare related fields", "checks": [value, invalid]}
    (invalid if misplaced else group)[control] = True
    independent = {"requirement": "Read a separate result", "checks": [{**value, "json_value": "/ok"}]}
    plan = tv.prepare(None, [group, independent], keep_observations=True)
    assert [c["json_value"] for c in plan["checks"]] == ["/ok"]
    assert [e["requirement"] for e in plan["requirements"]] == ["Read a separate result"]
    assert plan["submitted_groups"] == 2
    assert plan["skipped_groups"][0]["index"] == 0


@pytest.mark.parametrize("purpose,outcome", [("support", "partial"), ("observe", "success")])
def test_readable_counterevidence_neither_admits_the_group_nor_runs_its_commands(tmp_path, purpose, outcome):
    from nodes.experiment.tests.test_acceptance_scope import _deliver, _fixture

    state, target = _fixture(tmp_path, "Inspect the count.")
    receipt = _deliver(state, target, {**target, "json_equals": {"/count": 10}},
                       {"kind": "check", "command": "false"}, {"kind": "invalid"}, purpose=purpose)
    assert receipt["outcome"] == outcome
    observations = receipt["verification_observations"]
    assert observations["submitted_groups"] == observations["skipped_groups"] == 1
    assert observations["accepted_groups"] == 0
    assert observations["executed_checks"] == 1
    scope = receipt["evidence_scope"]
    assert scope["content_reads"] == 1 and scope["checks_executed"] == 0
    log = state.read_artifact(receipt["artifact_ids"]["experiment_log"])["content"]
    assert "跳过的组不计为通过" in log and "反证仍保留" in log
    assert scope["concerns"] == [{"reason": "field_mismatch", "limits_claim": purpose == "support",
                                  "skipped_group_index": 0}]
    clean = json.loads(state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"])
    assert not clean["evaluation"]["claim_evidence"]["items"]


def test_skipped_group_cannot_clear_previous_mismatch(tmp_path):
    from nodes.experiment.tests.test_acceptance_scope import _deliver, _fixture

    state, target = _fixture(tmp_path, "Check the count.")
    assert _deliver(state, target, {**target, "json_equals": {"/count": 10}})["outcome"] == "partial"
    corrected = {**target, "json_equals": {"/count": 3}}
    incomplete = _deliver(state, target, corrected, {"kind": "invalid"})
    assert incomplete["outcome"] == "partial"
    assert incomplete["evidence_scope"]["concerns"][0]["reason"] == "prior_field_mismatch"
    assert _deliver(state, target, corrected)["outcome"] == "success"


def test_read_kept_only_as_counterevidence_is_still_a_content_read(tmp_path):
    from nodes.experiment.tests.test_acceptance_scope import _deliver, _fixture

    state, target = _fixture(tmp_path, "Inspect the supplied numbers.")
    receipt = _deliver(state, target, {**target, "json_equals": {"/missing": 1}, "json_value": "/count"})
    assert receipt["evidence_scope"]["content_reads"] == 1
    assert receipt["verification_observations"]["not_passed"] == 1
    assert receipt["claim_observations"]["counts"] == {"unverified": 1}
    assert all("没有核对内容字段" not in text for text in receipt["sealed_limitations"])


def _table(state, filename, value):
    from nodes.experiment.tests.test_060_finish_predicate_and_closure import _produce
    from nodes.experiment.tools import ledger

    path = _produce(state, ledger.open_ledger(state, write=True), f"build/{filename}.json",
                    json.dumps({"count": value, "other": 3}).encode())
    return {"kind": "file", "path": str(path), "json_value": "/count"}


def _close_tables(state, tables, *methods):
    from nodes.experiment.tests.test_060_natural_task_verification import _run
    from nodes.experiment.tools import finish

    receipt = _run(finish._finish_for_model(
        state, outcome="success", summary="Tables", deliverables=[{"path": t["path"]} for t in tables],
        verification=list(methods)))
    assert receipt["status"] == "success", receipt
    return receipt


def _compare(*tables, purpose="support"):
    return {"requirement": "Compare totals", "agree": True, "purpose": purpose, "checks": list(tables)}


@pytest.mark.parametrize("revision", ["omit", "single", "observe", "different_field", "unrelated_pair"])
def test_verified_disagreement_survives_incomplete_revisions(tmp_path, revision):
    from nodes.experiment.tests.test_060_natural_task_verification import _state

    state = _state(tmp_path, task="Verify the totals agree.")
    a, b, c = [_table(state, key, value) for key, value in (("a", 3), ("b", 4), ("c", 3))]
    first = _close_tables(state, [a, b, c], _compare(a, b))
    assert first["outcome"] == "partial"
    later = {
        "omit": [],
        "single": [{"requirement": "Read one total", "checks": [a]}],
        "observe": [_compare(b, a, purpose="observe")],
        "different_field": [_compare(a, {**b, "json_value": "/other"})],
        "unrelated_pair": [_compare(a, c)],
    }[revision]
    second = _close_tables(state, [a, b, c], *later)
    assert second["outcome"] == "partial"
    assert second["evidence_scope"]["claims_unconfirmed"] == 1
    assert _close_tables(state, [a, b, c], *later)["reused_manifest"]
    assert _close_tables(state, [a, b, c])["outcome"] == "partial"


def test_unrelated_new_conflict_does_not_hide_a_retained_disagreement(tmp_path):
    from nodes.experiment.tests.test_060_natural_task_verification import _state

    state = _state(tmp_path, task="Verify both pairs of totals.")
    a, b, c, d = [_table(state, key, value) for key, value in zip("abcd", (3, 4, 3, 4))]
    tables = [a, b, c, d]
    assert _close_tables(state, tables, _compare(a, b))["outcome"] == "partial"
    second = _close_tables(state, tables, _compare(c, d))
    assert second["outcome"] == "partial"
    scope = second["evidence_scope"]
    assert scope["claims_unconfirmed"] == 2
    assert {row["reason"] for row in scope["concerns"]} == {"conflicting", "prior_field_mismatch"}


def test_correction_needs_matching_evidence_for_the_new_generation(tmp_path):
    from nodes.experiment.tests.test_060_natural_task_verification import _state

    state = _state(tmp_path, task="Verify the totals agree.")
    a, b = _table(state, "a", 3), _table(state, "b", 4)
    assert _close_tables(state, [a, b], _compare(a, b))["outcome"] == "partial"
    b = _table(state, "b", 3)
    assert _close_tables(state, [a, b])["outcome"] == "partial"
    assert _close_tables(state, [a, b], _compare(b, a))["outcome"] == "success"
    assert _close_tables(state, [a, b])["outcome"] == "success"


def test_unrelated_delivery_is_independent_but_does_not_clear_the_dispute(tmp_path):
    from nodes.experiment.tests.test_060_natural_task_verification import _state

    state = _state(tmp_path, task="Compare the tables. Also report an independent result.")
    a, b, c = [_table(state, key, value) for key, value in (("a", 3), ("b", 4), ("c", 3))]
    assert _close_tables(state, [a, b], _compare(a, b))["outcome"] == "partial"
    assert _close_tables(state, [c])["outcome"] == "success"
    assert _close_tables(state, [a, b])["outcome"] == "partial"


@pytest.mark.parametrize("changed", ["sha256", "producers"])
def test_shared_filenames_do_not_imply_same_generation(changed):
    refs = [{"path": key, "field": "/n", "sha256": key, "producers": [key]} for key in ("a", "b")]
    old = {"agreement": refs}
    previous = {"delivery": {"delivery_id": "first"}, "evaluation": {"evidence_scope": {"field_disputes": [old]}}}
    rows = [{"name": ref["path"], "assessment_kind": "delivery_object", "passed": True,
             "evidence": {"path": ref["path"], "producers": ref["producers"],
                          "identity_now": {"sha256": ref["sha256"]}}} for ref in refs]
    for row in rows:
        if changed == "sha256":
            row["evidence"]["identity_now"]["sha256"] = "new"
        else:
            row["evidence"]["producers"] = ["new"]
    scope = tv.evidence_scope({"requirements": []}, rows, None, previous)
    assert scope["claims_unconfirmed"] == 0
    assert scope["field_disputes"] == [old]


@pytest.mark.parametrize("redeclare", [False, True])
def test_prior_disagreement_also_limits_core_measurement_and_conditional_decisions(tmp_path, redeclare):
    from core.prereg_commitments import declared_measurements
    from nodes.experiment.tests.test_finish_claim_integration import (
        _bound_state, _methods, _produce, _produce_result,
    )
    from nodes.experiment.tools import ledger

    state = _bound_state(tmp_path)
    path = _produce_result(state)

    def peer(count):
        return _produce(state, ledger.open_ledger(state, write=True), "build/peer.json",
                        json.dumps({"sample_count": count}).encode())

    metric, = _methods(path)
    first, = metric["checks"]
    second = {**first, "path": str(peer(321))}
    independent = {**first, "json_value": "/unrelated"}
    tables = [first, second]
    compare = _compare(*tables)
    methods = [metric, {"requirement": "Independent", "checks": [independent]}]
    for threshold in (20, 200):
        methods.append({"requirement": f"Gate {threshold}", "checks": [independent],
                        "when": {"path": str(path), "json_value": "/sample_count", "below": threshold}})

    def revise(version, files, *groups):
        receipt = _close_tables(state, files, *groups)
        assert receipt["revision"] == version
        clean = json.loads(state.read_artifact(receipt["artifact_ids"]["clean_results"])["content"])
        claims = clean["evaluation"]["claim_evidence"]
        statuses = {row["requirement"]: row["status"] for row in claims["items"]}
        assert statuses["Independent"] == "observed_result"
        if version < 5:
            assert receipt["outcome"] == "partial"
            assert not declared_measurements(state) and not claims["measured_metrics"]
            assert statuses[metric["requirement"]] in {"conflicting", "unverified"}
            assert statuses["Gate 20"] == statuses["Gate 200"] == "trigger_unknown"
        return receipt, statuses

    revise(1, tables, compare, *methods)
    revise(2, tables, *methods)
    revise(3, [first], *methods)
    revise(4, [], *methods)
    peer(42)
    receipt, statuses = revise(5, tables if redeclare else [], compare, *methods)
    assert receipt["outcome"] == "success"
    assert declared_measurements(state)["sample_count"]["value"] == 42
    assert statuses["Gate 20"] == "not_triggered"
    assert statuses["Gate 200"] == "observed_result"
