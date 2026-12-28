"""A model's description, a real file read, and a measured claim are different facts."""
from copy import deepcopy
from itertools import permutations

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


def test_readable_index_omits_absent_fields_and_does_not_invent_values():
    assert not claim_evidence.render_index(None)
    assert not claim_evidence.render_index({"items": []})
    checked = file_check("equal")
    checked["evidence"]["content_verification"] = {"passed": True, "matched_pointers": ["/status"]}
    result = assess([entry("equal")], [checked])
    text = "\n".join(claim_evidence.render_index(result))
    assert "/status" in text and "字段匹配" in text and "= 42" not in text
    assert "clean_results" in text and "evaluation.claim_evidence.items" in text


def test_index_locates_failed_requests_without_leaking_expected_values_or_counting_skipped_branches():
    checks = [{"name": "formal", "passed": True},
              {"name": "bad", "passed": False}, {"name": "skipped", "passed": False, "applicable": False}]
    methods = [{"id": "bad", "kind": "file", "path": "/run/one.json", "json_equals": {"/k": "SECRET"}},
               {"id": "skipped", "kind": "file", "path": "/run/two.json", "json_value": "/n"}]
    plan = {"checks": methods, "requirements": [entry("bad", "skipped")]}
    summary = claim_evidence.summarize(None, plan, checks)
    index = claim_evidence.render_index(summary, {"task_verification": plan, "checks": checks})
    text = "\n".join(index)
    assert "未核实" in text and "one.json" in text and "/k" in text and "evaluation.checks[1]" in text
    assert "two.json" not in text and "SECRET" not in text and not summary["items"][0]["observations"]


def test_index_bounds_untrusted_text_and_prioritizes_disputes_without_changing_indices():
    row = file_check("a", path="/run/bad`\n## Injected.json")
    other = file_check("b", value=0, path="/run/b.json")
    dispute = dict(entry("a", "b"), agree=True, requirement="x`\n## Injected\n" + "x" * 5000)
    result = assess([entry("a") for _ in range(95)] + [dispute], [row, other])
    before = deepcopy(result)
    text = "\n".join(claim_evidence.render_index(result))
    assert "items[95]" in text and "读数冲突" in text and "= 0" in text
    assert "\n## Injected" not in text and len(text) < 3000 and "省略" in text
    assert result == before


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


@pytest.mark.parametrize("order", [("table", "diag", "missing"), ("missing", "diag", "table")])
@pytest.mark.parametrize("value", [0, 321])
def test_missing_check_cannot_erase_a_dispute_or_decide_the_dependent_branch(bound, order, value):
    checks = [file_check("table", value=321), file_check("diag", "/count", value),
              {"name": "missing", "passed": False}, file_check("other", "/other", 42),
              file_check("result", "/result", 5)]
    rows = [entry("result", trigger="table"), entry("result", trigger="other"),
            entry("table", commitment="sample_count"), {**entry(*order), "agree": True}]
    result = assess(rows, checks)
    assert [item["status"] for item in result["items"]] == (
        ["trigger_unknown", "observed_result", "conflicting", "conflicting"] if value == 0 else
        ["not_triggered", "observed_result", "measured", "unverified"])
    assert result["items"][-1]["missing_checks"] == ["missing"]
    assert bool(result["measured_metrics"]) == (value == 321)


def test_inactive_comparison_cannot_dispute_the_canonical_measurement(bound):
    comparison = {**entry("result", "other", trigger="gate"), "agree": True}
    result = assess([comparison, entry("result", commitment="sample_count")],
                    [file_check("gate", "/gate", 200), file_check("result"), file_check("other", "/other", 0)])
    assert result["items"][0]["status"] == "not_triggered"
    assert result["measured_metrics"]["sample_count"]["value"] == 42


@pytest.mark.parametrize("trigger", ["a", "b"])
def test_dispute_precedes_missing_fields_and_condition_regardless_of_order(bound, trigger):
    # Compare valid zero with a nonzero reading, another vote and a missing field.
    rows = [file_check("a", value=321), file_check("b", "/value", 0, "/run/other.json"),
            file_check("vote", "/count", 321, "/run/third.json"),
            {"name": "absent", "passed": False}, {"name": "fallback", "passed": False}]
    metric = entry("a", commitment="sample_count")
    branch = entry("fallback", trigger=trigger)
    for order in permutations(("a", "b", "vote", "absent")):
        cross = dict(entry(*order), agree=True)
        for requirements in permutations((cross, metric, branch)):
            result = assess(requirements, rows)
            expected = {id(metric): "conflicting", id(cross): "conflicting", id(branch): "trigger_unknown"}
            assert [i["status"] for i in result["items"]] == [expected[id(r)] for r in requirements]
            assert not result["measured_metrics"]
            assert not result["closure_discharges"]


