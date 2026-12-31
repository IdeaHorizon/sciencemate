"""Complete scientific opinions survive invalid optional annotations.

Temporary real State/dispatcher/typed records; no model or scientific-quality claim.
"""
import asyncio
import copy
import hashlib
import json

import pytest

from core.tool_registry import execute
from nodes._reviewer.tools.submit_review import _recover_submission
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_rebuttable_review import _context, _reviewer, _scope, _subject


def _task(author, subject):
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    reviewer.hook_state["_current_tool_call_id_being_executed"] = "raw-observation-call"
    return reviewer


def test_production_shaped_fifteen_claims_and_two_unbound_prior_items_save_once_unchanged(tmp_path):
    author = _bound_author(tmp_path)
    old = author.project_worktree / "paper" / "old-unverified-report.json"
    old.write_text('{"concerns":[{"id":"C1"},{"id":"C2"}]}')
    context = {"selection": "unverified_inherited_report", "prior_critique": None,
        "prior_concerns": [], "required_concern_ids": [],
        "unverified_previous_review": {"claimed_critique_id": "external-old-report"},
        "unverified_inherited_report_snapshot": {"path": str(old), "sha256": hashlib.sha256(old.read_bytes()).hexdigest()}}
    targets = [{"target_id": f"actual-target-{i}", "sha256": f"{i:064x}"} for i in range(15)]
    subject = _subject(author, "observed_review_shape", context=context, targets=targets)
    reviewer = _task(author, subject)
    reviewer._tool_dispatches = {"raw-observation-call": "original-host-observation-dispatch"}
    source = author.project_worktree / "sources" / "fixture-evidence.txt"
    source.write_text("Actual local fixture bytes; no scientific truth claim.\n")
    review = {"summary": "A complete independent opinion retained verbatim, including its scientific reasoning.",
        "verdict": "approve_with_revisions", "recommended_action": {"action": "revise"},
        "claim_checks": [{"target_id": row["target_id"], "status": "supported", "rationale": "Actual fixture check.",
                          "references": [{"path": str(source), "location": "line 1"}]} for row in targets],
        "revision_assessments": [{"prior_concern_id": name, "disposition": disposition,
            "rationale": "Original requested rationale must survive as unverified.",
            "references": [{"path": "/unreadable-foreign-evidence", "location": "claimed location"}]}
            for name, disposition in [("C1", "resolved"), ("C2", "withdrawn")]]}
    original = copy.deepcopy(review)
    result = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(record["content"])
    assert review == original and native["summary"] == review["summary"]
    assert len(native["final_claim_checks"]) == 15 and not native["final_claim_coverage"]["unchecked"]
    assert native["revision_review"]["assessments"] == []
    assert native["revision_review"]["incomplete"] and record["metadata"]["review_incomplete"]
    assert [row["requested_observation"] for row in native["unbound_observations"]] == review["revision_assessments"]
    assert all(row["status"] == "unverified" for row in native["unbound_observations"])
    assert "per_dimension_scores" not in native
    assert record["metadata"]["unbound_observations"] == native["unbound_observations"]
    recovered = asyncio.run(_recover_submission({"review": original}, state=reviewer, tool_call_id="raw-observation-call"))
    assert recovered["result"]["artifact_id"] == result["artifact_id"]
    without_unknown = {**review, "revision_assessments": []}
    assert asyncio.run(_recover_submission({"review": without_unknown}, state=reviewer, tool_call_id="raw-observation-call")) is None
    assert len(reviewer.artifact_versions(result["artifact_id"])) == 1


@pytest.mark.parametrize("field,value", [
    ("claim_checks", [{"target_id": "unknown", "status": "supported", "rationale": "Unbound target"}]),
    ("claim_checks", [{"target_id": "known", "status": "not-a-valid-status", "rationale": "Original invalid enum"}]),
    ("revision_assessments", [{"prior_concern_id": "foreign.C1", "disposition": 42, "rationale": "Original invalid type"}]),
    ("revision_assessments", "Original non-list observation"),
])
def test_optional_schema_errors_cross_the_real_dispatcher_and_remain_untrusted(tmp_path, field, value):
    author = _bound_author(tmp_path)
    subject = _subject(author, "optional_shape", targets=[{"target_id": "known", "sha256": "a" * 64}])
    reviewer = _task(author, subject)
    review = {"summary": "The actual opinion is complete even though an optional annotation is invalid.", field: value}
    result = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    assert result["status"] == "success", result
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert native["summary"] == review["summary"]
    assert not native["final_claim_checks"] and not native["revision_review"]["assessments"]
    observation = native["unbound_observations"][0]
    assert observation["requested_observation"] == (value[0] if isinstance(value, list) else value)
    assert observation["status"] == "unverified" and observation["reason"]


