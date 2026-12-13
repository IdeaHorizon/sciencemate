"""The submitted human request and the coordinator's assignment have separate owners."""
import pytest

import chat
from core.loader import load_harness
from core.research_intake import record_human_input, record_intake, render_intake_section, session_human_requests
from core.research_situation import compute_situation
from core.state import State
from nodes.writing.work_owner import accept_owner, continuation_inputs, direct_session_assignment
from tests.test_small_delegation_inputs import parent


@pytest.mark.asyncio
async def test_composer_repeating_a_previous_request_after_an_intervening_one_rebinds_the_current_goal(tmp_path, monkeypatch):
    state = parent(tmp_path)
    edit = "Resume the same author. Correct the actual paper."
    read = "Only read the signed opinion. Make no edits."
    foreign = "Unrelated project session."
    messages = []
    observed = []

    async def inspect(harness, state, current, llm):
        turning = session_human_requests(state)[-1]["text"]
        assert compute_situation(state).goal == turning
        assert turning in current[0].content.split("### 本次用户请求", 1)[1]
        assert foreign not in current[0].content
        observed.append((turning, dict(state.hook_state["human_intake_ref"])))

    monkeypatch.setattr(chat, "run_loop", inspect)
    for text in (edit, read, edit, read):
        await chat._run_one_turn_raw(state, load_harness("_orchestrator"), messages, None, text)
        record_intake(state.project_root, foreign, session_id="separate-session")
    assert [text for text, _ in observed] == [edit, read, edit, read]
    assert len({row["index"] for _, row in observed}) == 4
    assert [row["text"] for row in session_human_requests(state)] == [edit, read, edit, read]
    pinned = observed[1][1]
    child = State.new("analysis", tmp_path / "runs", project_id=state.project_id, session_id=state.session_id)
    child.hook_state["human_intake_ref"] = pinned
    assert compute_situation(child).goal == read
    assert len(session_human_requests(child)) == 2
    assert foreign not in render_intake_section(child.project_root, child.session_id, request=pinned)
    child.hook_state["human_intake_ref"] = {**pinned, "index": -100}
    assert compute_situation(child).goal is None


def test_resumed_owner_gets_the_actual_task_and_the_human_words_have_independent_provenance(tmp_path):
    host = parent(tmp_path)
    author = State.new("writing", tmp_path / "runs", project_id=host.project_id, session_id=host.session_id)
    record_human_input(host, "Prepare a paper and submit an editable project.")
    plan = {"scope": "complete_manuscript", "brief_source": "session_request"}
    accept_owner(author, {"task": "Prepare original paper.", "writing_work": plan})
    for human, delegated in (
        ("Only inspect the review.", "Report the reviewed subject. Do not modify it."),
        ("Resume substantive revision.", "Revise the inference in the original author project."),
        ("Only inspect the review.", "Return the verified opinion; do not edit the paper."),
    ):
        record_human_input(host, human)
        current = direct_session_assignment(host, {"task": delegated, "writing_work": plan}, resumed=True)
        assert current["session_request"] == {**host.hook_state["human_intake_ref"], "source": "user"}
        assert current["task_source"] == "orchestrator"
        delta = continuation_inputs(author, current)["writing_revision_delta"]
        assert delta["task"] == delegated
        assert delegated not in [row["text"] for row in session_human_requests(host)]


def test_forwarded_question_survives_later_dispatch_only_for_its_assignment_and_role(tmp_path):
    from core.research_intake import forwarded_questions_for, record_forwarded_question, render_intake_section
    host = State.new("_orchestrator", tmp_path / "runs", session_id="same")
    host.project_root = tmp_path
    host.submission_id = "first"
    record_human_input(host, "Compare sea ice estimates.")
    ref = host.hook_state["human_intake_ref"]
    for role in ("analysis", "analysis"):
        record_forwarded_question(host, "m1", "What remains after removing the trend?", role)
    def material(role, binding=ref):
        return render_intake_section(tmp_path, "same", request=binding, role=role)
    assert material("analysis").count("[m1]") == 1
    assert "[m1]" in material("_orchestrator") and "[m1]" not in material("_reviewer")
    child = State.new("analysis", tmp_path / "runs", session_id="same")
    child.project_root = tmp_path
    child.hook_state["human_intake_ref"] = dict(ref)
    assert [r["id"] for r in forwarded_questions_for(child)] == ["m1"]
    child.session_id = "different"
    assert not forwarded_questions_for(child)
    host.submission_id = "next"
    record_human_input(host, "Compare sea ice estimates.")
    assert "[m1]" not in material("analysis", host.hook_state["human_intake_ref"])
