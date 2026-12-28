"""The same reviewer can change its mind without rewriting the original assessment."""
import asyncio
import json

import pytest

from core.tool_registry import execute, get_tool
from nodes.writing.tests.test_rebuttable_review import _bound_author, _context, _prior, _reviewer, _scope

BODY = "All sixteen specimens were measured."
REPLY = "We included both failed runs."
INITIAL = "The sample size is explicit. It is unclear how failed runs were counted."


def _run(reviewer, name, **kwargs):
    return asyncio.run(execute(name, reviewer, **kwargs))


def _assignment(tmp_path, kind="full"):
    author = _bound_author(tmp_path)
    old, _, _ = _prior(author)
    path = author.project_worktree / "response.md"
    path.write_text(REPLY)
    history = _context(author, old, response_path=str(path))
    meta = {"manuscript_scope": _scope(author), "revision_context": history,
            "review_request": {"kind": kind, "revision_delta": {"old": old}},
            "review_dialogue_arguments": {"response_path": str(path)},
            "scientific_revision_scope": {"rationale": "old suggestion"}}
    earlier = author.save_artifact("manuscript", "earlier", "Earlier.", metadata=meta)
    current = author.save_artifact("manuscript", "current", BODY, metadata=meta)
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"source_node_type": "writing", "artifact_id": current["id"],
        "subject_version": current["version"], "independent_read": kind == "full"}
    return author, reviewer, current["id"], earlier["id"], old


def _submit(reviewer):
    return _run(reviewer, "submit_scientific_review", review={
        "summary": "The numerical denominator can be verified.",
        "revision_assessments": [{"prior_concern_id": "C1", "disposition": "resolved",
            "rationale": "The revised paper gives the sample size.", "author_responded": True,
            "evidence_quote": BODY}]})


def test_dialogue_keeps_first_assessment_and_unlocks_the_authenticated_history(tmp_path):
    author, reviewer, current, earlier, old = _assignment(tmp_path)
    before = _run(reviewer, "read_argument_context")
    assert before["subject"].get("dialogue_available") == "open_review_dialogue"
    assert "revision_context_locator" not in before["subject"]
    assert BODY in str(before)
    for key in [current, str(author.find_artifact_path(current)), earlier]:
        assert _run(reviewer, "read_artifact", artifact_id=key, metadata_key="revision_context")["status"] == "error"
        result = _run(reviewer, "read_artifact", artifact_id=key, field="record")
        assert result["status"] == "success"
        for lead in [old, "old suggestion", "response.md", "revision_context"]:
            assert lead not in result["content"]
    assert _run(reviewer, "read_artifact", artifact_id=old)["status"] == "error"
    assert _run(reviewer, "open_review_dialogue", initial_assessment=" ")["status"] == "error"
    checkpoint = reviewer.hook_state.copy()
    result = _run(reviewer, "open_review_dialogue", initial_assessment=INITIAL)
    assert result["status"] == "success" and result["prior_concern_count"] == 1
    reviewer.hook_state = checkpoint.copy()
    recovered = asyncio.run(get_tool("open_review_dialogue").interrupted_recovery(
        {"initial_assessment": INITIAL}, state=reviewer, tool_call_id="retry"))
    assert recovered["result"] == result
    reviewer.hook_state = checkpoint.copy()
    assert _run(reviewer, "read_artifact", artifact_id=old)["status"] == "success"
    assert _run(reviewer, "read_argument_context")["subject"]["revision_context_locator"]["artifact_id"] == current
    assert old in _run(reviewer, "read_artifact", artifact_id=current, metadata_key="revision_context")["content"]
    assert _run(reviewer, "open_review_dialogue", initial_assessment="Changed.")["initial_assessment"] == INITIAL
    receipt = _submit(reviewer)
    assert receipt["status"] == "success", receipt
    review = json.loads(reviewer.read_artifact(receipt["artifact_id"])["content"])["revision_review"]
    assert review["initial_assessment"] == INITIAL
    assert review["assessments"][0]["author_responded"] and not review["missing_required"]


