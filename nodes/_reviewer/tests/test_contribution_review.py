"""Exercise the native review tool and consultation inputs, without simulating scientific judgment."""
import hashlib
import json

import pytest

from core.loader import load_harness
from core.tool_registry import execute, list_tools_for_node, to_openai_schema
from nodes.writing.scientific_consultation import analysis_question
from tests.test_complete_scientific_review import _task


@pytest.mark.asyncio
async def test_correct_estimate_can_raise_a_research_question_in_one_review(tmp_path):
    author, reviewer, subject = _task(tmp_path)
    source = author.project_worktree / "sources" / "errors.csv"
    source.write_text("group,baseline,proposed\nA,3,1\nB,1,3\n")
    question = ("Do the opposite errors persist in independent measurements within each group, "
                "or disappear when we balance the groups?")
    issue = {
        "title": "Aggregate accuracy hides opposing changes", "severity": "major", "issue_type": "scientific",
        "evidence": "errors.csv rows 2–3 give both methods a mean error of 2 with equal group weights.",
        "impact": "The mean reproduces the baseline. Which groups benefit remains unresolved.",
        "affected_use": "Choosing the method for a new population",
        "references": [{"path": "sources/errors.csv", "location": "rows 2–3"}],
    }
    action = {"action": "redirect_upstream", "target_node": "analysis", "feedback_to_next_run": question}
    saved = await execute("submit_scientific_review", reviewer, review={
        "summary": "The overall error is correct. The observed split warrants a separate test.",
        "verdict": "major_concerns", "concerns": [issue], "recommended_action": action})
    assert saved["status"] == "success", saved
    opinion = json.loads(reviewer.read_artifact(saved["artifact_id"])["content"])
    assert opinion["review_subject"]["artifact_id"] == subject["id"]
    concern, = opinion["concerns"]
    assert all(concern[k] == v for k, v in issue.items() if k != "references")
    assert concern["references"][0]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert opinion["recommended_action"] == action
    assert question in analysis_question(opinion)


@pytest.mark.asyncio
async def test_focused_replication_needs_no_direction_change(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    tools = list_tools_for_node("_reviewer", load_harness("_reviewer").tools, state=reviewer)
    submit = next(t for t in tools if t.name == "submit_scientific_review")
    review = to_openai_schema(submit)["function"]["parameters"]["properties"]["review"]
    assert review["required"] == ["summary"]
    for field in ("concerns", "recommended_action"):
        assert review["properties"][field]["description"]

    saved = await execute(submit.name, reviewer, review={
        "summary": "The requested arithmetic replication matches. Field novelty was outside this review.",
        "recommended_action": {"action": "proceed"}})
    assert saved["status"] == "success", saved
    opinion = json.loads(reviewer.read_artifact(saved["artifact_id"])["content"])
    assert not opinion["concerns"]
    assert analysis_question(opinion) is None
