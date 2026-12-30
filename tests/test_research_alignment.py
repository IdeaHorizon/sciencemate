"""Scope review is attached to the delivered revision and the actual human intake."""
import json
from types import SimpleNamespace

import pytest

from core.coordinator_turn import completed, current, record
from core.llm import LLMResponse
from core.research_alignment import settle
from core.research_intake import record_forwarded_question, record_human_input, record_intake


class Review:
    def __init__(self, *answers, change=None):
        self.answers = iter(answers)
        self.prompts = []
        self.change = change

    def spawn_silent(self):
        return self

    async def chat(self, messages, **kwargs):
        assert kwargs["tools"] is None and kwargs["_no_cache"]
        self.prompts.append(json.loads(messages[-1].content))
        if self.change:
            self.change()
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        if answer in {"aligned", "drift", "partial", "interim", "uncertain"}:
            answer = json.dumps({"verdict": answer, "reason": "Checked the requested metric."})
        return LLMResponse(content=answer, tool_calls=[], finish_reason="stop", usage={"total_tokens": 13})


@pytest.fixture
def worker(tmp_path):
    ws = tmp_path / "work"
    (ws / "paper").mkdir(parents=True)
    state = SimpleNamespace(session_id="one", submission_id="first", run_id="job", project_root=tmp_path,
                            project_worktree=ws, node_type="_orchestrator", tokens_used=0,
                            hook_state={"_conversation_workspace": "A"}, events=[])
    state.append_transcript = lambda event, **kw: state.events.append((event, kw))
    record_intake(tmp_path, "Another conversation", session_id="two", workspace="A")
    record_intake(tmp_path, "Another study", session_id="one", workspace="B")
    record_human_input(state, "North, MAE at 24h.")
    state.submission_id = "next"
    record_human_input(state, "Use RMSE instead.")
    record_forwarded_question(state, "msg", "Actually forecast at 48h.", "_orchestrator")
    record_forwarded_question(state, "msg", "Actually forecast at 48h.", "writing")
    record(state, SimpleNamespace(status="completed", terminal_cause="model_finished", tool_calls=[
        {"name": "run_node", "args": {"task": "Worker suggests South"}},
    ]))
    return state


@pytest.mark.asyncio
async def test_session_workspace_intake_is_chronological_and_excludes_future_inputs(worker):
    record_intake(worker.project_root, "Next request", session_id="one", workspace="A")
    llm = Review("interim")
    assert await settle(worker, llm, "completed", "The plan") == ("completed", "The plan")
    [payload] = llm.prompts
    assert payload["human"] == ["North, MAE at 24h.", "Use RMSE instead.", "Actually forecast at 48h."]
    assert payload["dispatches"] == ["Worker suggests South"]
    assert worker.tokens_used == 13 and completed(worker)


@pytest.mark.asyncio
async def test_worker_disclaimer_cannot_turn_wrong_paper_into_success(worker, monkeypatch):
    pdf = worker.project_worktree / "paper/manuscript.pdf"
    pdf.write_bytes(b"pdf bytes")
    monkeypatch.setattr("core.research_alignment._read", lambda _, raw: "Unrelated FNO manuscript")
    llm = Review("drift")
    status, reply = await settle(worker, llm, "completed",
                                "Delivered as requested despite mismatch. [paper](paper/manuscript.pdf) "
                                "[zip](paper/source.zip)")
    [prompt] = llm.prompts
    assert prompt["files"][0]["excerpt"] == "Unrelated FNO manuscript"
    assert "reply" not in prompt and "dispatches" not in prompt
    assert status == "incomplete" and "Delivered" not in reply
    assert "paper/manuscript.pdf" in reply and "paper/source.zip" in reply
    assert current(worker)["cause"] == "research_alignment_drift" and not completed(worker)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,expected", [("aligned", "completed"), ("partial", "incomplete")])
