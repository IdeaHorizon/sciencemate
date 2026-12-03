"""Exercise real parent/child pause recovery with native critique construction.

The scripted model responses control lifecycle boundaries only; these tests do
not make a claim about model writing or scientific review quality.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from core import child_dispatch
from core.agent_loop import load_messages_checkpoint, resume_loop, run_loop
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse
from core.pause import clear_all, get_paused_run
from core.pause_driver import drive_pause_chain
from core.state import State
from nodes.writing.tests.test_author_delivery import _rendered, _fixture_scoped_review_actions
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_deliver, w_referee
from nodes.writing.tools.w_common import paper_dir, read_json


CALL_ID = "original-native-review"


def _response(name=None, arguments=None, call_id="reviewer-action"):
    calls = [] if name is None else [{"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments or {})}}]
    return LLMResponse(content="done" if not calls else "", tool_calls=calls,
                       finish_reason="tool_calls" if calls else "stop", usage={})


def _events(state, name):
    return [event for line in state.transcript_path.read_text().splitlines()
            if (event := json.loads(line)).get("event") == name]


@pytest.fixture(autouse=True)
def _pause_registry():
    bootstrap()
    clear_all()
    yield
    clear_all()


async def _paused_review(tmp_path, monkeypatch, *, with_rebuttal=False, source_only=False):
    import core.executor as executor
    import core.loader as loader

    fixture = _state(tmp_path)
    project = fixture.project_worktree
    for args in (("init", "-b", "main"), ("config", "user.name", "Review test"),
                 ("config", "user.email", "review-test@example.test"),
                 ("add", "."), ("commit", "-m", "Initial manuscript")):
        subprocess.run(["git", "-C", str(project), *args], check=True,
                       capture_output=True, text=True)
    parent = State.new("writing", tmp_path / "runs", session_id="review-session",
                       project_worktree=project)
    render = {} if source_only else _rendered(parent)
    review_arguments = {"focus": "Check the original evidence"}
    if source_only:
        review_arguments["source_only"] = True
    if with_rebuttal:
        from nodes.writing.tests.test_rebuttable_review import _subject, _reviewer
        from nodes._reviewer.tools.critique_builder import _compose_review_critique as compose
        old_subject = _subject(parent, "prior_pause_subject", scope=w_referee._manuscript_scope(parent))
        old_reviewer = _reviewer(parent)
        await compose(old_reviewer, "add_concern", severity="major", title="Prior fixture issue",
                      description="A substantive comparison needs a source and denominator.")
        await compose(old_reviewer, "set_verdict", verdict="major_concerns", summary="Prior fixture review")
        await compose(old_reviewer, "set_recommended_action", recommended_action="revise")
        prior = await compose(old_reviewer, "finalize", name="prior_pause_review",
                              artifact_under_review=old_subject["id"], source_node_type="writing")
        assert prior["status"] == "success", prior
        response = paper_dir(parent) / "review_response.md"
        response.write_text("C1: correction and source locations for the current reviewer.\n")
        review_arguments["response_path"] = str(response)
    parent_harness = NodeHarness(node_type="writing", system_prompt="author lifecycle test",
        tools=["referee_review"], callable_nodes=["_reviewer"], max_turns=5,
        post_run_flow="none", kb_query="_disable")
    reviewer_harness = NodeHarness(node_type="_reviewer", system_prompt="review lifecycle test",
        tools=["request_human_input", "compose_review_critique"], max_turns=15,
        post_run_flow="none", kb_query="_disable")
    original_loader = loader.load_harness
    load = lambda name: reviewer_harness if name == "_reviewer" else original_loader(name)
    monkeypatch.setattr(loader, "load_harness", load)
    monkeypatch.setattr(executor, "load_harness", load)

    class Reviewer:
        turns = 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            subject_id = parent.hook_state["writing_active_review"]["subject_artifact_id"]
            actions = [
                ("request_human_input", {"question": "Confirm the existing review scope"}),
                ("compose_review_critique", {"action": "set_verdict", "verdict": "approve",
                    "confidence": 0.9, "summary": "Native lifecycle fixture review"}),
                ("compose_review_critique", {"action": "set_scores",
                    "scores": {key: 4 for key in w_deliver.SCORE_DIMENSIONS}}),
                ("compose_review_critique", {"action": "set_recommended_action", "recommended_action": "proceed"}),
                *(("compose_review_critique", action) for action in _fixture_scoped_review_actions(
                    subject_id, parent.read_artifact(subject_id))),
                ("compose_review_critique", {"action": "finalize", "name": "pause_resume_review",
                    "source_node_type": "writing",
                    "artifact_under_review": parent.hook_state["writing_active_review"]["subject_artifact_id"]}),
            ]
            if self.turns > len(actions):
                return _response()
            name, arguments = actions[self.turns - 1]
            return _response(name, arguments, f"reviewer-action-{self.turns}")

    reviewer = Reviewer()
    monkeypatch.setattr("core.llm.LLMClient", lambda: reviewer)

    class Author:
        async def chat(self, messages, **kwargs):
            return _response("referee_review", review_arguments, CALL_ID)

    messages = [LLMMessage(role="user", content="Review this completed manuscript")]
    result = await run_loop(parent_harness, parent, messages, Author())
    assert result.status == "paused", result
    attempt = parent.hook_state["writing_active_review"]
    child_id = attempt["child_run_id"]
    assert read_json(paper_dir(parent) / "referee_report.json")["status"] == "pending"
    assert get_paused_run(child_id).parent_tool_call_id == CALL_ID
    assert len(child_dispatch.checkpoint(parent)["child_dispatches"]) == 1
    return parent, parent_harness, child_id, attempt, render, reviewer


def _checking_author(parent, attempt, *, expected_status="success"):
    class Author:
        turns = 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            receipt = next(json.loads(message.content) for message in reversed(messages)
                           if message.role == "tool" and message.tool_call_id == CALL_ID)
            report = read_json(paper_dir(parent) / "referee_report.json")
            # This assertion runs at the first real parent LLM boundary.
            assert report["status"] == receipt["status"] == expected_status
            assert receipt["tool_call_id"] == CALL_ID
            assert receipt["subject_artifact_id"] == attempt["subject_artifact_id"]
            assert receipt["source_revision"] == attempt["render"]["source_revision"]
            assert receipt["pdf_sha256"] == attempt["render"]["pdf_sha256"]
            assert receipt["reviewer_run_id"] == attempt["child_run_id"]
            assert "writing_active_review" not in parent.hook_state
            saved = child_dispatch.checkpoint(parent)
            saved_receipt = next(json.loads(message["content"]) for message in reversed(saved["messages"])
                                 if message.get("role") == "tool" and message.get("tool_call_id") == CALL_ID)
            assert saved_receipt["subject_artifact_id"] == attempt["subject_artifact_id"]
            assert len(_events(parent, "writing_referee")) == 1
            return _response()

    return Author()


@pytest.mark.asyncio
async def test_live_cascade_finishes_outer_review_before_the_author_request(tmp_path, monkeypatch):
    import core.executor as executor

    parent, _, child_id, attempt, _, _ = await _paused_review(tmp_path, monkeypatch)
    author = _checking_author(parent, attempt)
    get_paused_run(parent.run_id).llm = author

    async def answer(event):
        assert event.asking_run_id == child_id
        return "Continue the original review"

    await drive_pause_chain(ask_fn=answer, finalize_fn=executor.finalize_run)
    assert author.turns == 1
    assert len(_events(parent, "subagent_call_start")) == 1
    assert len(_events(parent, "subagent_call_end")) == 1
    assert get_paused_run(parent.run_id) is None


async def _finish_child_only(child_id):
    import core.executor as executor

    child = get_paused_run(child_id)
    result = await resume_loop(child, "Continue the original review")
    assert result.status == "completed"
    summary = await executor.finalize_run(child.state, child.harness, result, child.llm,
        depth=child.state.depth, sub_run_id=child.state.sub_run_id)
    assert summary["status"] == "completed"
    return summary


@pytest.mark.asyncio
async def test_process_loss_collects_original_native_review_and_is_idempotent(tmp_path, monkeypatch):
    parent, harness, child_id, attempt, _, reviewer = await _paused_review(tmp_path, monkeypatch)
    await _finish_child_only(child_id)
    reviewer_turns = reviewer.turns
    clear_all()
    reopened = State.reopen("writing", parent.root.parent, parent.run_id, session_id="review-session",
                            project_worktree=parent.project_worktree)
    messages, _ = load_messages_checkpoint(reopened)
    # Crash after report commit but before the parent's receipt checkpoint.
    recovered = await child_dispatch.restore_paused_child(reopened, CALL_ID, child_id)
    assert recovered["result"]["subject_artifact_id"] == attempt["subject_artifact_id"]
    second = State.reopen("writing", parent.root.parent, parent.run_id, session_id="review-session",
                          project_worktree=parent.project_worktree)
    messages, _ = load_messages_checkpoint(second)
    for _ in range(2):
        again = await child_dispatch.restore_paused_child(second, CALL_ID, child_id)
        assert again["result"]["critique_artifact_id"] == recovered["result"]["critique_artifact_id"]
    section = next((paper_dir(second) / "manuscript/sections").glob("*.tex"))
    original = section.read_bytes()
    section.write_bytes(original + b"\nchanged after collection, before parent continuation")
    late = await child_dispatch.restore_paused_child(second, CALL_ID, child_id)
    assert late["result"]["status"] == "error"
    assert late["result"]["source_revision"] == attempt["render"]["source_revision"]
    section.write_bytes(original)
    author = _checking_author(second, attempt)
    result = await run_loop(harness, second, messages, author)
    assert result.status == "completed" and author.turns == 1
    assert reviewer.turns == reviewer_turns
    assert len(_events(second, "subagent_call_start")) == 1
    assert len(_events(second, "writing_referee")) == 1


@pytest.mark.asyncio
async def test_frozen_rebuttal_and_native_issue_binding_survive_process_loss(tmp_path, monkeypatch):
    parent, _, child_id, attempt, _, _ = await _paused_review(tmp_path, monkeypatch, with_rebuttal=True)
    subject = parent.read_artifact(attempt["subject_artifact_id"])
    context = subject["metadata"]["revision_context"]
    assert context["required_concern_ids"] == ["C1"]
    frozen = context["author_response"]
    from pathlib import Path
    original_response = Path(frozen["snapshot_path"]).read_bytes()
    Path(frozen["original_path"]).write_text("Later author edits must not rewrite the dispatched response.\n")
    await _finish_child_only(child_id)
    clear_all()
    reopened = State.reopen("writing", parent.root.parent, parent.run_id, session_id="review-session",
                            project_worktree=parent.project_worktree)
    load_messages_checkpoint(reopened)
    recovered = await child_dispatch.restore_paused_child(reopened, CALL_ID, child_id)
    result = recovered["result"]
    assert result["status"] == "success", result
    assert result["revision_review"]["prior_critique"] == context["prior_critique"]
    assert result["revision_review"]["author_response"] == frozen
    assert result["revision_review"]["missing_required"] == []
    assert result["revision_review"]["assessments"][0]["prior_concern_id"] == "C1"
    assert Path(frozen["snapshot_path"]).read_bytes() == original_response
    assert len(_events(reopened, "subagent_call_start")) == 1


@pytest.mark.asyncio
async def test_restarting_a_still_paused_family_waits_then_finishes_the_outer_owner(tmp_path, monkeypatch):
    import core.executor as executor

    parent, harness, child_id, attempt, _, reviewer = await _paused_review(tmp_path, monkeypatch)
    clear_all()
    reopened = State.reopen("writing", parent.root.parent, parent.run_id, session_id="review-session",
                            project_worktree=parent.project_worktree)
    messages, _ = load_messages_checkpoint(reopened)
    author = _checking_author(reopened, attempt)
    restored = await run_loop(harness, reopened, messages, author)
    assert restored.status == "paused"
    assert author.turns == 0 and reviewer.turns == 1
    assert get_paused_run(child_id).parent_run_id == parent.run_id

    async def answer(event):
        assert event.asking_run_id == child_id
        return "Continue the existing scope"

    await drive_pause_chain(ask_fn=answer, finalize_fn=executor.finalize_run)
    assert author.turns == 1
    assert len(_events(reopened, "writing_referee")) == 1
    assert len(_events(reopened, "subagent_call_start")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing_owner", "owner_exception", "wrong_child"])
async def test_outer_recovery_failure_never_returns_raw_child_success(tmp_path, monkeypatch, failure):
    import core.executor as executor
    from core.tool_registry import get_tool

    parent, _, child_id, attempt, _, _ = await _paused_review(tmp_path, monkeypatch)
    if failure == "missing_owner":
        monkeypatch.setattr(get_tool("referee_review"), "interrupted_recovery", None)
    elif failure == "owner_exception":
        async def broken(*args, **kwargs):
            raise RuntimeError("outer owner fixture failure")
        monkeypatch.setattr(get_tool("referee_review"), "interrupted_recovery", broken)
    else:
        parent.hook_state["writing_active_review"]["child_run_id"] = "not-the-original-child"

    class Author:
        async def chat(self, messages, **kwargs):
            receipt = next(json.loads(message.content) for message in reversed(messages)
                           if message.role == "tool" and message.tool_call_id == CALL_ID)
            assert receipt["status"] == "error"
            assert receipt["error_code"] == "outer_tool_recovery_incomplete"
            assert receipt["outer_tool_incomplete"]
            assert receipt["child_run_id"] == child_id
            assert read_json(paper_dir(parent) / "referee_report.json")["status"] == "pending"
            assert not _events(parent, "writing_referee")
            return _response()

    get_paused_run(parent.run_id).llm = Author()

    async def answer(event):
        return "Continue the existing scope"

    await drive_pause_chain(ask_fn=answer, finalize_fn=executor.finalize_run)
    assert len(_events(parent, "subagent_call_start")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["source", "pdf", "pages"])
async def test_restoration_cannot_rebind_the_review_to_later_edits(tmp_path, monkeypatch, changed):
    parent, harness, child_id, attempt, render, _ = await _paused_review(tmp_path, monkeypatch)
    await _finish_child_only(child_id)
    path = {"source": next((paper_dir(parent) / "manuscript/sections").glob("*.tex")),
            "pdf": paper_dir(parent) / "manuscript.pdf", "pages": paper_dir(parent) / "pages.txt"}[changed]
    path.write_bytes(path.read_bytes() + b"\nchanged after original review")
    clear_all()
    reopened = State.reopen("writing", parent.root.parent, parent.run_id, session_id="review-session",
                            project_worktree=parent.project_worktree)
    messages, _ = load_messages_checkpoint(reopened)
    author = _checking_author(reopened, attempt, expected_status="error")
    await run_loop(harness, reopened, messages, author)
    report = read_json(paper_dir(reopened) / "referee_report.json")
    assert report["source_revision"] == render["source_revision"]
    assert report["pdf_sha256"] == render["pdf_sha256"]
    assert report["review_observations"]
    assert len(_events(reopened, "subagent_call_start")) == 1
