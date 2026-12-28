"""A question about existing evidence is not an instruction to publish every lookup."""
import json
import subprocess

import pytest

from core import coordinator_answer as answer
from core.llm import LLMMessage, LLMResponse, framework_notice, opening_system_prompt
from core.loader import load_harness
from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
from tests.test_orchestrator_speaks_before_dispatching import _state


def receipt(**values):
    payload = dict(status="success", stdout_tail="place,total,early,late\n" + "C,24,14,21\n" * 20)
    return LLMMessage("tool", json.dumps({**payload, **values}), name="run_bash", tool_call_id="observe")


@pytest.mark.asyncio
async def test_only_observed_lookups_and_the_current_question_influence_answer_scope(tmp_path):
    state = _state(tmp_path)
    history = [opening_system_prompt("system"), LLMMessage("user", "上轮的问题"),
               LLMMessage("assistant", "old"), LLMMessage("user", "可以举一个例子吗？"),
               receipt(status="error"), receipt(), framework_notice("内部材料")]
    ctx = HookContext(load_harness("_orchestrator"), state, history, 2)
    hooks = list_hooks(["answer_after_lookup"])
    for _ in range(2):
        history.extend(await run_on_turn_start(hooks, ctx))
        slot, = [m for m in history if m.context_slot == "answer_after_lookup"]
        assert slot.origin == "framework"
        assert "可以举一个例子吗" in slot.content and "上轮" not in slot.content
        assert "内部材料" not in slot.content and "C,24" not in slot.content
    assert answer.can_read_back(state, history)
    history.append(LLMMessage("user", "改为写长文"))
    assert not await run_on_turn_start(hooks, ctx)
    assert not answer.can_read_back(state, history)
    history.append(receipt(publication_status="published"))
    assert not answer.after_lookup(ctx)
    history[-1] = LLMMessage("tool", "x" * 500, name="run_node")
    assert not answer.after_lookup(ctx)


def test_no_retry_on_tool_calls_contracts_short_answers_or_missing_time(tmp_path):
    state = _state(tmp_path)
    question = [LLMMessage("user", "What does the comparison mean?"),
                framework_notice("history")]
    question[-1].context_slot = "answer_after_lookup"
    assert answer.can_read_back(state, question)
    from tests.test_research_deadline import contract
    state.research_deadline = contract(15)
    assert not answer.can_read_back(state, question)
    for body in ("简短答复", '{"value":"' + "x" * 1200 + '"}', "```\n" + "x" * 1200 + "\n```"):
        assert not answer.read_back(LLMResponse(body, [], "stop", {}))
    for override in (dict(tool_calls=[{"id": "call"}]), dict(refusal="refused"), dict(protocol_leak=True),
                     dict(finish_reason="length")):
        payload = dict(content="a" * 1200, tool_calls=[], finish_reason="stop", usage={})
        assert not answer.read_back(LLMResponse(**{**payload, **override}))


@pytest.mark.asyncio
async def test_one_coordinator_edit_no_draft_stream_or_second_loop(tmp_path):
    import chat

    state = _state(tmp_path)
    state.project_worktree = tmp_path / "project"
    state.project_worktree.mkdir()
    (state.project_worktree / "stats.csv").write_text("a,b,c,d\n" + "xx,30,0,14\n" * 30)
    for cmd in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@localhost",
                                               "commit", "-qm", "inputs"]):
        subprocess.run(["git", *cmd], cwd=state.project_worktree, check=True)
    history = [opening_system_prompt("test")]
    outgoing = []
    requests = []
    draft = "One fact was buried under all this detail.\n\n" * 24
    final = "Only one boat arrived."
    call = dict(id="lookup", type="function", function=dict(
        name="read_file", arguments=json.dumps({"path": "stats.csv"})))

    class Client:
        stream_display = staticmethod(outgoing.append)

        async def chat(self, messages, **kwargs):
            requests.append(tuple(messages))
            if len(requests) == 1:
                return LLMResponse("", [call], "tool_calls", {})
            text = draft if len(requests) == 2 else final
            self.stream_display(text)
            return LLMResponse(text, [], "stop", {})

    result = await chat._run_one_turn_raw(
        state, load_harness("_orchestrator"), history, Client(), "How many boats arrived?"
    )
    assert len(requests) == 3 and result.final_text == final
    assert outgoing == [final]
    events = [json.loads(row) for row in state.transcript_path.read_text().splitlines()]
    assert [e["content"] for e in events if e.get("answer_draft")] == [draft]
    assert sum(e.get("reason") == "answer_readback" for e in events) == 1
    assert any(m.content == draft for m in requests[-1])
    assert not any(m.content == draft for m in history)