def test_only_valid_local_resolution_closes_one_concern_while_other_major_carries_forward(tmp_path):
    author = _bound_author(tmp_path)
    prior_subject = _subject(author, "two_major_subject", scope=_scope(author))
    prior_reviewer = _task(author, prior_subject)
    prior = asyncio.run(execute("submit_scientific_review", prior_reviewer, review={
        "summary": "Two genuine fixture major concerns remain open.", "verdict": "major_concerns",
        "concerns": [{"severity": "major", "title": name, "description": name} for name in ("Denominator", "Independent population")]}))
    prior_id = prior["artifact_id"]
    prior_bytes = author.find_artifact_path(prior_id).read_bytes()
    subject = _subject(author, "mixed_observations", scope=_scope(author), context=_context(author, prior_id))
    reviewer = _task(author, subject)
    source = author.project_worktree / "sources" / "population.txt"
    source.write_text("An explicitly measured fixture population.\n")
    review = {"summary": "Only the first native issue was reassessed; the second major remains open.",
        "verdict": "approve", "recommended_action": {"action": "proceed"},
        "revision_assessments": [
            {"prior_concern_id": "C1", "disposition": "resolved", "rationale": "The local source supplies the denominator.",
             "references": [{"path": str(source), "location": "line 1"}]},
            {"prior_concern_id": "foreign-review/C2", "disposition": "resolved", "rationale": "Cannot close native C2 by a different identifier."}]}
    result = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    assert result["status"] == "success", result
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert [(r["prior_concern_id"], r["disposition"]) for r in native["revision_review"]["assessments"]] == [("C1", "resolved")]
    assert native["revision_review"]["missing_required"] == ["C2"]
    assert native["concerns"][0]["severity"] == "major"
    assert native["concerns"][0]["revision_disposition"] == "unverified"
    assert native["unbound_observations"][0]["requested_observation"] == review["revision_assessments"][1]
    next_context = _context(author, result["artifact_id"])
    assert len(next_context["required_concern_ids"]) == 1
    assert next_context["prior_concerns"][0]["revision_origin"]["prior_concern_id"] == "C2"
    assert author.find_artifact_path(prior_id).read_bytes() == prior_bytes


@pytest.mark.parametrize("summary", ["", " \n "])
def test_missing_actual_opinion_is_still_rejected(tmp_path, summary):
    author = _bound_author(tmp_path)
    reviewer = _task(author, _subject(author, "empty_opinion"))
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={"summary": summary,
        "revision_assessments": [{"prior_concern_id": "C1", "disposition": "resolved", "rationale": "No actual opinion"}]}))
    assert result["status"] == "error"
    assert not reviewer.list_artifacts("review_critique", own_only=True)


def test_corrupt_frozen_dialogue_is_not_downgraded_to_an_optional_observation(tmp_path):
    author = _bound_author(tmp_path)
    old = author.project_worktree / "paper" / "frozen-report.json"
    old.write_text("original frozen evidence")
    context = {"prior_critique": None, "prior_concerns": [], "required_concern_ids": [],
               "unverified_inherited_report_snapshot": {"path": str(old), "sha256": hashlib.sha256(old.read_bytes()).hexdigest()}}
    reviewer = _task(author, _subject(author, "broken_dialogue", context=context))
    old.write_text("Changed frozen evidence")
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "A complete opinion cannot relabel altered host-bound evidence as a row error.",
        "revision_assessments": [{"prior_concern_id": "unknown", "disposition": "resolved", "rationale": "A foreign id"}]}))
    assert result["status"] == "error" and "Frozen" in result["error"]
    assert not reviewer.list_artifacts("review_critique", own_only=True)


@pytest.mark.parametrize("failure_at", ["annotation_io", "typed_save"])
def test_host_io_and_persistence_failures_do_not_become_unverified_success(tmp_path, monkeypatch, failure_at):
    author = _bound_author(tmp_path)
    subject = _subject(author, "host_failure", targets=[{"target_id": "known", "sha256": "b" * 64}])
    reviewer = _task(author, subject)

    def unavailable(*args, **kwargs):
        raise OSError("Host evidence or persistence unavailable")

    if failure_at == "annotation_io":
        monkeypatch.setattr("core.review_revision.claim_check", unavailable)
    else:
        monkeypatch.setattr("core.artifact_capabilities.save_typed_artifact", unavailable)
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "An opinion must not be reported saved when its host operation fails.",
        "rubric_source": {"stamped_by": "model", "owner_spec_loaded": "not-a-host-proof"},
        "claim_checks": [{"target_id": "known", "status": "unverified", "rationale": "Actual host check attempted"}]}))
    assert result["status"] == "error", result
    assert "unavailable" in result["error"]
    assert not reviewer.list_artifacts("review_critique", own_only=True)


