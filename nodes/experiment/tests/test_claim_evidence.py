"""A model's description, a real file read, and a measured claim are different facts."""
from copy import deepcopy

import pytest

from core.ledger import sha256_text
from nodes.experiment.tools import claim_evidence


PROTOCOL = """# Protocol
## Research Questions
### Q1: Conditional experiment
```yaml
- metric: sample_count
  comparison: ">"
  threshold: 0
- statement: Report both outcomes if the second procedure is triggered.
```
"""


@pytest.fixture
def bound(monkeypatch):
    digest = sha256_text(PROTOCOL)
    contract = {"prereg_artifact_id": "pre_registration__protocol", "prereg_version": 1,
                "prereg_content_hash": digest}
    record = {"id": contract["prereg_artifact_id"], "version": 1,
              "content": PROTOCOL, "content_hash": digest, "metadata": {"frozen": True}}
    monkeypatch.setattr(claim_evidence.run_contract, "load_run_contract", lambda _: contract)
    monkeypatch.setattr(claim_evidence.run_contract, "load_bound_frozen_prereg", lambda _: record)
    return contract


def file_check(name, pointer="/sample_count", value=42, path="/run/result.json"):
    evidence = {"path": path, "identity_now": {"sha256": "a" * 64}, "producers": ["action-1"],
                "measurement_action": {"action_id": "action-1", "tool": "safe_execute_python"},
                "content_verification": {"passed": True, "json_pointer": pointer, "json_value": value}}
    return {"name": name, "passed": True, "evidence": evidence}


def entry(*names, commitment=None, trigger=None):
    result = {"requirement": "Check the assigned task", "check_names": list(names)}
    if commitment:
        result["commitment"] = commitment
    if trigger:
        result["condition"] = {"check_name": trigger, "below": 200}
    return result


def assess(entries, results, kinds=None):
    kinds = kinds or {}
    methods = [{"id": r["name"], "kind": kinds.get(r["name"], "file")} for r in results]
    return claim_evidence.summarize(None, {"requirements": entries, "checks": methods}, results)


def test_numeric_value_comes_from_matching_field_and_exact_binding(bound):
    observed = file_check("observed")
    result = assess([entry("observed", commitment="sample_count")], [observed])
    assert result["measured_metrics"]["sample_count"]["value"] == 42
    assert result["measured_metrics"]["sample_count"]["prereg_binding"]["content_hash"] == sha256_text(PROTOCOL)
    assert result["items"][0]["observations"][0]["producer"] == "action-1"
    assert result["unassessed_commitments"] == ["Q1#2"]
    bound["prereg_content_hash"] = "b" * 64
    assert not assess([entry("observed", commitment="sample_count")], [observed])["measured_metrics"]


@pytest.mark.parametrize("kind,pointer", [("check", "/sample_count"), ("file", "/unrelated"),
                                         ("file", "/estimated/sample_count")])
def test_unrelated_passing_check_cannot_complete_metric_or_fallback(bound, kind, pointer):
    result = assess([entry("same", commitment="sample_count"), entry("same", commitment="Q1#2")],
                    [file_check("same", pointer)], {"same": kind})
    assert result["measured_metrics"] == result["closure_discharges"] == {}


@pytest.mark.parametrize("source,expected", [
    ("existing_input_reference", "existing_input"), ("runtime_record_reference", "runtime_record"),
    ("unknown", "unattributed"), ("written_summary", "current_run_output"),
    ("different_action", "current_run_output"),
])
def test_file_read_does_not_prove_this_run_measured_it(bound, source, expected):
    row = file_check("read")
    evidence = row["evidence"]
    evidence["object_kind"] = source
    if source == "unknown":
        evidence["producers"] = []
    elif source == "written_summary":
        del evidence["measurement_action"]
    elif source == "different_action":
        evidence["measurement_action"]["action_id"] = "different"
    report = assess([entry("read", commitment="sample_count")], [row])
    assert report["items"][0]["observations"][0]["source"] == expected
    assert not report["measured_metrics"]


@pytest.mark.parametrize("n,branch,expected", [(42, True, "observed_result"),
                         (83, False, "missing_branch_evidence"), (200, False, "not_triggered")])
def test_condition_uses_read_trigger_and_separate_outputs(bound, n, branch, expected):
    trigger = file_check("size", value=n)
    strict = file_check("strict", "/strict/statistic", 1)
    fallback = file_check("fallback", "/fallback/statistic", 2)
    fallback["passed"] = branch
    report = assess([entry("size", "strict", "fallback", trigger="size", commitment="Q1#2")],
                    [trigger, strict, fallback])
    item, = report["items"]
    assert item["status"] == expected
    assert item["condition"]["observation"]["json_value"] == n
    assert not report["closure_discharges"]


def test_trigger_check_cannot_also_supply_the_branch_result():
    trigger = file_check("size")
    duplicate = deepcopy(trigger)
    duplicate["name"] = "spurious_result"
    report = assess([entry("spurious_result", trigger="size")], [trigger, duplicate])
    assert report["items"][0]["condition"]["basis"] == "model_interpretation_of_task"
    assert "unassessed_commitments" not in report
    assert report["items"][0]["status"] == "missing_branch_evidence"
    trigger["passed"] = False
    assert assess([entry("spurious_result", trigger="size")], [trigger, duplicate])["items"][0]["status"] == "trigger_unknown"


