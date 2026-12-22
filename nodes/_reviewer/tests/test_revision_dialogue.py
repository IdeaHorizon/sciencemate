"""Exercise a revision against real prior critique, manuscript and reply snapshots."""
import asyncio
import json

import pytest

from core.review_revision import validate_review_references
from core.tool_registry import execute
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_rebuttable_review import _context, _prior, _reviewer


POPULATION = "We counted all 12 specimens, including the two failures."


def _assess(tmp_path, assessment, *, reply=None):
    author = _bound_author(tmp_path)
    prior, _, _ = _prior(author)
    path = author.project_worktree / "response.md"
    if reply:
        path.write_text(reply)
    context = _context(author, prior, response_path=str(path) if reply else "")
    if reply:
        path.write_text("Later text not sent for this review.")
    subject = author.save_artifact("manuscript", "current_draft", POPULATION, metadata={"revision_context": context})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": assessment["rationale"], "revision_assessments": [assessment]}))
    assert result["status"] == "success", result
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert not validate_review_references(author, native)
    return native


@pytest.mark.parametrize("responded,decision", [(True, "maintained"), (True, "withdrawn"), (False, "withdrawn")])
def test_answer_is_distinct_from_acceptance(tmp_path, responded, decision):
    maintained = decision == "maintained"
    reply = "作者的解释仍未限定样本来源。" if maintained else "The denominator was defined in the original source."
    quote = reply if responded else POPULATION
    native = _assess(tmp_path, {
        "prior_concern_id": "C1", "author_responded": responded, "disposition": decision,
        "rationale": "The population remains ambiguous." if maintained else "The earlier criticism was mistaken.",
        "evidence_quote": quote,
    }, reply=reply if responded else None)
    rr = native["revision_review"]
    item, = rr["assessments"]
    assert item["author_responded"] is responded and item["disposition"] == decision
    assert item["evidence_quote"] == quote and not rr["missing_required"]
    reference, = item["references"]
    assert reference["location"] == f"UTF-8 bytes [0, {len(quote.encode())})"
    if responded:
        assert reference["sha256"] == rr["author_response"]["sha256"]
        assert reference["path"] == rr["author_response"]["snapshot_path"]
    else:
        assert reference["content_hash"] == native["review_subject"]["content_hash"]
    assert [c["revision_disposition"] for c in native["concerns"]] == (["maintained"] if maintained else [])


@pytest.mark.parametrize("optional", [{}, {"author_responded": True}])
def test_manuscript_can_answer_without_a_letter_and_silence_is_not_a_negative_answer(tmp_path, optional):
    native = _assess(tmp_path, {
        "prior_concern_id": "C1", "disposition": "resolved", "evidence_quote": POPULATION,
        "rationale": "The authors have now identified all 12 specimens in the denominator.", **optional,
    })
    item, = native["revision_review"]["assessments"]
    assert item.get("author_responded") is optional.get("author_responded")
    assert item["disposition"] == "resolved" and not native["concerns"]


@pytest.mark.parametrize("optional", [
    {}, {"author_responded": True}, {"evidence_quote": "Later text not sent for this review."},
    {"evidence_quote": "aaa"},
    {"author_responded": "maybe", "evidence_quote": POPULATION},
])
def test_unsubstantiated_closure_preserves_the_opinion_and_the_objection(tmp_path, optional):
    row = {"prior_concern_id": "C1", "disposition": "resolved",
           "rationale": "A reviewer claimed resolution.", **optional}
    native = _assess(tmp_path, row, reply="See the 12 specimens in group aaaa.")
    assert native["unbound_observations"][0]["requested_observation"] == row
    assert native["revision_review"]["missing_required"] == ["C1"]
    assert native["concerns"][0]["revision_disposition"] == "unverified"


@pytest.mark.parametrize("value", [True, False, "true", "false"])
def test_quoted_revision_has_two_independent_locations_and_an_explicit_response(tmp_path, value):
    native = _assess(tmp_path, {
        "prior_concern_id": "C1", "disposition": "withdrawn", "author_responded": value,
        "rationale": "Both sources show the original denominator.", "evidence_quote": POPULATION,
    }, reply="The manuscript already says: " + POPULATION)
    review = native["revision_review"]
    row, = review["assessments"]
    assert row["author_responded"] is (value in (True, "true"))
    paper, reply = row["references"]
    assert paper["artifact_id"] == native["review_subject"]["artifact_id"]
    assert reply["sha256"] == review["author_response"]["sha256"]