def test_explicit_source_and_target_pins_cannot_follow_replacement_bytes(tmp_path):
    from core.review_revision import capture_references, claim_check

    author = _bound_author(tmp_path)
    subject = _subject(author, "conditions", targets=[{"target_id": "abstract", "sha256": "a" * 64}])
    reviewer = _task(author, subject)
    path = author.project_worktree / "S1.txt"
    path.write_text("A: baseline 100, method 90.")
    pin, = capture_references(reviewer, [{"path": str(path)}])
    assert capture_references(reviewer, [pin]) == [pin]
    row = {"target_id": "abstract", "status": "supported", "rationale": "A decreased by 10%.",
           "references": [pin]}
    with pytest.raises(ValueError, match="target_sha256"):
        claim_check(reviewer, subject["id"], {**row, "target_sha256": "b" * 64})
    artifact = {"artifact_id": subject["id"]}
    pin_record, = capture_references(reviewer, [artifact])
    for wrong in ({"version": pin_record["version"] + 1}, {"content_hash": "b" * 64},
                  {"sha256": pin["sha256"]}):
        with pytest.raises(ValueError):
            capture_references(reviewer, [{**artifact, **wrong}])
    path.write_text("B: baseline 100, method 70.")
    with pytest.raises(ValueError, match="sha256"):
        capture_references(reviewer, [pin])
    result = asyncio.run(execute("submit_scientific_review", reviewer,
                                 review={"summary": "Preserve the observation.", "claim_checks": [row]}))
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert not native["final_claim_checks"]
    assert native["unbound_observations"][0]["requested_observation"] == row
    assert "sha256" in native["unbound_observations"][0]["reason"]


def test_same_results_passage_keeps_separate_conditions_and_claim_locations(tmp_path):
    """Seven supplied reviewer judgments. This tests recording, not an LLM's accuracy."""
    from core.review_revision import validate_review_references

    author = _bound_author(tmp_path)
    source = author.project_worktree / "S1.txt"
    source.write_text("Mean time per job (ms). A: baseline 100, method 90. B: baseline 100, method 70.")
    ref = {"path": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
           "location": "S1 p. 1 Results"}
    groups = {}
    for group, value in [("A", 90), ("B", 70)]:
        groups[group] = {**ref, "comparison": {
            "group": group, "metric": "Mean time per job", "unit": "ms", "baseline": "100",
            "value": str(value), "calculation": f"(100 - {value}) / 100 = {100-value}%"}}
    # A correct Results sentence cannot clear a different claim in the Abstract.
    cases = [
        ("Results", "A and B took 10% and 30% less time.", "supported", "Each baseline is 100 ms.", "AB"),
        ("Table", "Decreases span 10–30% in the tested groups.", "supported", "Both groups only.", "AB"),
        ("Abstract", "A took 30% less time.", "contradicted", "30% belongs to B.", "AB"),
        ("Discussion", "A took 11.1% less time.", "contradicted", "Divide by 100, not 90.", "A"),
        ("Memory", "A reduced peak memory 10%.", "unverified", "S1 supplies times only.", ""),
        ("Conclusion", "All untested workloads save at least 10%.", "unverified", "No such data in S1.", ""),
        ("Cost", "Cost fell.", "out_of_scope", "Only timing was reviewed.", ""),
    ]
    targets, rows = [], []
    for section, sentence, status, reason, selected in cases:
        digest = hashlib.sha256(sentence.encode()).hexdigest()
        targets.append({"target_id": section, "location": section, "sha256": digest, "text": sentence})
        rows.append({"target_id": section, "target_sha256": digest, "status": status, "rationale": reason,
                     "references": [groups[g] for g in selected] or [ref]})
    subject = _subject(author, "fixed_results", targets=targets)
    reviewer = _task(author, subject)
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "The abstract attributes the other group's result to A.", "claim_checks": rows}))
    assert result["status"] == "success", result
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    actual = native["final_claim_checks"]
    assert len(actual) == len(rows)
    for submitted, saved in zip(rows, actual, strict=True):
        assert saved["location"] == submitted["target_id"]
        assert {k: saved[k] for k in submitted} == submitted
    assert native["final_claim_coverage"]["unverified"] == ["Memory", "Conclusion"]
    assert not validate_review_references(reviewer, native)
    source.write_text("Different results.")
    assert any("changed" in error for error in validate_review_references(reviewer, native))
    source.unlink()
    assert any("no longer readable" in error for error in validate_review_references(reviewer, native))
