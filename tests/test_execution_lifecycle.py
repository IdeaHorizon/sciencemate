"""Observable interruption: real process cleanup, revoked offers, resume and restart."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

import platform_runtime
from core import cancellation
from core.bootstrap import bootstrap
from core.conversation_store import load_conversation
from core.harness import NodeHarness
from core.llm import LLMClient, LLMMessage, LLMResponse
from core.pause import clear_all, get_deepest_paused
from core.state import State
from shared.lib.cancellable_subprocess import spawn_and_wait


@pytest.fixture(autouse=True)
def registry():
    bootstrap()
    clear_all()
    yield
    clear_all()


class Answers:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.seen = []

    async def chat(self, messages, **kwargs):
        self.seen.append(list(messages))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def answer(text="done"):
    return LLMResponse(content=text, tool_calls=[], finish_reason="stop", usage={})


def call(name, args):
    return LLMResponse(
        content=None,
        finish_reason="tool_calls",
        usage={},
        tool_calls=[
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    )


def session(tmp_path, client, tools=()):
    instance = platform_runtime.PlatformSession(
        dict(
            request_id="init",
            tenant_id="tenant",
            project_id="project",
            session_id="session",
            home_dir=tmp_path,
        ),
        lambda *a, **kw: None,
        llm=client,
    )
    instance.base_dir = tmp_path / "runs"
    instance.state = State.new(node_type="_orchestrator", base_dir=instance.base_dir)
    instance.harness = NodeHarness(
        node_type="_orchestrator", system_prompt="test", tools=list(tools), max_turns=5
    )
    instance.messages = [LLMMessage(role="system", content="test")]
    instance.client = client
    instance._app_binding = {"run_id": "run-1"}
    return instance


async def stop(instance, run_id="run-1"):
    await platform_runtime._handle_management_op(
        instance, "stop", {"author": "user", "run_id": run_id}, "interrupt-1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("subagent,background,unattended", [
    (False, False, False), (True, False, False), (True, True, False), (True, True, True),
])
async def test_stop_terminates_a_real_command_and_continue_keeps_the_session(
    tmp_path, monkeypatch, subagent, background, unattended
):
    from core.tool_registry import ToolDefinition, register_tool

    marker = tmp_path / "started"
    finished = tmp_path / "should-not-exist"

    async def command(*, state, **kwargs):
        code = (
            f"from pathlib import Path;import time;Path({str(marker)!r}).touch();"
            f"time.sleep(20);Path({str(finished)!r}).touch()"
        )
        result = await spawn_and_wait(sys.executable, "-c", code, state=state, timeout=30)
        return {"status": result[0]}

    register_tool(
        ToolDefinition(
            "lifecycle_command", "test owned command", {"type": "object", "properties": {}}
        ),
        command,
    )
    if subagent:
        from core import executor, loader
        from core import llm as llm_module

        child_harness = NodeHarness(
            node_type="literature", system_prompt="child", tools=["lifecycle_command"], max_turns=3
        )
        original_loader = loader.load_harness

        def load(node_type, *args, **kwargs):
            return (
                child_harness
                if node_type == "literature"
                else original_loader(node_type, *args, **kwargs)
            )

        monkeypatch.setattr(loader, "load_harness", load)
        monkeypatch.setattr(executor, "load_harness", load)
        child_client = Answers(call("lifecycle_command", {}))
        monkeypatch.setattr(llm_module, "LLMClient", lambda *a, **kw: child_client)
        client = Answers(
            call(
                "run_node",
                {
                    "node_type": "literature",
                    "background": background,
                    "user_note": "run the owned command",
                    "node_inputs": {"research_question": "test owned execution"},
                },
            ),
            *([answer("waiting for child")] if background else []),
            answer("continued"),
        )
        instance = session(tmp_path, client, ["run_node"])
        instance.harness.callable_nodes = ["literature"]
    else:
        client = Answers(call("lifecycle_command", {}), answer("continued"))
        instance = session(tmp_path, client, ["lifecycle_command"])
    original_state = instance.state
    run = instance.run_unattended if unattended else instance.turn
    running = asyncio.create_task(run("first", "do work"))
    for _ in range(300):
        if marker.exists():
            break
        await asyncio.sleep(0.01)
    assert marker.exists(), "the command must really have started"
    await stop(instance)
    result = await asyncio.wait_for(running, 3)
    assert result["status"] == "cancelled"
    assert not finished.exists()
    ends = [json.loads(line) for line in instance.state.transcript_path.read_text().splitlines()
            if json.loads(line).get("event") == "run_end"]
    assert [event["status"] for event in ends] == ["cancelled"]
    assert not instance.state.execution.children
    if subagent:
        summaries = [
            json.loads(path.read_text()) for path in instance.base_dir.rglob("summary.json")
        ]
        assert any(
            s.get("node_type") == "literature" and s.get("status") == "cancelled" for s in summaries
        )
    old_execution = instance.state.execution
    result = await instance.turn("next", "continue")
    assert result["status"] == "completed"
    assert instance.state is original_state and instance.client is client
    assert instance.state.execution is not old_execution
    assert old_execution.signal is not None
    assert any(m.content == "do work" for m in client.seen[-1])
    assert any(m.role == "tool" for m in client.seen[-1])


@pytest.mark.asyncio
async def test_stop_revokes_a_real_pending_question_then_accepts_new_work(tmp_path):
    client = Answers(
        call(
            "request_human_input",
            {"question": "Proceed?", "options": ["yes", "no"], "recommended_option_index": 0},
        ),
        answer("continued"),
    )
    instance = session(tmp_path, client, ["request_human_input"])
    result = await instance.turn("first", "ask me")
    assert result["status"] == "paused"
    assert get_deepest_paused() is not None
    await stop(instance)
    assert get_deepest_paused() is None
    before = instance.state.transcript_path.read_text().count('"event": "run_end"')
    await stop(instance)
    assert instance.state.transcript_path.read_text().count('"event": "run_end"') == before
    result = await instance.turn("next", "continue with a different approach")
    assert result["status"] == "completed"
    # The revoked question has a cancellation result, never a fabricated yes.
    tool_results = [json.loads(m.content) for m in client.seen[-1] if m.role == "tool"]
    assert any(r.get("status") == "cancelled" for r in tool_results)


@pytest.mark.asyncio
async def test_failed_owner_joins_background_work_then_allows_same_session_retry(tmp_path):
    client = Answers(RuntimeError("provider failed"), answer("continued"))
    instance = session(tmp_path, client)
    execution = cancellation.begin(instance.state, "first")
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def background():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            cleaned.set()

    execution.create_task(background())
    await started.wait()
    with pytest.raises(RuntimeError, match="provider failed"):
        await instance.turn("first", "do work")
    assert execution.ended == "failed" and cleaned.is_set()
    assert not instance._operation_active
    result = await instance.turn("next", "retry")
    assert result["status"] == "completed"
    assert instance.state.execution is not execution and instance.client is client


@pytest.mark.asyncio
async def test_cleanup_failure_is_not_reported_as_successful_interruption(tmp_path):
    from core.tool_registry import ToolDefinition, register_tool

    started = asyncio.Event()

    async def command(*, state, **kwargs):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            raise RuntimeError("cleanup failed")

    register_tool(ToolDefinition("failing_cleanup", "test", {"type": "object"}), command)
    client = Answers(call("failing_cleanup", {}), answer("continued"))
    instance = session(tmp_path, client, ["failing_cleanup"])
    running = asyncio.create_task(instance.turn("first", "do work"))
    await started.wait()
    await stop(instance)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await asyncio.wait_for(running, 1)
    assert instance.state.execution.ended == "failed"
    assert instance._last_result is None
    result = await instance.turn("next", "retry")
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_stop_settles_a_paused_background_child_and_its_pending_delivery(
    tmp_path, monkeypatch
):
    from core import executor, loader
    from core import llm as llm_module
    from shared.tools import run_node

    child_harness = NodeHarness(
        node_type="literature", system_prompt="child", tools=["request_human_input"], max_turns=3
    )
    original_loader = loader.load_harness

    def load(node_type, *args, **kwargs):
        return (
            child_harness
            if node_type == "literature"
            else original_loader(node_type, *args, **kwargs)
        )

    monkeypatch.setattr(loader, "load_harness", load)
    monkeypatch.setattr(executor, "load_harness", load)
    child_client = Answers(
        call(
            "request_human_input",
            {
                "question": "Proceed?",
                "options": ["yes", "no"],
                "recommended_option_index": 0,
            },
        )
    )
    monkeypatch.setattr(llm_module, "LLMClient", lambda *a, **kw: child_client)
    client = Answers(
        call(
            "run_node",
            {
                "node_type": "literature",
                "background": True,
                "user_note": "ask a question",
                "node_inputs": {"research_question": "test"},
            },
        ),
        answer("waiting for child"),
        answer("continued"),
    )
    instance = session(tmp_path, client, ["run_node"])
    instance.harness.callable_nodes = ["literature"]
    result = await instance.turn("first", "do work")
    assert result["status"] == "paused"
    ctx = get_deepest_paused()
    assert ctx.run_id in run_node._BG_PAUSED_CONTINUATIONS
    # A pending service delivery must not survive revocation of its child.
    instance.state.hook_state["pending_service_results"] = [{"node_type": "literature"}]
    await stop(instance)
    assert get_deepest_paused() is None
    assert ctx.run_id not in run_node._BG_PAUSED_CONTINUATIONS
    assert not instance.state.hook_state["pending_service_results"]
    assert not instance.state.execution.children
    result = await instance.turn("next", "continue")
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_waiting_for_model_admission_is_interruptible(tmp_path, monkeypatch):
    from core import llm_admission

    waiting = asyncio.Event()
    monkeypatch.setenv("HARNESS_LLM_MAX_CONCURRENT", "1")

    def full(*args):
        waiting.set()
        return None, 1

    monkeypatch.setattr(llm_admission, "_try_acquire", full)
    state = State.new(node_type="literature", base_dir=tmp_path)
    cancellation.begin(state)
    client = LLMClient(base_url="http://invalid.test", api_key="test", model="test")

    async def queued():
        with cancellation.bind_run(state):
            await client.chat([LLMMessage(role="user", content="test")])

    task = asyncio.create_task(queued())
    await asyncio.wait_for(waiting.wait(), 1)
    cancellation.request(state, reason="stop", requested_by="user")
    with pytest.raises(cancellation.RunCancelled):
        await asyncio.wait_for(task, 1)


@pytest.mark.asyncio
async def test_interruption_waits_for_owned_cleanup(tmp_path):
    state = State.new(node_type="literature", base_dir=tmp_path)
    cancellation.begin(state)
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def operation():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.03)
            cleaned.set()

    task = asyncio.create_task(cancellation.run(operation(), state=state, where="test"))
    await started.wait()
    cancellation.request(state, reason="stop", requested_by="user")
    with pytest.raises(cancellation.RunCancelled):
        await task
    assert cleaned.is_set()


@pytest.mark.asyncio
async def test_background_ownership_precedes_start_and_stop_leaves_other_trees_alone(tmp_path):
    from contextlib import suppress

    from core.session_driver import SessionFrontend, wait_for_background

    state = State.new(node_type="literature", base_dir=tmp_path / "owned")
    other = State.new(node_type="literature", base_dir=tmp_path / "unrelated")
    execution = cancellation.begin(state)
    unrelated = cancellation.begin(other)
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def operation():
        try:
            started.set()
            await cancellation.run(asyncio.Event().wait(), state=state, where="background")
        finally:
            await asyncio.sleep(0.01)
            cleaned.set()

    task = execution.create_task(operation())
    other_task = unrelated.create_task(asyncio.Event().wait())
    execution.finish("completed")
    # Even before a child State exists, its queued task belongs to the owner.
    assert execution.ended is None and task in execution.pending_tasks
    try:
        await started.wait()
        cancellation.request(state, reason="stop", requested_by="user")
        with suppress(cancellation.RunCancelled):
            await wait_for_background(SessionFrontend(), state)
        await asyncio.wait_for(execution.join_children(), 1)
        assert task.done() and cleaned.is_set() and execution.ended == "cancelled"
        assert not other_task.done() and unrelated.signal is None
    finally:
        other_task.cancel()
        await asyncio.gather(other_task, return_exceptions=True)
        unrelated.finish("completed")


def test_children_born_after_a_stop_inherit_it_and_other_trees_are_untouched():
    parent, other, child = (
        cancellation.Execution(),
        cancellation.Execution(),
        cancellation.Execution(),
    )
    parent.interrupt({"reason": "stop"})
    child.attach(parent)
    assert child.event.is_set() and child.signal == parent.signal
    assert not other.event.is_set()


@pytest.mark.asyncio
async def test_a_late_stop_cannot_interrupt_the_next_execution(tmp_path):
    instance = session(tmp_path, Answers(answer()))
    instance._app_binding = {"run_id": "new-run"}
    with pytest.raises(platform_runtime.RequestError, match="no longer current"):
        await stop(instance, "old-run")
    assert instance.state.execution.signal is None


def test_stop_survives_restart_even_before_a_conversation_checkpoint(tmp_path):
    state = State.new(node_type="_orchestrator", base_dir=tmp_path)
    cancellation.begin(state, "execution-1")
    cancellation.request(state, reason="user stopped", requested_by="user")
    reopened = State.reopen(node_type="_orchestrator", base_dir=tmp_path, run_id=state.run_id)
    reopened.hook_state["continuous_loop"] = True
    load_conversation(reopened)
    assert reopened.execution.signal["reason"] == "user stopped"
    assert reopened.hook_state["continuous_loop"] is False
    old = reopened.execution
    cancellation.begin(reopened, "explicit-next-turn")
    assert reopened.execution.signal is None and old.signal is not None


def test_background_children_keep_their_owner_interruptible_after_foreground_returns():
    parent, child = cancellation.Execution(), cancellation.Execution()
    child.attach(parent)
    parent.finish("completed")
    assert parent.ended is None
    assert parent.interrupt({"reason": "stop background work"})
    assert child.signal is not None
    child.finish("cancelled")
    assert parent.ended == "cancelled"


@pytest.mark.asyncio
async def test_context_failure_settles_the_child_before_returning_to_its_parent(
    tmp_path, monkeypatch
):
    from core import executor

    parent = State.new(node_type="_orchestrator", base_dir=tmp_path / "parent")
    cancellation.begin(parent)

    def broken(*args, **kwargs):
        raise RuntimeError("context assembly failed")

    monkeypatch.setattr(executor, "build_messages", broken)
    with pytest.raises(RuntimeError, match="context assembly failed"):
        await executor.execute_node(
            "literature",
            state_dir=tmp_path / "children",
            parent_state=parent,
            depth=1,
            harness_override=NodeHarness(node_type="literature", system_prompt="test"),
            llm=Answers(),
        )
    assert not parent.execution.children
    await asyncio.wait_for(parent.execution.join_children(), 1)
    summaries = [
        json.loads(path.read_text()) for path in (tmp_path / "children").rglob("summary.json")
    ]
    assert len(summaries) == 1 and summaries[0]["status"] == "error"
