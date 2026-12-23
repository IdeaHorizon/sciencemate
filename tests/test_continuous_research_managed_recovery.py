"""Recover managed local effects from their original supervisor without replay."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core import cancellation, job_wait, jobs, managed_command, research_isolation, sandbox
from core.agent_loop import _persist_messages_checkpoint
from core.conversation_store import (reconcile_reentrant_calls, restore_snapshot,
                                     tool_result_is_unconfirmed, unresolved_tool_calls)
from core.llm import LLMMessage
from core.state import State
from core.tool_registry import get_tool
from shared.lib.json_file import read_object, write_object
from shared.tools.builtin import _run_bash
from tests.test_managed_command import owner

pytestmark = pytest.mark.asyncio
COMMAND = {"cmd": "echo effect >> count", "managed": True, "timeout": 60}


async def interrupted(tmp_path, monkeypatch):
    state = State.new("analysis", tmp_path / "runs", project_id="study", session_id="s")
    state.project_root = tmp_path / "project"
    state.parent_dispatch_id = "original-child"
    parent = State.new("_orchestrator", tmp_path / "runs", project_id="study", session_id="s")
    parent.hook_state.update(continuous_loop=True, autonomy_mode="continuous_research")
    cancellation.execution_for(state).attach(cancellation.execution_for(parent))
    messages = [LLMMessage(role="assistant", tool_calls=[{
        "id": "call", "type": "function", "function": {"name": "run_bash", "arguments": json.dumps(COMMAND)}}])]
    state.hook_state["_current_tool_call_id_being_executed"] = "call"
    _persist_messages_checkpoint(state, messages, turn=1)
    folder = tmp_path / "jobs" / "hf-job-0123456789abcdef"
    folder.mkdir(parents=True)
    monkeypatch.setenv("HARNESS_JOBS_ROOT", str(folder.parent))
    write_object(folder / "record.json", dict(name=folder.name, runtime_id="original", status="running"))
    (folder / "stdout").write_text("original output")
    (folder / "stderr").write_text("")
    launch = SimpleNamespace(control_dir=folder, container_name=folder.name, argv=["submit"])
    calls = []

    async def lost_status(*args, **kwargs):
        return {}

    def forbidden(*args, **kwargs):
        pytest.fail("recovery tried to launch, cancel or wait for a job")

    monkeypatch.setattr(sandbox, "model_tool_wall", lambda _: sandbox.ModelToolWall([tmp_path], [], False))
    monkeypatch.setattr(sandbox, "prepare_launch", lambda *args, **kwargs: launch)
    monkeypatch.setattr(managed_command, "subprocess", SimpleNamespace(run=lambda argv, **kwargs: calls.append(argv)))
    monkeypatch.setattr(job_wait, "poll", lost_status)
    result = await _run_bash(state, **COMMAND)
    assert calls == [["submit"]] and tool_result_is_unconfirmed(result)
    assert result["execution_outcome"] == "unconfirmed" and result["safe_to_retry"] is False
    assert COMMAND["cmd"] not in json.dumps(job_wait.load(state))
    state.hook_state.pop("_current_tool_call_id_being_executed")
    monkeypatch.setattr(sandbox, "prepare_launch", forbidden)
    monkeypatch.setattr(sandbox, "stop_container", forbidden)
    monkeypatch.setattr(job_wait, "poll", forbidden)
    monkeypatch.setattr(managed_command.subprocess, "run", forbidden)
    messages.append(LLMMessage(role="tool", tool_call_id="call", name="run_bash", content=json.dumps(result)))
    return state, folder, messages


@pytest.mark.parametrize("rc,timed_out,expected", [(0, False, "success"), (3, False, "error"), (124, True, "timeout")])
async def test_original_local_result_releases_only_its_hold_and_leaves_other_wait(tmp_path, monkeypatch,
                                                                                  rc, timed_out, expected):
    state, folder, messages = await interrupted(tmp_path, monkeypatch)
    research_isolation.remember(state, messages[0].tool_calls[0])
    _persist_messages_checkpoint(state, messages, turn=2)
    job_wait.acknowledge(state)
    saved = json.loads((state.root / "messages_checkpoint.json").read_text())
    state.hook_state.clear()
    restore_snapshot(state, saved)
    state._tool_dispatches = saved["tool_dispatches"]
    other = dict(resource_id="cluster", job_id="independent")
    job_wait.register(state, "remote_job", dict(other, action="wait"), other)
    selected = job_wait.load(state)

    await asyncio.wait_for(reconcile_reentrant_calls(state, messages, turn=3), 1)
    assert unresolved_tool_calls(messages) == {"call": "run_bash"}
    assert jobs.load(state, only_open=True) and job_wait.load(state) == selected
    write_object(folder / "record.json", dict(status="exited", exit_code=rc, walltime_exceeded=timed_out), merge=True)
    await reconcile_reentrant_calls(state, messages, turn=4)
    assert not unresolved_tool_calls(messages) and not research_isolation.held_names(state)
    result = json.loads(messages[-1].content)
    assert result["status"] == expected and result["returncode"] == rc
    assert result["job_id"] == folder.name and result["stdout_tail"] == "original output"
    assert not jobs.load(state, only_open=True) and job_wait.load(state) == selected
    assert await get_tool("run_bash").interrupted_recovery(COMMAND, state=state, tool_call_id="call") is None


async def test_restarting_selected_wait_inspects_once_before_returning_control(tmp_path, monkeypatch):
    state, folder, messages = await interrupted(tmp_path, monkeypatch)
    state.hook_state.clear()  # simulate loss between supervisor submission and receipt checkpoint
    messages.pop()
    earlier = LLMMessage(role="tool", tool_call_id="call", name="run_bash", content='{"status":"success"}')
    messages[:0] = [LLMMessage(role="assistant", tool_calls=messages[0].tool_calls), earlier]
    await asyncio.wait_for(job_wait.resume(state, messages, turn=1), 1)
    assert unresolved_tool_calls(messages) == {"call": "run_bash"} and job_wait.load(state) is None
    assert len(messages) == 4 and messages[1].content == earlier.content
    assert tool_result_is_unconfirmed(json.loads(messages[-1].content))
    write_object(folder / "record.json", dict(status="exited", exit_code=0), merge=True)
    await reconcile_reentrant_calls(state, messages, turn=2)
    assert json.loads(messages[-1].content)["stdout_tail"] == "original output"


@pytest.mark.parametrize("mismatch", ["anchor", "owner", "job", "call", "missing", "not_managed"])
async def test_unrelated_or_missing_identity_never_supplies_a_result(tmp_path, monkeypatch, mismatch):
    state, folder, _ = await interrupted(tmp_path, monkeypatch)
    write_object(folder / "record.json", dict(status="exited", exit_code=0), merge=True)
    if mismatch == "anchor":
        state._tool_dispatches["call"] = "new-dispatch"
    elif mismatch == "owner":
        state.parent_dispatch_id = "another-child"
    elif mismatch == "job":
        write_object(folder / "record.json", dict(runtime_id="another"), merge=True)
    elif mismatch == "call":
        binding = read_object(folder / "command.json")
        binding["identity"]["tool_call_id"] = "another"
        write_object(folder / "command.json", binding)
    elif mismatch == "missing":
        (folder / "command.json").unlink()
    args = {**COMMAND, "managed": mismatch != "not_managed"}
    recover = get_tool("run_bash").interrupted_recovery
    assert await recover(args, state=state, tool_call_id="call") is None
    assert jobs.load(state, only_open=True)


async def test_native_command_recovers_one_real_effect_from_the_original_supervisor(owner, monkeypatch):
    state, work = owner
    state.hook_state.update(continuous_loop=True, autonomy_mode="continuous_research")
    args = dict(cmd="echo once >> count; echo complete", managed=True, cwd=str(work))
    messages = [LLMMessage(role="assistant", tool_calls=[{
        "id": "call", "type": "function", "function": {"name": "run_bash", "arguments": json.dumps(args)}}])]
    _persist_messages_checkpoint(state, messages, turn=1)

    async def lost(*args, **kwargs):
        return {}

    monkeypatch.setattr(job_wait, "poll", lost)
    interrupted_receipt = await _run_bash(state, **args)
    state.hook_state.pop("_current_tool_call_id_being_executed")
    assert tool_result_is_unconfirmed(interrupted_receipt)
    messages.append(LLMMessage(role="tool", tool_call_id="call", name="run_bash", content=json.dumps(interrupted_receipt)))
    _persist_messages_checkpoint(state, messages, turn=1)
    job_wait.acknowledge(state)

    monkeypatch.setattr(sandbox, "prepare_launch", lambda *args, **kwargs: pytest.fail("resubmitted"))
    async with asyncio.timeout(12):
        while unresolved_tool_calls(messages):
            await reconcile_reentrant_calls(state, messages, turn=2)
            await asyncio.sleep(0.05)
    assert json.loads(messages[-1].content)["stdout_tail"].strip() == "complete"
    assert (work / "count").read_text().splitlines() == ["once"]
