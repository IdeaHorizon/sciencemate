import asyncio
import json
from types import SimpleNamespace

import pytest

from core import child_dispatch
from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.cancellation import current_state
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.pause import active_children
from core.session_inbox import Item
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, response
from platform_runtime import PlatformSession
from tests.test_science_goal import legacy_worker, policy


@pytest.mark.asyncio
async def test_writing_keeps_its_original_call_across_standby_question(tmp_path, monkeypatch):
    bootstrap()
    parent, inputs, evidence = parent_and_inputs(tmp_path, scope="focused_edit")
    goal = legacy_worker(parent, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    goal.note_input("仅使用现有证据")
    started, resume, progressed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    authors = []
    calls = []

    class Writer:
        model = "fixture-writer"

        async def chat(self, messages, **kwargs):
            authors.append(current_state().run_id)
            if len(authors) == 1:
                started.set()
                await resume.wait()
                return response("read_file", {"path": str(evidence)}, call_id="read")
            progressed.set()
            return response(text="核对完毕")

    class Coordinator:
        async def chat(self, messages, **kwargs):
            if not calls:
                calls.append("dispatch")
                return response(
                    "run_node", dict(node_type="writing", node_inputs=inputs), call_id="original"
                )
            calls.append("resume")
            assert not goal.needs_refresh
            assert any("这是卡住了吗" in (m.content or "") for m in messages)
            (final,) = [m for m in messages if m.tool_call_id == "original"]
            assert json.loads(final.content)["child_run_id"] == authors[0]
            return response(text="收到返修结果")

    class Reply:
        async def chat(self, messages, **kwargs):
            assert any("仅使用现有证据" in (m.content or "") for m in messages)
            results = {m.tool_call_id: json.loads(m.content) for m in messages if m.role == "tool"}
            assert results["original"]["status"] == "running"
            assert results["original"]["child_run_id"] == authors[0]
            if "peek" not in results:
                return response(
                    "runtime_control",
                    {"action": "progress", "child_run_id": authors[0]},
                    call_id="peek",
                )
            assert results["peek"]["status"] == "success"
            assert goal.needs_refresh  # The suspended main request is still stale.
            assert child_dispatch.checkpoint(parent) == before
            resume.set()
            await progressed.wait()
            return response(text="还在核对同一份材料")

    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: Writer())
    harness = NodeHarness(
        node_type="_orchestrator",
        tools=["run_node", "runtime_control"],
        loop_hooks=["situation_router"],
        callable_nodes=["writing"],
        max_turns=3,
    )
    session = SimpleNamespace(
        state=parent,
        client=Reply(),
        request_id="request",
        _wake_signal=asyncio.Event,
        emit=lambda *a, **kw: None,
        harness=harness,
    )
    async with asyncio.timeout(20):
        async with asyncio.TaskGroup() as tasks:
            job = tasks.create_task(
                run_loop(
                    harness, parent, [LLMMessage(role="user", content="请核对稿件")], Coordinator()
                )
            )
            await started.wait()
            assert len(active_children(parent)) == 1
            before = child_dispatch.checkpoint(parent)
            await PlatformSession._handle_drained_interrupt(
                session,
                Item("message", "这是卡住了吗？写作节点为啥跑了这么久？", message_id="check"),
            )
    assert calls == ["dispatch", "resume"]
    assert len(authors) >= 2 and len(set(authors)) == 1
    assert job.result().status == "completed" and not active_children(parent)