def test_first_submission_preserves_the_opinion_without_closing_an_unseen_objection(tmp_path):
    _, reviewer, *_ = _assignment(tmp_path)
    reviewer.hook_state["_current_tool_call_id_being_executed"] = "initial"
    reviewer._tool_dispatches = {"initial": "saved-dispatch-anchor"}
    before = reviewer.hook_state.copy()
    receipt = _submit(reviewer)
    assert receipt["phase"] == "independent_assessment_saved" and "artifact_id" not in receipt
    assert receipt["prior_issues"][0]["prior_concern_id"] == "C1"
    assert not reviewer.list_artifacts("review_critique", own_only=True)
    original = json.loads(receipt["initial_assessment"])
    reviewer.hook_state = before
    recovered = asyncio.run(get_tool("submit_scientific_review").interrupted_recovery(
        {"review": original}, state=reviewer, tool_call_id="initial"))
    assert recovered["result"] == receipt
    assert _submit(reviewer) == receipt
    reviewer.hook_state["_current_tool_call_id_being_executed"] = "final"
    final = _run(reviewer, "submit_scientific_review", review={"summary": "Still uncertain."})
    review = json.loads(reviewer.read_artifact(final["artifact_id"])["content"])
    assert review["revision_review"]["missing_required"] == ["C1"]
    assert json.loads(review["revision_review"]["initial_assessment"]) == original
    assert len(reviewer.list_artifacts("review_critique", own_only=True)) == 1


def test_focused_recheck_can_read_the_original_dispute_immediately(tmp_path):
    _, reviewer, current, _, old = _assignment(tmp_path, "focused")
    assert _run(reviewer, "read_artifact", artifact_id=old)["status"] == "success"
    assert old in _run(reviewer, "read_artifact", artifact_id=current, metadata_key="revision_context")["content"]
    assert _run(reviewer, "open_review_dialogue", initial_assessment=INITIAL)["status"] == "error"
    assert _submit(reviewer)["status"] == "success"


@pytest.mark.parametrize("change", ["reply", "version"])
def test_opinion_cannot_move_to_a_different_revision_or_reply(tmp_path, change):
    author, reviewer, current, *_ = _assignment(tmp_path)
    assert _run(reviewer, "open_review_dialogue", initial_assessment=INITIAL)["status"] == "success"
    meta = author.read_artifact(current)["metadata"]
    if change == "version":
        author.save_artifact("manuscript", "current", "Different manuscript.", metadata=meta)
    else:
        from pathlib import Path
        Path(meta["revision_context"]["author_response"]["snapshot_path"]).write_text("Changed.")
    assert _run(reviewer, "open_review_dialogue", initial_assessment="Next")["status"] == "error"
    assert _submit(reviewer)["status"] == "error"


def test_search_cannot_surface_a_reply_from_a_recursive_project_search(tmp_path):
    author, reviewer, current, _, old = _assignment(tmp_path)
    root = author.project_worktree
    response = author.read_artifact(current)["metadata"]["revision_context"]["author_response"]
    sources = [root / "response.md", response["snapshot_path"], author.find_artifact_path(old)]
    for source in sources:
        result = _run(reviewer, "read_file", path=str(source))
        assert result["status"] == "error" and REPLY not in str(result)
    def search():
        return _run(reviewer, "search_files", path=str(root), pattern="included both|comparison needs|sixteen specimens")
    found = search()
    assert "sixteen specimens" in str(found["matches"])
    assert REPLY not in str(found["matches"]) and "comparison needs" not in str(found["matches"])
    assert _run(reviewer, "open_review_dialogue", initial_assessment=INITIAL)["status"] == "success"
    assert REPLY in str(search()["matches"])
    for source in sources:
        assert _run(reviewer, "read_file", path=str(source))["status"] == "success"


def test_subprocess_can_recompute_data_without_accidental_history_hits(tmp_path, monkeypatch):
    from tests.test_reviewer_readonly_recompute import _backend_ready, NATIVE, isolation
    monkeypatch.setenv(isolation.EXECUTOR_ENV, NATIVE)
    isolation._reset_for_tests()
    if not _backend_ready():
        pytest.skip("Native isolation unavailable on this host")
    author, reviewer, current, _, old = _assignment(tmp_path)
    reviewer.hook_state["_shell_probe_only"] = True
    root = author.project_worktree
    response = author.read_artifact(current)["metadata"]["revision_context"]["author_response"]
    sources = [str(root / "response.md"), response["snapshot_path"], str(author.find_artifact_path(old))]
    data = root / "sources" / "data.txt"
    data.write_text("3 7")
    code = f"""
import subprocess
print(sum(int(s) for s in open({str(data)!r}).read().split()))
for file in {sources!r}:
    q = subprocess.run(['cat', file], capture_output=True)
    print(bool(q.stdout))
"""
    def calculate():
        result = _run(reviewer, "execute_python", code=code, timeout=60)
        assert result["status"] == "success", result
        return result["stdout_tail"].strip().splitlines()
    try:
        assert calculate() == ["10", "False", "False", "False"]
        assert _run(reviewer, "open_review_dialogue", initial_assessment=INITIAL)["status"] == "success"
        assert calculate() == ["10", "True", "True", "True"]
    finally:
        isolation._reset_for_tests()


