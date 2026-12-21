"""Recover the same physical sandbox command. Never submit it through replay."""
import asyncio
import json

import pytest

from core import isolation, job_wait, sandbox
from core.llm import LLMMessage
from core.state import State
from shared.tools.builtin import _run_bash


@pytest.fixture
def owner(tmp_path, monkeypatch):
    native = isolation.native_backend_name()
    if not native or isolation.Invariant.WRITE_BOUNDARY not in isolation.select_backend(native).capabilities():
        pytest.skip("requires OS write boundary")
    monkeypatch.setenv("HARNESS_JOBS_ROOT", str(tmp_path / "jobs"))
    monkeypatch.setattr(job_wait, "_POLL_BACKOFF", (0.03,))
    state = State.new("analysis", tmp_path / "runs", project_id="science")
    state.hook_state["_current_tool_call_id_being_executed"] = "call"
    work = state.root / "outputs" / "analysis"
    work.mkdir(parents=True, exist_ok=True)
    return state, work


@pytest.mark.asyncio
async def test_restart_attaches_and_returns_the_original_result_once(owner, monkeypatch):
    state, work = owner
    cmd = "echo effect >> count; sleep 0.6; echo complete"
    class LostWorker(BaseException):
        pass

    async def crashed(*args, **kwargs):
        raise LostWorker

    with monkeypatch.context() as patch:
        patch.setattr(job_wait, "poll", crashed)
        with pytest.raises(LostWorker):
            await _run_bash(state, cmd, managed=True, cwd=str(work))
    async with asyncio.timeout(12):
        while not (work / "count").exists():
            await asyncio.sleep(0.01)
    assert job_wait.load(state)["arguments"] == {}
    monkeypatch.setattr(sandbox, "prepare_launch", lambda *_a, **_k: pytest.fail("resubmitted"))
    messages = [LLMMessage(role="assistant", content="", tool_calls=[
        {"id": "call", "type": "function", "function": {"name": "run_bash", "arguments": "{}"}}])]
    await job_wait.resume(state, messages, turn=1)
    await job_wait.resume(state, messages, turn=1)
    assert len(messages) == 2
    assert messages[-1].tool_call_id == "call"
    assert json.loads(messages[-1].content)["stdout_tail"].strip() == "complete"
    assert (work / "count").read_text().splitlines() == ["effect"]


@pytest.mark.asyncio
async def test_timeout_keeps_partial_work_does_not_resubmit(owner):
    state, work = owner
    result = await _run_bash(state, "echo once >> count; exec sleep 30", cwd=str(work),
                             managed=True, timeout=1)
    assert result["status"] == "timeout" and not result["safe_to_retry"]
    assert (work / "count").read_text().strip() == "once"
    assert not sandbox.inspect_container(result["job_id"])["running"]


@pytest.mark.asyncio
async def test_missing_or_wrong_identity_never_launches(owner):
    from core.managed_command import observe
    state, work = owner
    result = await _run_bash(state, "echo failed >&2; exit 9", managed=True, cwd=str(work))
    assert result["returncode"] == 9 and "failed" in result["stderr_tail"]
    identity = job_wait.load(state)["identity"]
    unknown = await observe(state, dict(identity, id="wrong"))
    assert unknown["do_not_resubmit"]
    with pytest.raises(ValueError):
        await observe(State.new("analysis", state.root.parent, project_id="other"), identity)


@pytest.mark.asyncio
async def test_probes_and_staged_workspaces_never_detach(tmp_path, monkeypatch):
    state = State.new("_orchestrator", tmp_path)
    monkeypatch.setattr(sandbox, "model_tool_wall", lambda _s: sandbox.ModelToolWall([], [], True))
    monkeypatch.setattr(sandbox, "prepare_launch", lambda **_k: pytest.fail("unsafe launch"))
    for args in ({}, {"workspace": {"inputs": [], "outputs": []}}):
        result = await _run_bash(state, "echo test", managed=True, **args)
        assert result["status"] == "error"


@pytest.mark.asyncio
async def test_explicit_task_cancel_settles_owned_process(owner):
    from core import jobs
    state, work = owner
    task = asyncio.create_task(_run_bash(
        state, "echo started > mark; exec sleep 30", managed=True, cwd=str(work)))
    async with asyncio.timeout(12):
        while not (work / "mark").exists():
            assert not task.done(), task.result()
            await asyncio.sleep(0.01)
    name = job_wait.load(state)["identity"]["name"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not sandbox.inspect_container(name).get("running")
    assert not jobs.load(state, only_open=True)


@pytest.mark.parametrize("failure", [
    {"status": "timeout"}, {"status": "error", "wait_outcome": "connection_unconfirmed"},
    {"status": "unknown", "do_not_resubmit": True}])
def test_recovery_preserves_facts_and_marks_replay_unsafe(failure):
    result = job_wait.explain_interruption(failure)
    assert result["recovery"] and not result["safe_to_retry"]
    assert result.items() >= failure.items()
    success = {"status": "success"}
    assert job_wait.explain_interruption(success) is success


@pytest.mark.asyncio
@pytest.mark.parametrize("managed,requested,expected", [
    (False, None, 60), (True, None, 731), (False, 23, 23), (True, 23, 23), (False, 700, 700),
])
async def test_foreground_default_is_independent_of_managed_ceiling(
        owner, monkeypatch, managed, requested, expected):
    from core import managed_command
    from shared.tools import builtin

    state, work = owner
    monkeypatch.setenv("HARNESS_SANDBOX_CEILING", '{"walltime_seconds": 731}')

    async def launch(*args):
        return args[-1] if managed else args[2]

    monkeypatch.setattr(managed_command, "run", launch)
    monkeypatch.setattr(builtin, "_bash_process", launch)
    kwargs = {"timeout": requested} if requested else {}
    assert await _run_bash(state, "true", cwd=str(work), managed=managed, **kwargs) == expected
