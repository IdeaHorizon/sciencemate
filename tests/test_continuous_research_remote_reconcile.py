"""Use the managed SSH supervisor in a temporary local HOME. No live accounts."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from core import cancellation, remote_resources, resource_budget
from core.agent_loop import _persist_messages_checkpoint
from core.conversation_store import (
    reconcile_reentrant_calls,
    tool_result_is_unconfirmed,
    unresolved_tool_calls,
)
from core.llm import LLMMessage
from core.state import State
from core.tool_registry import execute, get_tool
from shared.tools.library import remote_resources as adapter_module
from tests import test_harness_owns_job_wait as jobs
from tests.test_harness_owns_job_wait import job_id, state_at

bridge = jobs.bridge

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.name != "posix", reason="POSIX supervisor"),
]


def _research(tmp_path, child=False):
    parent = state_at(tmp_path)
    parent.hook_state.update(autonomy_mode="continuous_research", continuous_loop=True)
    resource_budget.declare(parent, {"concurrent_jobs": 1})
    if not child:
        return parent
    state = State.new("experiment", tmp_path / "child", project_id=parent.project_id)
    cancellation.execution_for(state).attach(cancellation.execution_for(parent))
    resource_budget.inherit(state, parent)
    return state


def _messages(arguments, result=None, call_id="original", name="remote_job"):
    messages = [
        LLMMessage(
            role="assistant",
            tool_calls=[
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        )
    ]
    if result is not None:
        messages.append(
            LLMMessage(role="tool", tool_call_id=call_id, name=name, content=json.dumps(result))
        )
    return messages


@pytest.mark.parametrize("child", [False, True])
async def test_lost_ack_looks_up_only_the_bound_request(tmp_path, monkeypatch, bridge, child):
    requests, receipts = bridge
    state = _research(tmp_path, child)
    actual = remote_resources._handler
    key = " original "
    handle = job_id(key)
    arguments = dict(
        action="submit",
        resource_id="r",
        command="while [ ! -f done ]; do sleep .02; done",
        cwd="study",
        environment={"SAMPLE": "2"},
        timeout=15,
        idempotency_key=key,
        input_manifest_sha256="3" * 64,
    )

    async def lost_ack(st, action, params):
        result = await actual(st, action, params)
        if action == "submit":
            raise TimeoutError("lost the reply")
        return result

    monkeypatch.setattr(remote_resources, "_handler", lost_ack)
    with cancellation.bind_run(state):
        result = await execute("remote_job", state, **arguments)
    try:
        assert tool_result_is_unconfirmed(result) and result["safe_to_retry"] is False
        assert resource_budget.usage(state)["active_job_keys"] == [f"remote:r:{handle}"]
        messages = _messages(arguments, result)
        assert unresolved_tool_calls(messages) == {"original": "remote_job"}
        await reconcile_reentrant_calls(state, messages, turn=2)
        assert not unresolved_tool_calls(messages)
        restored = json.loads(messages[-1].content)
        assert restored["next_action"] == dict(
            tool="remote_job", action="wait", resource_id="r", job_id=handle
        )
        assert restored["request_digest"] == receipts[handle]["request_digest"]
        assert "command" not in restored and "stdout" not in restored
        assert [r[1] for r in requests] == ["submit", "lookup"]
        assert resource_budget.usage(state)["active_jobs"] == 1
        # A different command, environment or manifest is never acknowledgement.
        still_unresolved = {}
        for different in (
            {"command": "echo different"},
            {"environment": {"SAMPLE": "3"}},
            {"input_manifest_sha256": "4" * 64},
            {"idempotency_key": "missing"},
        ):
            key = next(iter(different))
            altered = _messages({**arguments, **different}, call_id=key)
            await reconcile_reentrant_calls(state, altered, turn=3)
            # Each iteration supplies only the latest message. Earlier unresolved
            # calls must remain held even if the working context omitted them.
            still_unresolved[key] = "remote_job"
            assert unresolved_tool_calls(altered) == still_unresolved
            assert resource_budget.usage(state)["active_jobs"] == 1
        assert [r[1] for r in requests] == ["submit"] + ["lookup"] * 5
    finally:
        if handle in receipts:
            (Path(receipts[handle]["cwd"]) / "done").touch()

    waited = await execute(
        "remote_job", state, action="wait", resource_id="r", job_id=handle, poll_interval_s=0.01
    )
    assert waited["state"] == "succeeded"
    assert resource_budget.usage(state)["active_jobs"] == 0
    assert resource_budget.usage(state)["completed_jobs"] == 1
    assert sum(action == "submit" for _, action, _ in requests) == 1


async def test_missing_job_does_not_become_a_new_submit(tmp_path, bridge, monkeypatch):
    state = _research(tmp_path)
    messages = _messages(
        dict(action="submit", resource_id="r", command="exit 0", idempotency_key="never-launched")
    )
    await reconcile_reentrant_calls(state, messages, turn=2)
    assert unresolved_tool_calls(messages) == {"original": "remote_job"}
    assert [r[1] for r in bridge[0]] == ["lookup"] and not bridge[1]
    await reconcile_reentrant_calls(state, messages, turn=2)
    assert len(bridge[0]) == 1  # During backoff, do not even repeat the read.
    # Downgrading the mode cannot make a held operation replayable.
    state.hook_state["continuous_loop"] = False
    due = state._research_holds["original"]["remote_probe_after"]
    monkeypatch.setattr(adapter_module, "time", lambda: due + 1)
    await reconcile_reentrant_calls(state, messages, turn=3)
    assert unresolved_tool_calls(messages) == {"original": "remote_job"}
    assert [r[1] for r in bridge[0]] == ["lookup", "lookup"] and not bridge[1]


async def test_only_a_matching_known_state_can_settle_the_original_reservation(
    tmp_path, bridge, monkeypatch
):
    state = _research(tmp_path)
    arguments = dict(action="submit", resource_id="r", command="exit 0", idempotency_key="original")
    receipt = dict(
        status="success",
        resource_id="r",
        project_id=state.project_id,
        job_id=job_id("original"),
        request_digest="a" * 64,
        state="succeeded",
        exit_code=0,
    )
    observed = []
    change = {"state": "lost"}

    async def adapter(st, action, params):
        observed.append(action)
        return {**receipt, **change}

    monkeypatch.setattr(remote_resources, "_handler", adapter)
    result = await execute("remote_job", state, **arguments)
    assert tool_result_is_unconfirmed(result)
    recovery = get_tool("remote_job").interrupted_recovery
    for change in (
        {"state": "unknown"},
        {"state": "lost"},
        {"project_id": "another"},
        {"resource_id": "foreign"},
        {"job_id": "b" * 32},
        {"request_digest": None},
        {"input_manifest_sha256": "a" * 64},
        {"status": "error"},
        {"exit_code": 1},
    ):
        assert await recovery(arguments, state=state, tool_call_id="original") is None
        assert resource_budget.usage(state)["active_jobs"] == 1
    change = {}
    assert (await recovery(arguments, state=state, tool_call_id="original"))["result"] == receipt
    assert resource_budget.usage(state)["active_jobs"] == 0
    assert observed == ["submit"] + ["lookup"] * 10


async def test_definite_rejection_does_not_create_an_unconfirmed_effect(
    tmp_path, bridge, monkeypatch
):
    state = _research(tmp_path)

    async def denied(*args):
        return dict(status="error", retryable=False, error="access denied")

    monkeypatch.setattr(remote_resources, "_handler", denied)
    result = await execute(
        "remote_job",
        state,
        action="submit",
        resource_id="r",
        command="exit 0",
        idempotency_key="denied",
    )
    assert not tool_result_is_unconfirmed(result) and result["retryable"] is False
    assert not resource_budget.usage(state)["active_jobs"]


@pytest.mark.parametrize("exit_code", [0, 7])
async def test_interrupted_exec_uses_original_dispatch_not_command_text(
    tmp_path,
    bridge,
    monkeypatch,
    exit_code,
):
    state = _research(tmp_path)
    actual = remote_resources._handler
    arguments = dict(resource_id="r", command=f"exit {exit_code}", cwd="work")
    params_seen = []

    async def disconnected(st, action, params):
        params_seen.append(dict(params))
        result = await actual(st, action, params)
        if action == "exec":
            raise ConnectionError("lost command receipt")
        return result

    monkeypatch.setattr(remote_resources, "_handler", disconnected)
    messages = _messages(arguments, name="remote_exec")
    state.hook_state["_current_tool_call_id_being_executed"] = "original"
    _persist_messages_checkpoint(state, messages, turn=1)
    with cancellation.bind_run(state):
        result = await execute("remote_exec", state, **arguments)
    state.hook_state.pop("_current_tool_call_id_being_executed")
    assert tool_result_is_unconfirmed(result)
    assert params_seen[0]["timeout"] == 60 and params_seen[0]["idempotency_key"]
    # A missing anchor must not substitute another invocation of the same command.
    recovery = get_tool("remote_exec").interrupted_recovery
    assert await recovery(arguments, state=state, tool_call_id="no-anchor") is None
    assert len(params_seen) == 1
    messages = _messages(arguments, result, name="remote_exec")
    await reconcile_reentrant_calls(state, messages, turn=2)
    assert not unresolved_tool_calls(messages)
    assert [r[1] for r in bridge[0]] == ["exec", "lookup"]
    assert params_seen[0] == params_seen[1]
    receipt = json.loads(messages[-1].content)
    assert receipt["exit_code"] == exit_code
    assert receipt["status"] == ("success" if exit_code == 0 else "error")


async def test_lost_cancel_ack_checks_only_original_job_status(tmp_path, bridge, monkeypatch):
    state = _research(tmp_path)
    actual = remote_resources._handler
    key = "cancel-me"
    handle = job_id(key)
    await execute(
        "remote_job",
        state,
        action="submit",
        resource_id="r",
        idempotency_key=key,
        command="while [ ! -f done ]; do sleep .02; done",
        timeout=15,
    )

    async def disconnected(st, action, params):
        observed = await actual(st, action, params)
        if action == "cancel":
            raise TimeoutError("lost cancellation receipt")
        return observed

    monkeypatch.setattr(remote_resources, "_handler", disconnected)
    try:
        arguments = dict(action="cancel", resource_id="r", job_id=handle)
        result = await execute("remote_job", state, **arguments)
        assert tool_result_is_unconfirmed(result)
        assert resource_budget.usage(state)["active_jobs"] == 1
        messages = _messages(arguments, result)
        await reconcile_reentrant_calls(state, messages, turn=2)
        assert not unresolved_tool_calls(messages)
        assert json.loads(messages[-1].content)["cancellation_confirmed"] is True
        assert resource_budget.usage(state)["active_jobs"] == 0
        assert [r[1] for r in bridge[0]] == ["submit", "cancel", "status"]
    finally:
        if handle in bridge[1]:
            (Path(bridge[1][handle]["cwd"]) / "done").touch()


async def test_upload_without_a_remote_write_receipt_stays_isolated(tmp_path, bridge, monkeypatch):
    from core import project_workspace

    state = _research(tmp_path)
    path = tmp_path / "input.txt"
    path.write_text("original")
    monkeypatch.setattr(project_workspace, "resolve_tool_path", lambda *a, **kw: path)
    actual = remote_resources._handler

    async def disconnected(st, action, params):
        await actual(st, action, params)
        raise TimeoutError("lost upload receipt")

    monkeypatch.setattr(remote_resources, "_handler", disconnected)
    args = dict(action="upload", resource_id="r", local_path="input.txt", remote_path="data.txt")
    result = await execute("remote_file", state, **args)
    assert tool_result_is_unconfirmed(result)
    messages = _messages(args, result, name="remote_file")
    await reconcile_reentrant_calls(state, messages, turn=2)
    assert unresolved_tool_calls(messages) == {"original": "remote_file"}
    assert [r[1] for r in bridge[0]] == ["put"]


async def test_slow_observation_yields_and_backs_off(tmp_path, bridge, monkeypatch):
    state = _research(tmp_path)
    messages = _messages(
        dict(action="submit", resource_id="r", idempotency_key="x", command="exit 0")
    )
    observed = []

    async def slow(st, action, params):
        observed.append(action)
        await asyncio.sleep(3)

    monkeypatch.setattr(remote_resources, "_handler", slow)
    monkeypatch.setattr(adapter_module, "_OBSERVATION_TIMEOUT_S", 0.01)
    async with asyncio.timeout(1):
        await reconcile_reentrant_calls(state, messages, turn=2)
        await reconcile_reentrant_calls(state, messages, turn=3)
    assert observed == ["lookup"] and unresolved_tool_calls(messages)