def test_full_review_opens_with_text_and_no_author_dialogue_or_spurious_verdict(tmp_path):
    from core.loop_hooks import HookContext
    from core.llm import is_framework_notice
    from nodes._reviewer.hooks import _reviewer_orientation

    _, reviewer, current, _, old = _assignment(tmp_path)
    ctx = HookContext(None, reviewer, [], 1)
    opening, = _reviewer_orientation(ctx)
    assert is_framework_notice(opening) and BODY in opening.content
    assert all(value not in opening.content for value in [old, REPLY, "old suggestion", "response.md"])
    assert _reviewer_orientation(ctx) is None
    event, = [e for e in map(json.loads, reviewer.transcript_path.read_text().splitlines())
              if e["event"] == "review_reader_context"]
    assert event["artifact_id"] == current and event["next_offset"] is None
    assert BODY not in str(event)
    assert _run(reviewer, "read_artifact", artifact_id=old)["status"] == "error"
    assert not reviewer.list_artifacts("review_critique", own_only=True)


def test_reader_continuation_uses_the_frozen_version_without_a_prior_review(tmp_path):
    from core.loop_hooks import HookContext
    from nodes._reviewer.hooks import _reviewer_orientation

    author = _bound_author(tmp_path)
    body = ("An eligible case.\n" * 2000) + "End of this manuscript."
    record = author.save_artifact("manuscript", "long", body,
                                  metadata={"review_request": {"kind": "full"}})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"source_node_type": "writing", "artifact_id": record["id"],
                                          "subject_version": record["version"]}
    opening, = _reviewer_orientation(HookContext(None, reviewer, [], 1))
    event = json.loads(reviewer.transcript_path.read_text().splitlines()[-1])
    offset = event["next_offset"]
    assert 0 < offset < len(body) and "End of this manuscript." not in opening.content
    assert f'offset={offset}, expected_revision="{event["revision"]}"' in opening.content
    result = _run(reviewer, "read_argument_context", offset=offset, expected_revision=event["revision"])
    assert "".join(m["content"] for m in result["manuscript"]) == body[offset:]


@pytest.mark.parametrize("kind", ["focused", "stale", "non-writing"])
def test_reader_preserves_ordinary_orientation_outside_assigned_full_manuscript(tmp_path, kind):
    from core.loop_hooks import HookContext
    from nodes._reviewer.hooks import _reviewer_orientation

    _, reviewer, *_ = _assignment(tmp_path, "focused" if kind == "focused" else "full")
    if kind == "stale":
        reviewer.hook_state["node_inputs"]["subject_version"] += 1
    if kind == "non-writing":
        reviewer.hook_state["node_inputs"]["source_node_type"] = "analysis"
    assert _reviewer_orientation(HookContext(None, reviewer, [], 1)) is None
    assert "_review_reader_subject" not in reviewer.hook_state


def test_actual_hooks_keep_paths_without_project_narrative_even_on_rescan(tmp_path):
    from core.loader import load_harness
    from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
    from core.loop_hooks_builtin import build_orientation_snapshot

    author, reviewer, *_ = _assignment(tmp_path)
    paper = author.project_worktree / "paper"
    (paper / "README.md").write_text("Project verdict from earlier reviews.")
    assert "Project verdict" in build_orientation_snapshot(reviewer)
    harness = load_harness("_reviewer")
    messages = asyncio.run(run_on_turn_start(list_hooks(harness.loop_hooks), HookContext(harness, reviewer, [], 1)))
    text = "\n".join(m.content for m in messages)
    assert BODY in text
    for view in (text, build_orientation_snapshot(reviewer)):
        assert str(paper) in view and "Project verdict" not in view