async def test_topic_match_still_requires_the_requested_experiment(worker, monkeypatch, outcome, expected):
    (worker.project_worktree / "paper/test.pdf").write_bytes(b"paper")
    monkeypatch.setattr("core.research_alignment._read", lambda *_: "North RMSE 48h")
    llm = Review("aligned", outcome)
    status, reply = await settle(worker, llm, "completed", "[paper](paper/test.pdf)")
    assert status == expected and worker.tokens_used == 26
    assert llm.prompts[1]["reply"] == "[paper](paper/test.pdf)"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["", "{}", '{"verdict":"aligned","verdict":"aligned","reason":"x"}',
                                     "uncertain", TimeoutError("secret"), "partial", "invalid"])
async def test_unverified_completion_is_not_published(worker, answer):
    status, reply = await settle(worker, Review(answer), "completed", "Research completed!")
    assert status == "incomplete" and not completed(worker)
    assert "secret" not in reply and "Research completed!" not in reply


@pytest.mark.asyncio
async def test_direction_review_precedes_file_mutation_and_allows_correction(worker):
    from core.research_alignment import before_write

    file = {"path": "project/notes/metric.md", "content": "Q71 RMSE"}
    reviewer = Review("drift", "aligned", "interim", TimeoutError())
    assert await before_write(worker, reviewer, "write_file", file) is None
    worker.hook_state["_assignment_study"] = {
        "direction_changes": ["Switch to RMSE", "Restore MAE"]
    }
    refused = await before_write(worker, reviewer, "write_file", file)
    assert refused["executed"] is False and refused["latest_amendment"] == "Restore MAE"
    assert reviewer.prompts[0]["proposal"] == file
    assert await before_write(worker, reviewer, "write_file", dict(file, content="Q71 MAE")) is None
    edit = {"path": file["path"], "new_string": "Temporary comparison with RMSE"}
    assert await before_write(worker, reviewer, "edit_file", edit) is None
    assert (await before_write(worker, reviewer, "edit_file", edit))["executed"] is False
    assert not (worker.project_worktree / "notes/metric.md").exists()


@pytest.mark.asyncio
async def test_unlinked_written_output_is_checked_against_intake_and_digest(worker):
    from shared.tools.builtin import _write_observed_file

    ws = worker.project_worktree
    (ws / "notes").mkdir()
    target = ws / "notes/metric.md"
    worker.hook_state["_assignment_study"] = {"direction_changes": ["Switch to RMSE"]}
    record_forwarded_question(
        worker, "latest", "Save the metric to project/notes/metric.md", "writing"
    )
    record(
        worker, SimpleNamespace(status="completed", terminal_cause="model_finished", tool_calls=[])
    )
    _write_observed_file(worker, target, b"Q71 RMSE")
    _write_observed_file(worker, ws / "notes/draft.md", b"not submitted")
    llm = Review("aligned")
    assert await settle(worker, llm, "completed", "Saved.") == ("completed", "Saved.")
    [submitted] = llm.prompts[0]["files"]
    assert submitted["written_this_turn"] and submitted["excerpt"] == "Q71 RMSE"
    assert llm.prompts[0]["study"]["direction_changes"] == ["Switch to RMSE"]
    target.write_text("Q17 MAE")
    assert (await settle(worker, llm, "completed", "Saved."))[0] == "incomplete"
    assert len(llm.prompts) == 1


@pytest.mark.asyncio
async def test_verify_and_present_tool_links_from_the_bound_study_only(worker):
    ws = worker.project_worktree
    (ws / "notes").mkdir()
    (ws / "notes/protocol.md").write_text("Q17, RMSE")
    (worker.project_root / "protocol.md").write_text("Q71, MAE")
    (ws / "notes/other.md").symlink_to(worker.project_root / "protocol.md")
    llm = Review("aligned")
    reply = (
        "[study](project/notes/protocol.md) [other](project/notes/other.md) "
        "[outside](project/../protocol.md) [external](https://example.org/project/notes/protocol.md)"
    )
    status, answer = await settle(worker, llm, "completed", reply)
    assert status == "completed"
    assert answer == reply
    evidence = {row["path"]: row.get("excerpt") for row in llm.prompts[0]["files"]}
    assert evidence["project/notes/protocol.md"] == "Q17, RMSE"
    assert "Q71" not in str(evidence)


