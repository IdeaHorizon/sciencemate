"""Real Project forwarding, reviewer tools and native credential admission; no network model."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from core.artifact_provenance import true_producer
from core.ledger import RecordStore, sha256_text
from core.llm import LLMResponse
from core.loader import load_harness
from core.state import State
from nodes.writing.tests.test_author_delivery import _completion, _rendered, _fixture_scoped_review_actions
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_deliver, w_referee
from nodes.writing.tools.w_common import manuscript_dir


def _bound_author(tmp_path):
    from core.bootstrap import bootstrap
    bootstrap()
    fixture = _state(tmp_path)
    project = fixture.project_worktree
    for args in (("init", "-q", "-b", "main"), ("config", "user.name", "Writing integration test"),
                 ("config", "user.email", "writing@example.test"), ("add", "--all"),
                 ("commit", "-q", "-m", "Real paper fixture")):
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)
    author = State.new("writing", tmp_path / "runs", project_id="native-review-test", project_worktree=project)
    # The writer's ordinary run_loop supplies this dispatch capability. The
    # author provider is not exercised here; the complete reviewer path is.
    author.hook_state["_callable_nodes"] = list(load_harness("writing").callable_nodes)
    return author


class _NativeReviewerScript:
    """Return tool calls to the ordinary agent loop; execute none outside it."""
    model = "scripted-no-network"

    def __init__(self, author):
        self.author = author
        self.subject_before = None
        self.subject_id = None
        self.step = 0
        self.compose_step = 0
        self.source = ""
        self.source_path = None
        self.source_next_offset = None
        self.saw_truncation = False
        self.seen_tools = set()

    def _call(self, tool_name, **arguments):
        self.step += 1
        return LLMResponse(content="", tool_calls=[{"id": f"native-{self.step}", "type": "function",
            "function": {"name": tool_name, "arguments": json.dumps(arguments)}}], finish_reason="tool_calls", usage={"total_tokens": 1})

    async def chat(self, messages, **kwargs):
        self.seen_tools.update((tool.get("function") or {}).get("name") for tool in kwargs.get("tools") or [])
        if self.subject_id is None:
            self.subject_id = self.author.hook_state["writing_active_review"]["subject_artifact_id"]
            self.subject_before = self.author.read_artifact(self.subject_id)
            return self._call("read_artifact", artifact_id=self.subject_id)
        last = next((m for m in reversed(messages) if m.role == "tool"), None)
        result = json.loads(last.content) if last is not None else {}
        if last is not None and last.name == "read_artifact":
            assert result["status"] == "success", result
            self.saw_truncation = bool(result.get("truncated"))
            assert result["artifact"]["content_hash"] == sha256_text(self.subject_before["content"])
            self.source_path = result.get("file_path")
            if self.saw_truncation:
                assert self.source_path, "large read must carry the file path for the full source"
                return self._call("read_writing_source", path=self.source_path, offset=0, max_chars=60000)
            self.source = result["artifact"]["content"]
            assert self.source == self.subject_before["content"]
        if last is not None and last.name in {"read_writing_source", "read_tool_result"}:
            assert result["status"] == "success", result
            if last.name == "read_writing_source":
                self.source_next_offset = result.get("source_next_offset", result.get("next_offset"))
            page = result.get("result_page", result)
            self.source += page["content"]
            if page.get("result_ref") and page["next_offset"] is not None:
                assert page["field"] == "content"
                return self._call("read_tool_result", result_ref=page["result_ref"],
                                  field=page["field"], offset=page["next_offset"])
            if self.source_next_offset is not None:
                return self._call("read_writing_source", path=self.source_path,
                                  offset=self.source_next_offset, max_chars=60000)
            assert self.source == self.subject_before["content"], "all original source bytes are read, including the end"
            self.compose_step = 0
        actions = [
            {"action": "set_verdict", "verdict": "approve", "summary": "Native integration fixture review", "confidence": 0.9},
            {"action": "set_scores", "scores": {key: 4 for key in w_deliver.SCORE_DIMENSIONS}},
            *_fixture_scoped_review_actions(self.subject_id, self.subject_before),
            {"action": "set_recommended_action", "recommended_action": "proceed"},
            {"action": "finalize", "name": "shared_project_review", "artifact_under_review": self.subject_id, "source_node_type": "writing"},
        ]
        if self.compose_step < len(actions):
            action = actions[self.compose_step]
            self.compose_step += 1
            return self._call("compose_review_critique", **action)
        return LLMResponse(content="Review recorded.", tool_calls=[], finish_reason="stop", usage={"total_tokens": 1})


@pytest.mark.parametrize("restore_old_default", [False, True])
def test_actual_reviewer_dispatch_reads_shared_snapshot_without_copy_or_truncating_its_binding(
    tmp_path, monkeypatch, restore_old_default,
):
    author = _bound_author(tmp_path)
    if restore_old_default:
        from core import callee_policy
        from core.conversation_store import restore_snapshot, state_snapshot
        from core.harness import NodeHarness

        del author.hook_state["_callable_nodes"]
        old_harness = NodeHarness(node_type="writing", version="1.0",
                                  system_prompt="Write", callable_nodes=["postprocess"])
        callee_policy.bind(author, old_harness)
        checkpoint = json.loads(json.dumps(state_snapshot(author)))
        author = State.reopen("writing", author.root.parent, author.run_id,
                              project_id=author.project_id, project_worktree=author.project_worktree)
        restore_snapshot(author, checkpoint)
        callee_policy.bind(author, load_harness("writing"))
    section = manuscript_dir(author) / "sections" / "results.tex"
    section.write_text(section.read_text() + "\n" + "source-body " * 3000 + "\nEND_OF_FULL_SOURCE\n")
    with section.open("a") as source:
        source.write(r"""
        \begin{table}\begin{tabular}{lrr}
        group & rate range & cases with rate $>0.5$ \\
        a & 0.10--0.25 & 2/2 \\ b & 0.80--0.90 & 2/2 \\
        \end{tabular}\label{tab:rates}\end{table}
        """)
    render = _rendered(author)
    script = _NativeReviewerScript(author)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    # The real wrapper calls the real run_node tool, execute_node, agent loop,
    # ordinary read tools and typed composer. Only the provider is scripted.
    result = asyncio.run(w_referee._referee_review(author))
    assert result["status"] == "success", result
    assert not result["review_observations"], result
    assert script.saw_truncation and "END_OF_FULL_SOURCE" in script.source
    assert "execute_python" in script.seen_tools
    snapshot = author.read_artifact(result["subject_artifact_id"])
    assert "table_threshold_questions" not in render
    discrepancy, = snapshot["metadata"]["render_binding"]["table_threshold_questions"]
    assert (discrepancy["label"], discrepancy["row"], discrepancy["implied"]) == ("tab:rates", "a", "0/2")
    assert (snapshot["version"], snapshot["content_hash"], snapshot["provenance"], snapshot["content"]) == (
        script.subject_before["version"], script.subject_before["content_hash"],
        script.subject_before["provenance"], script.subject_before["content"])
    from nodes.writing.agent_loop import _restore_followup_opinion
    from core.llm import LLMMessage
    messages = [LLMMessage(role="user", content="Coordinator suggests a local change.")]
    _restore_followup_opinion(author, messages, {"owner_digest": "original"})
    assert messages[0].content == "Coordinator suggests a local change."
    assert messages[-1].context_slot == "writing-opinion:original"
    assert result["critique_artifact_id"] in messages[-1].content
    assert render["pdf_sha256"].removeprefix("sha256:") in messages[-1].content
    child_id = result["reviewer_run_id"]
    child_root = author.root.parent / child_id
    events = [json.loads(line) for line in (child_root / "transcript.jsonl").read_text().splitlines()]
    assert any(event.get("event") == "forwarded_inputs_recorded" and event["artifact_ids"] == [result["subject_artifact_id"]] for event in events)
    critique = author.read_artifact(result["critique_artifact_id"])
    assert true_producer(critique) == ("_reviewer", child_id)
    assert author.find_artifact_path(result["critique_artifact_id"]).is_relative_to(author.project_worktree / "reviews")
    assert RecordStore(child_root / "artifacts", child_root / "records.jsonl").head(result["critique_artifact_id"]) is None
    assert RecordStore(child_root / "artifacts", child_root / "records.jsonl").head(result["subject_artifact_id"]) is None
    assert Path(script.source_path).resolve() == author.find_artifact_path(result["subject_artifact_id"]).resolve()
    subject = json.loads(critique["content"])["review_subject"]
    assert subject["content_hash"] == sha256_text(snapshot["content"])
    assert subject["version"] == snapshot["version"]
    assert subject["pdf_variant_sha256"]["primary"] == render["pdf_sha256"].removeprefix("sha256:")
    submitted = asyncio.run(w_deliver._submit_manuscript(author))
    assert submitted["status"] == "success"
    assert any("unverified" in gap for gap in submitted["known_gaps"])
    # The real dispatch above exercises text/source access only; it must not
    # acquire a visual credential from the scripted provider's approving words.
    submitted = asyncio.run(w_deliver._submit_manuscript(author, quality_status="draft",
                                                       reason="Source review complete; real visual inspection unavailable in this contract fixture."))
    assert submitted["status"] == "success", submitted
    assert "task_outcome" not in _completion(author)
    # Editing the convenience report to name a different real child cannot
    # transfer that child's authority to the existing shared credential.
    other = State.new("_reviewer", author.root.parent, project_worktree=author.project_worktree)
    report_path = author.workspace_root / "referee_report.json"
    report = json.loads(report_path.read_text())
    report["reviewer_run_id"] = other.run_id
    report_path.write_text(json.dumps(report))
    errors = asyncio.run(w_deliver.review_binding_errors(author, report, render))
    assert any("producer" in error for error in errors)
    # An explicit partial draft still finishes; the tampered cache cannot turn
    # its source review into a valid ready credential.
    assert "task_outcome" not in _completion(author)
    rejected = asyncio.run(w_deliver._submit_manuscript(author))
    assert rejected["status"] == "success"
    assert any("producer" in gap for gap in rejected["known_gaps"])
    assert "native_review" not in author.read_artifact(rejected["artifact"]["id"])["metadata"]


async def _shared_credential(author):
    from nodes._reviewer.tools.critique_builder import _compose_review_critique as compose
    render = _rendered(author)
    subject = author.save_artifact("manuscript", "shared_subject", "Entire source", metadata={
        "pdf_path": render["pdf_path"], "source_revision": render["source_revision"], "deliverable": False})
    reviewer = State.new("_reviewer", author.root.parent, project_worktree=author.project_worktree)
    await compose(reviewer, "set_verdict", verdict="approve", summary="Shared credential")
    await compose(reviewer, "set_scores", scores={key: 4 for key in w_deliver.SCORE_DIMENSIONS})
    await compose(reviewer, "set_recommended_action", recommended_action="proceed")
    saved = await compose(reviewer, "finalize", name="shared_test", artifact_under_review=subject["id"], source_node_type="writing")
    assert saved["status"] == "success", saved
    return subject, reviewer, saved["artifact_id"]


def test_shared_credential_rejects_different_child_subject_and_changed_actual_bytes(tmp_path):
    author = _bound_author(tmp_path)
    subject, reviewer, critique_id = asyncio.run(_shared_credential(author))
    assert asyncio.run(w_deliver.read_native_critique(author, reviewer.run_id, critique_id, subject["id"]))["status"] == "success"
    other = State.new("_reviewer", author.root.parent, project_worktree=author.project_worktree)
    wrong_child = asyncio.run(w_deliver.read_native_critique(author, other.run_id, critique_id, subject["id"]))
    assert wrong_child["status"] == "error" and "producer" in wrong_child["error"]
    wrong_subject = asyncio.run(w_deliver.read_native_critique(author, reviewer.run_id, critique_id, "manuscript__other"))
    assert wrong_subject["status"] == "error" and "审读对象" in wrong_subject["error"]
    path = author.find_artifact_path(critique_id)
    path.write_text(path.read_text() + "\nchanged outside native composer")
    changed = asyncio.run(w_deliver.read_native_critique(author, reviewer.run_id, critique_id, subject["id"]))
    assert changed["status"] == "error" and "content_hash" in changed["error"]