@pytest.mark.parametrize("trigger", ["a", "b"])
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_conflicting_trigger_does_not_select_a_branch_or_discharge_it(bound, trigger, order):
    key = "Q1#2"
    formal = {"id": key, "kind": "check", "required": True, "command": "verify",
              "source": "node_inputs.required_outputs"}
    receipt = {"name": key, "passed": True, "required": True, "source": formal["source"],
               "evidence": {"action_id": "checked", "executed": True, "exit_code": 0, "command": "verify"}}
    rows = [file_check("a", "/coverage", 333), file_check("b", "/coverage", 91, "/other.json"),
            file_check("branch", "/estimate", -2), file_check("independent", value=0)]
    entries = [entry("branch", commitment=key, trigger=trigger), dict(entry(*order), agree=True),
               entry("independent", commitment="sample_count")]
    plan = {"requirements": entries, "checks": [{"id": r["name"], "kind": "file"} for r in rows]}
    result = claim_evidence.summarize(None, plan, [receipt, *rows], [formal])
    assert [i["status"] for i in result["items"]] == ["trigger_unknown", "conflicting", "measured"]
    assert not result["closure_discharges"]
    assert result["measured_metrics"]["sample_count"]["value"] == 0


@pytest.mark.parametrize("source", ["missing", "unknown_producer", "runtime_record_reference"])
def test_missing_or_untrusted_value_does_not_create_a_dispute(bound, source):
    missing = file_check("missing", "/value", 321, "/old.json")
    missing["evidence"].update(object_kind=source, producers=[])
    missing["passed"] = source != "missing"
    rows = [file_check("valid", value=0), missing, file_check("alt", "/actual", -2)]
    report = assess([entry("valid", commitment="sample_count"), dict(entry("valid", "missing"), agree=True),
                     entry("alt", trigger="valid")], rows)
    assert [i["status"] for i in report["items"]] == ["measured", "unverified", "observed_result"]
    assert report["measured_metrics"]["sample_count"]["value"] == 0


@pytest.mark.parametrize("active", [True, False])
def test_conditional_agreement_only_compares_applicable_results(bound, active):
    rows = [file_check("trigger", "/n", 199 if active else 200), file_check("a", value=0),
            file_check("b", "/value", -0.01, "/other.json"), file_check("alt", "/estimate", 2)]
    cross = dict(entry("a", "b", trigger="trigger"), agree=True)
    result = assess([entry("alt", trigger="a"), entry("a", commitment="sample_count"), cross], rows)
    expected = (["trigger_unknown", "conflicting", "conflicting"] if active
                else ["observed_result", "measured", "not_triggered"])
    assert [i["status"] for i in result["items"]] == expected


def test_disputed_metric_cannot_drive_a_condition_even_without_an_explicit_agree(bound):
    rows = [file_check("a", value=321), file_check("b", value=0, path="/other.json"),
            file_check("alt", "/estimate")]
    report = assess([entry("a", "b", commitment="sample_count"), entry("alt", trigger="a")], rows)
    assert [i["status"] for i in report["items"]] == ["conflicting", "trigger_unknown"]


def test_separate_incompatible_measurements_of_one_metric_cannot_drive_a_condition(bound):
    rows = [file_check("a", value=321), file_check("b", value=0, path="/other.json"),
            file_check("alt", "/estimate")]
    entries = [entry("a", commitment="sample_count"), entry("b", commitment="sample_count"),
               entry("alt", trigger="a")]
    report = assess(entries, rows)
    assert not report["measured_metrics"]
    assert report["items"][2]["status"] == "trigger_unknown"


def test_other_matches_on_the_same_check_do_not_turn_trigger_into_branch_measurement(bound):
    mixed = file_check("size_plus_note")
    mixed["evidence"]["content_verification"]["matched_pointers"] = ["/note"]
    report = assess([entry("size_plus_note", commitment="sample_count", trigger="n")],
                    [file_check("n"), mixed])
    assert not report["measured_metrics"]


def test_same_field_names_with_no_shared_commitment_or_agreement_are_not_compared(bound):
    report = assess([entry("a", commitment="sample_count"), entry("b"), entry("alt", trigger="a")],
                    [file_check("a", value=321), file_check("b", value=0, path="/other.json"),
                     file_check("alt", "/estimate")])
    assert [i["status"] for i in report["items"]] == ["measured", "observed_result", "not_triggered"]
    assert report["measured_metrics"]["sample_count"]["value"] == 321


def test_json_equals_check_cannot_certify_a_disputed_pointer(bound):
    row = file_check("equals")
    row["evidence"]["content_verification"] = {"passed": True, "matched_pointers": ["/v"]}
    rows = [row, file_check("a", "/v", 4), file_check("b", "/v", 5, "/other.json")]
    result = assess([entry("equals"), dict(entry("a", "b"), agree=True)], rows)
    assert [i["status"] for i in result["items"]] == ["conflicting", "conflicting"]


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
