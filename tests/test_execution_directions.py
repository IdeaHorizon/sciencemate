"""A change of instruction survives compaction. A stale plan does not own the next effect."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from core import bootstrap, pause, task_constraints, tool_registry, workspace_runtime
from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint, run_loop
from core.context_lifecycle import _archive_projection
from core.conversation_store import restore_snapshot, state_snapshot
from core.harness import NodeHarness, SummarizerConfig
from core.llm import LLMMessage, LLMResponse, is_primary_input
from core.session_inbox import (
    consume_notices,
    interjection_turn,
    restore_forwarded_messages,
)
from core.state import State
from core.summarizer import SummarizerContext
from nodes.experiment.tools import resource_manager

REQUEST = "只看已有结果，别再提交新实验。"
RELAY = "调度说明，不是用户原话。"


@pytest.fixture()
def delegation(tmp_path):
    bootstrap.bootstrap()
    parent = State.new("_orchestrator", tmp_path, session_id="s", project_id="p")
    child = State.new("experiment", tmp_path, session_id="s", project_id="p")
    child.parent_dispatch_id = "original"
    child.parent_run_id = parent.run_id
    child.execution.attach(parent.execution)
    pause.register_active(
        pause.ActiveRunInfo(run_id=child.run_id, node_type="experiment", state=child)
    )
    yield parent, child
    pause.unregister_active(child.run_id)


async def relay(parent, child, **options):
    return await tool_registry.execute(
        "runtime_control",
        parent,
        action="inject",
        child_run_id=child.run_id,
        content=RELAY,
        **options,
    )


async def restrict(parent, child):
    async with interjection_turn(parent, "row1", REQUEST):
        result = await relay(parent, child, task_constraints={"new_experiment_execution": False})
    assert result["status"] == "success", result


@pytest.mark.asyncio
async def test_amendment_survives_archival_and_restart_without_authorizing_a_relay(delegation):
    parent, child = delegation
    task_constraints.save(child, task_constraints.TaskConstraints())
    before = state_snapshot(child)
    await restrict(parent, child)
    messages = [
        LLMMessage("system", "experiment"),
        LLMMessage("user", "initial", origin="delegation"),
    ]
    consume_notices(child, messages, 1)
    messages.extend(LLMMessage("assistant", "stale " * 2000) for _ in range(10))
    harness = NodeHarness(
        node_type="experiment",
        system_prompt="experiment",
        tools=[],
        summarizer=SummarizerConfig(keep_last_n_turns=1),
    )
    ctx = SummarizerContext(harness, child, messages, 50000, None, 11)
    compact, ref, _ = _archive_projection(ctx, target=1000)
    assert ref and len(compact) < len(messages)
    assert [m.content for m in compact if is_primary_input(m)] == ["initial", REQUEST]
    assert all(RELAY not in m.content for m in compact)
    _persist_messages_checkpoint(child, compact, turn=11)
    fresh = State(
        run_id=child.run_id,
        node_type="experiment",
        root=child.root,
        project_id="p",
        session_id="s",
        parent_dispatch_id="original",
    )
    restored, _ = load_messages_checkpoint(fresh)
    restore_forwarded_messages(fresh, restored)
    assert not fresh.hook_state.get("injected_messages")
    assert [m.content for m in restored if m.origin == "forwarded_user"] == [REQUEST]

    # A real in-flight legacy checkpoint may predate the durable user restriction.
    restore_snapshot(fresh, before)
    assert not task_constraints.load(fresh).new_experiment_execution
    result = await resource_manager._submit_job(fresh, command="true", dry_run=False)
    assert (
        not result["job_submitted"] and result["error_code"] == "new_experiment_execution_disabled"
    )
    assert child.execution.signal is None
    assert task_constraints.load(parent).new_experiment_execution
    assert (await tool_registry.execute("runtime_control", parent, action="jobs"))[
        "status"
    ] == "success"


@pytest.mark.asyncio
async def test_old_delivery_receipt_does_not_suppress_missing_original_or_cross_dispatch(
    delegation,
):
    parent, child = delegation
    await restrict(parent, child)
    consume_notices(child, [], 1)
    assert child.hook_state["delivered_research_messages"]["row1"]["text"] == REQUEST
    messages = [LLMMessage("system", "initial")]
    restore_forwarded_messages(child, messages)
    restore_forwarded_messages(child, messages)
    consume_notices(child, messages, 12)
    assert [m.content for m in messages[1:]] == [REQUEST]
    assert messages[-1].origin == "forwarded_user"
    assert all(RELAY not in m.content for m in messages)
    child.parent_dispatch_id = "another"
    restore_forwarded_messages(child, [])
    assert not child.hook_state.get("injected_messages")


@pytest.mark.asyncio
async def test_new_input_between_generation_and_dispatch_defers_the_effect_only(
    delegation, monkeypatch
):
    parent, child = delegation
    effects = []

    async def execute(*, state, **kwargs):
        effects.append(True)
        return {"status": "success"}

    monkeypatch.setitem(tool_registry._REGISTRY.executors, "write_scratchpad", execute)
    harness = NodeHarness(
        node_type="experiment", system_prompt="experiment", tools=["write_scratchpad"], max_turns=3
    )
    calls = []

    class Model:
        async def chat(self, messages, **kwargs):
            calls.append(list(messages))
            if len(calls) == 1:
                await restrict(parent, child)
                return LLMResponse(
                    None,
                    [
                        {
                            "id": "stale",
                            "type": "function",
                            "function": {
                                "name": "write_scratchpad",
                                "arguments": '{"content":"outdated"}',
                            },
                        }
                    ],
                    "tool_calls",
                    {},
                )
            return LLMResponse("已收到", [], "stop", {})

    await run_loop(harness, child, [LLMMessage("system", "experiment")], Model())
    assert len(calls) == 2 and not effects
    assert any("direction_refresh_required" in (m.content or "") for m in calls[1])
    assert [m.content for m in calls[1] if m.origin == "forwarded_user"] == [REQUEST]
    assert REQUEST not in child.hook_state["_user_utterances"]
    assert all(RELAY not in s for s in child.hook_state["_user_utterances"])


@pytest.mark.asyncio
async def test_recheck_after_workspace_lease_and_unconfirmed_effect(delegation, monkeypatch):
    parent, child = delegation

    @asynccontextmanager
    async def changed_during_wait(state):
        assert state is child
        await restrict(parent, child)
        yield

    monkeypatch.setattr(workspace_runtime, "mutation", changed_during_wait)
    result = await tool_registry.execute("write_file", child, path="never.txt", content="invalid")
    assert result["reason"] == "direction_refresh_required" and result["executed"] is False
    assert not (child.root / "never.txt").exists()
    consume_notices(child, [], 1)
    child.hook_state["_unconfirmed_tool_calls"] = {"earlier": "write_file"}
    result = await tool_registry.execute("write_file", child, path="never.txt", content="invalid")
    assert result["error_code"] == "unconfirmed_tool_outcome" and result["executed"] is False


@pytest.mark.asyncio
async def test_a_relay_cannot_fabricate_user_authority_or_reopen_a_closed_scope(delegation):
    parent, child = delegation
    result = await relay(
        parent, child, source="user_interject", user_text=REQUEST, user_message_id="fake"
    )
    assert result["status"] == "success"
    messages = []
    consume_notices(child, messages, 1)
    assert len(messages) == 1 and not is_primary_input(messages[0])
    assert REQUEST not in messages[0].content
    result = await relay(parent, child, task_constraints={"new_experiment_execution": False})
    assert result["status"] == "error"
    assert task_constraints.load(child).new_experiment_execution
    await restrict(parent, child)
    async with interjection_turn(parent, "row2", "可以参考以前的实验"):
        result = await relay(parent, child, task_constraints={"new_experiment_execution": True})
    assert result["status"] == "error"
    assert not task_constraints.load(child).new_experiment_execution


@pytest.mark.asyncio
async def test_reused_child_rejects_queued_notice_for_other_dispatch_or_tenant(delegation):
    parent, child = delegation
    child.tenant_id = "unrelated"
    async with interjection_turn(parent, "row1", REQUEST):
        denied = await relay(parent, child, task_constraints={"new_experiment_execution": False})
    assert denied["status"] == "error" and task_constraints.load(child).new_experiment_execution
    child.tenant_id = None
    async with interjection_turn(parent, "row2", REQUEST):
        result = await relay(parent, child)
    assert result["status"] == "success"
    child.parent_dispatch_id = "different"
    restore_forwarded_messages(child, [])
    messages = []
    consume_notices(child, messages, 1)
    assert not messages


@pytest.mark.asyncio
async def test_scheduler_rechecks_a_restriction_written_by_another_state(delegation):
    from dataclasses import replace

    parent, child = delegation
    task_constraints.save(child, task_constraints.TaskConstraints())
    stale = replace(child, hook_state=dict(child.hook_state))
    await restrict(parent, child)
    denied = resource_manager._submission_attempt_marker_refusal(
        stale, scheduler="local", nonce="late"
    )
    assert denied["error_code"] == "new_experiment_execution_disabled"
    assert not denied["submission_boundary_crossed"] and not denied["payload_spawned"]


@pytest.mark.asyncio
async def test_last_answer_cannot_race_or_erase_a_forwarded_user_change(delegation):
    parent, child = delegation
    harness = NodeHarness(node_type="experiment", system_prompt="experiment", tools=[], max_turns=3)
    calls = []

    class Model:
        async def chat(self, messages, **kwargs):
            calls.append(list(messages))
            if len(calls) == 1:
                await restrict(parent, child)
                return LLMResponse("旧回答", [], "stop", {})
            return LLMResponse("新回答", [], "stop", {})

    result = await run_loop(harness, child, [LLMMessage("system", "experiment")], Model())
    assert result.final_text == "新回答"
    assert len(calls) == 2
    assert [m.content for m in calls[1] if m.origin == "forwarded_user"] == [REQUEST]
    assert all(m.content != "旧回答" for m in calls[1])


@pytest.mark.asyncio
async def test_delayed_task_cannot_reuse_previous_interjection_authority(delegation):
    import asyncio

    from core.session_inbox import interjection_source

    parent, child = delegation
    ready = asyncio.Event()

    async def delayed():
        await ready.wait()
        return interjection_source(parent), await relay(
            parent, child, task_constraints={"new_experiment_execution": False}
        )

    async with interjection_turn(parent, "row1", REQUEST):
        pending = asyncio.create_task(delayed())
    async with interjection_turn(parent, "row2", "查状态"):
        ready.set()
        source, result = await pending
        assert not source and not result["executed"]
        assert (await tool_registry.execute("runtime_control", parent, action="jobs"))[
            "status"
        ] == "success"
    assert task_constraints.load(child).new_experiment_execution


@pytest.mark.asyncio
async def test_runtime_permission_can_be_revoked_while_waiting_to_write(delegation, monkeypatch):
    from core.runtime_capabilities import EXTERNAL_DOWNLOAD_CAPABILITY

    _, child = delegation
    effects = []
    monkeypatch.setattr(
        tool_registry.get_tool("write_file"),
        "required_runtime_capability",
        EXTERNAL_DOWNLOAD_CAPABILITY,
    )

    async def write(*, state, **kwargs):
        effects.append(True)
        return {"status": "success"}

    @asynccontextmanager
    async def revoke_during_wait(state):
        task_constraints.save(state, task_constraints.TaskConstraints(external_download=False))
        yield

    monkeypatch.setitem(tool_registry._REGISTRY.executors, "write_file", write)
    monkeypatch.setattr(workspace_runtime, "mutation", revoke_during_wait)
    result = await tool_registry.execute("write_file", child, path="unused", content="test")
    assert not effects
    assert result["required_runtime_capability"] == EXTERNAL_DOWNLOAD_CAPABILITY