@pytest.mark.asyncio
async def test_unreadable_and_untrusted_paths_are_not_topic_evidence(worker):
    ws = worker.project_worktree
    secret = worker.project_root / "private.md"
    secret.write_text("DO NOT SEND")
    (ws / "copy.md").symlink_to(secret)
    (ws / "paper/bad.pdf").write_text("This isn't a paper.")
    llm = Review("aligned")
    status, _ = await settle(worker, llm, "completed",
        "[outside](../private.md) [other](copy.md) [file](paper/bad.pdf)")
    assert status == "incomplete"
    assert llm.prompts[0]["files"] == [{"path": "paper/bad.pdf", "unreadable": True}]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["file", "human"])
async def test_a_review_is_not_transferable_across_edits_or_steering(worker, change):
    path = worker.project_worktree / "plan.md"
    path.write_text("North RMSE 48h")
    def edit():
        if change == "file":
            path.write_text("Replaced with old plan")
        else:
            record_forwarded_question(worker, "next", "Return to MAE", "_orchestrator")
    status, _ = await settle(worker, Review("aligned", change=edit), "completed", "[Plan](plan.md)")
    assert status == "incomplete" and not completed(worker)


@pytest.mark.asyncio
async def test_no_review_of_nonterminal_or_out_of_scope_work(worker):
    llm = Review()
    for status in ["paused", "incomplete", "cancelled", "failed"]:
        assert await settle(worker, llm, status, "saved") == (status, "saved")
    current(worker)["observation"] = {"external": True}
    assert await settle(worker, llm, "completed", "waiting") == ("completed", "waiting")
    current(worker).pop("observation")
    worker.hook_state.pop("_conversation_workspace")
    assert await settle(worker, llm, "completed", "ok") == ("completed", "ok")
    assert not llm.prompts


@pytest.mark.asyncio
async def test_long_history_selects_verbatim_changes_and_never_accepts_generated_instructions(worker):
    from core.research_alignment import _brief
    turns = ["Original study", "Redirect", *(str(i) * 6000 for i in range(9)), "Continue"]
    selected = await _brief(worker, Review("[1]", "[]"), turns)
    assert selected == [*turns[:2], *turns[-3:]]
    for invalid in ["[true]", "[1245]", '["not a human instruction"]']:
        with pytest.raises(ValueError):
            await _brief(worker, Review(invalid), turns)


def test_parallel_dispatch_includes_only_bounded_task_descriptions(worker):
    worker.hook_state.pop("coordinator_turn")
    record(worker, SimpleNamespace(status="completed", terminal_cause="model_finished", tool_calls=[
        {"name": "run_nodes_parallel", "args": {"jobs": [
            {"task": "first", "irrelevant": "private"}, {"node_inputs": {"research_question": "second"}},
        ]}},
    ]))
    assert worker.hook_state["_assignment_dispatches"][-2:] == ["first", "second"]


def test_repeat_after_steering_restores_the_original_instruction_without_losing_history(worker):
    from core.research_alignment import _human
    # A retry with the same submission id must not duplicate the instruction.
    record_human_input(worker, "Use RMSE instead.")
    assert _human(worker)[-1] == "Actually forecast at 48h."
    worker.submission_id = "revert"
    record_human_input(worker, "Use RMSE instead.")
    worker.submission_id = "resume"
    record_human_input(worker, "Continue")
    assert _human(worker)[-3:] == ["Actually forecast at 48h.", "Use RMSE instead.", "Continue"]
