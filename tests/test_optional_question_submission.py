"""Actual typed question bindings remain optional to saving a scientific opinion."""
import asyncio
import json

import pytest

from core.tool_registry import execute
from nodes._reviewer.tools.submit_review import _submit_scientific_review
from tests.test_complete_scientific_review import _task
from tests.test_question_review_reuse import fixture, reviewer as question_reviewer, record, finish


def research_fixture(tmp_path, worktree):
    return asyncio.run(fixture(tmp_path, worktree))


def question_row(dependencies, **overrides):
    row = dict(question_id="Q2", question_status="verified", question_finding="The existing fixture proof was checked.",
        question_dependencies=dependencies, dependency_completeness="complete",
        intended_use="finite theorem and equality conditions")
    row.update(overrides)
    return row


@pytest.mark.parametrize("shape", ["array", "object", "bad_enum"])
def test_a_missing_optional_question_registry_does_not_erase_the_actual_main_opinion(tmp_path, shape):
    _, reviewer, _ = _task(tmp_path)
    row = {"question_id": "no-such-question", "question_status": "verified", "question_finding": "actual observation"}
    if shape == "bad_enum":
        row["question_status"] = "unsupported-status"
    result = asyncio.run(execute("submit_scientific_review", reviewer,
        review={"summary": "Actual main-subject scientific opinion.", "question_findings": row if shape == "object" else [row]}))
    assert result["status"] == "success", result
    saved = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(saved["content"])
    assert native["summary"] == "Actual main-subject scientific opinion."
    assert native["question_findings"] == [] and saved["metadata"]["review_incomplete"]
    observation = native["unbound_observations"][0]
    assert observation["requested_observation"] == row
    assert observation["path"] == "review.question_findings" + ("" if shape == "object" else "[0]")
    assert observation["status"] == "unverified" and observation["reason"]


def test_valid_and_invalid_question_rows_use_the_real_validator_once_each(tmp_path, monkeypatch, mem_worktree):
    import core.review_reuse as reuse
    author, subject, _, _, dependencies = research_fixture(tmp_path, mem_worktree)
    reviewer, _ = question_reviewer(tmp_path, author.project_worktree, subject)
    original = reuse.record_question
    calls = []

    def checked(*args, **kwargs):
        calls.append(kwargs["question_id"])
        return original(*args, **kwargs)

    monkeypatch.setattr(reuse, "record_question", checked)
    rows = [question_row(dependencies), question_row(dependencies, question_id="no-such-question")]
    result = asyncio.run(execute("submit_scientific_review", reviewer, artifact_under_review=subject,
        review={"summary": "One actual fixture finding and one unbound observation.", "question_findings": rows}))
    assert result["status"] == "success", result
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert calls == ["Q2", "no-such-question"]
    assert [row["question_id"] for row in native["question_findings"]] == ["Q2"]
    assert native["unbound_observations"][0]["requested_observation"] == rows[1]
    assert native["unbound_observations"][0]["path"] == "review.question_findings[1]"


@pytest.mark.parametrize("status", ["verified", "unverified"])
def test_real_question_dependency_io_is_not_converted_to_optional_data(tmp_path, monkeypatch, status, mem_worktree):
    import core.review_reuse as reuse
    author, subject, _, _, dependencies = research_fixture(tmp_path, mem_worktree)
    reviewer, _ = question_reviewer(tmp_path, author.project_worktree, subject)

    def fail(*args, **kwargs):
        raise OSError("Actual fixture dependency read failed")

    monkeypatch.setattr(reuse, "snapshot", fail)
    with pytest.raises(OSError, match="Actual fixture dependency read failed"):
        asyncio.run(_submit_scientific_review(reviewer, artifact_under_review=subject,
            review={"summary": "Actual opinion, interrupted by an IO failure.", "question_findings": [
                question_row(dependencies, question_status=status, question_reason="Explicitly unverified fixture scope.")]}))
    assert not reviewer.list_artifacts("review_critique", own_only=True)


def test_a_changed_main_subject_is_not_downgraded_to_an_optional_row_problem(tmp_path, monkeypatch):
    import core.review_reuse as reuse
    author, reviewer, subject = _task(tmp_path)
    original = author.read_artifact(subject["id"])

    def changed(*args, **kwargs):
        author.save_artifact("manuscript", "complete_review_subject", "Legitimate later revised subject.",
                             metadata=original["metadata"])
        raise ValueError("The optional question could not bind")

    monkeypatch.setattr(reuse, "record_question", changed)
    result = asyncio.run(_submit_scientific_review(reviewer, review={"summary": "Actual opinion.",
        "question_findings": [question_row([])]}))
    assert result["status"] == "error", result
    assert not reviewer.list_artifacts("review_critique", own_only=True)


def test_new_unbound_question_data_cannot_resurrect_an_older_verified_finding(tmp_path, mem_worktree):
    import core.review_reuse as reuse
    author, subject, _, _, dependencies = research_fixture(tmp_path, mem_worktree)
    first, _ = question_reviewer(tmp_path, author.project_worktree, subject)
    assert asyncio.run(record(first, subject, dependencies))["status"] == "success"
    old, _ = asyncio.run(finish(first, subject))
    second, _ = question_reviewer(tmp_path / "later", author.project_worktree, subject)
    requested = question_row([{**dependency, "artifact_id": "absent-dependency-artifact"}
                              if index == 0 else dict(dependency)
                              for index, dependency in enumerate(dependencies)])
    result = asyncio.run(execute("submit_scientific_review", second, artifact_under_review=subject,
        review={"summary": "A newer actual opinion cannot bind its proposed question finding.", "question_findings": [requested]}))
    assert result["status"] == "success", result
    native = json.loads(second.read_artifact(result["artifact_id"])["content"])
    assert native["question_findings"] == []
    assert native["unbound_observations"][0]["requested_observation"] == requested
    previous, _ = reuse._previous(second, subject)
    assert previous["Q2"]["status"] == "unverified"
    assert previous["Q2"]["blocking_review"]["artifact_id"] == result["artifact_id"]
    assert reuse.assess(second, subject, previous["Q2"])["status"] == "reopened"
    assert second.read_artifact(old["id"])["content_hash"] == old["content_hash"]