def test_measuring_the_same_result_twice_is_not_two_branch_outputs():
    strict = file_check("strict", "/strict/statistic", 1)
    duplicate = deepcopy(strict)
    duplicate["name"] = "second_table"
    report = assess([entry("strict", "second_table", trigger="size")], [file_check("size"), strict, duplicate])
    assert report["items"][0]["status"] == "missing_branch_evidence"


def test_conflicting_file_observations_in_separate_rows_are_not_silently_selected(bound):
    old = file_check("old", value=42)
    new = file_check("new", value=83)
    report = assess([entry("old", commitment="sample_count"), entry("new")], [old, new])
    assert report["items"][0]["status"] == "conflicting"
    assert not report["measured_metrics"]


def test_duplicate_commitments_preserve_both_rows_and_do_not_select_first_or_last(bound):
    report = assess([entry("first", commitment="sample_count"), entry("second", commitment="sample_count")],
                    [file_check("first"), file_check("second")])
    assert [r["status"] for r in report["items"]] == ["unverified", "unverified"]
    assert not report["measured_metrics"]


@pytest.mark.parametrize("diagnostic,expected", [(0, "conflicting"), (321, "observed_result")])
def test_same_total_cannot_hide_disagreeing_group_counts_across_outputs(bound, diagnostic, expected):
    canonical = file_check("table", value=321, path="/run/table.json")
    auxiliary = file_check("diagnostic", "/organized", diagnostic, path="/run/diag.json")
    agreement = {**entry("table", "diagnostic"), "agree": True}
    report = assess([entry("table", commitment="sample_count"), agreement], [canonical, auxiliary])
    assert report["items"][1]["status"] == expected
    assert bool(report["measured_metrics"]) == (diagnostic == 321)


def test_agreement_needs_different_fields_even_when_two_check_names_are_given():
    original = file_check("original", path="/run/result.json")
    alias = file_check("alias", path="/run/./result.json")
    result = assess([{**entry("original", "alias"), "agree": True}], [original, alias])
    assert result["items"][0]["status"] == "unverified"


def test_broken_optional_binding_does_not_block_partial_results(monkeypatch):
    def unavailable(state):
        raise OSError("unavailable fixture record")
    monkeypatch.setattr(claim_evidence.run_contract, "load_run_contract", unavailable)
    report = assess([entry("read", commitment="sample_count")], [file_check("read")])
    assert report["binding_issue"] == "OSError"
    assert report["items"][0]["status"] == "observed_result"
    assert not report["measured_metrics"]


def test_same_statement_id_cannot_certify_two_distinct_frozen_questions(bound, monkeypatch):
    text = PROTOCOL + '\n### Q2: Other analysis\n```yaml\n- id: "Q1#2"\n  statement: A different procedure.\n```\n'
    bound["prereg_content_hash"] = sha256_text(text)
    monkeypatch.setattr(claim_evidence.run_contract, "load_bound_frozen_prereg",
                        lambda _: {"id": bound["prereg_artifact_id"], "version": 1, "content": text})
    assert claim_evidence._bound_items(None)[0]["Q1#2"] == "ambiguous"


@pytest.mark.parametrize("case", ["proven", "missing_formal", "optional", "wrong_source", "different_command",
                                 "not_executed", "wrong_exit", "missing_marker", "duplicate",
                                 "exit_only", "old_branch_result"])
def test_statement_needs_exact_dispatch_procedure_and_result_fields(bound, case):
    key = "Q1#2"
    contract = {"id": key, "kind": "check", "required": True, "command": "validate-run",
                "expect_exit": 0, "expect_stdout_contains": "OK", "source": "node_inputs.required_outputs"}
    receipt = {"name": key, "passed": True, "source": contract["source"], "required": True,
               "evidence": {"executed": True, "exit_code": 0, "command": contract["command"],
                            "action_id": "procedure-action", "marker": "OK", "marker_found": True}}
    trigger = file_check("n")
    result = file_check("output", "/actual_branch", 3)
    inputs = {"requirements": [entry("output", trigger="n", commitment=key)],
              "checks": [{"id": n, "kind": "file"} for n in ("output", "n")]}
    frozen = [] if case == "missing_formal" else [contract]
    if case == "optional":
        contract.update(required=False, source="model_interpretation")
        receipt.update(required=False, source="model_interpretation")
    elif case == "wrong_source":
        receipt["source"] = "model_interpretation"
    elif case == "different_command":
        receipt["evidence"]["command"] = "another-check"
    elif case == "not_executed":
        receipt["evidence"]["executed"] = False
    elif case == "wrong_exit":
        receipt["evidence"]["exit_code"] = 1
    elif case == "missing_marker":
        receipt["evidence"]["marker_found"] = False
    elif case == "duplicate":
        frozen.append(contract.copy())
    elif case == "exit_only":
        result["evidence"].pop("content_verification")
    elif case == "old_branch_result":
        result["evidence"]["object_kind"] = "existing_input_reference"
    report = claim_evidence.summarize(None, inputs, [receipt, trigger, result], formal_obligations=frozen)
    if case == "proven":
        assert report["items"][0]["status"] == "discharged"
        assert report["closure_discharges"][key]["check_action"] == "procedure-action"
        assert report["closure_discharges"][key]["prereg_binding"]["version"] == 1
    else:
        assert report["closure_discharges"] == {}
