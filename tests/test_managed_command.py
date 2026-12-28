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
    assert json.loads(messages[-1].content)["shell_boundary"]["host_network_inferred"] is False
    assert (work / "count").read_text().splitlines() == ["effect"]


@pytest.mark.asyncio
async def test_timeout_keeps_partial_work_does_not_resubmit(owner):
    state, work = owner
    result = await _run_bash(state, "echo once >> count; exec sleep 30", cwd=str(work),
                             managed=True, timeout=1)
    assert result["status"] == "timeout" and not result["safe_to_retry"]
    assert result["resource"] == "walltime"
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


async def _prepare(owner):
    from shared.tools.library.python_exec import prepare_python_environment
    state, _ = owner
    root = state.root / ".harness" / "python-packages"
    metadata = root / "bound_fixture-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: bound-fixture\nVersion: 1.0\n")
    (root / "bound_fixture.py").write_text("value = 42\n")
    result = await prepare_python_environment(state, ["bound-fixture>=1"])
    assert result["status"] == "success", result
    return root, result["environment"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["target", "interpreter", "redirect", "replacement", "version", "run"])
async def test_managed_environment_change_is_detected_before_submission(owner, monkeypatch, mutation):
    import shutil
    from core import execution_target
    from shared.tools.library import python_exec

    state, work = owner
    root, _ = await _prepare(owner)
    if mutation == "target":
        monkeypatch.setattr(execution_target, "_declared", execution_target.parse("wsl:Other"))
    if mutation == "interpreter":
        monkeypatch.setattr(python_exec, "the_interpreter_for_model_code", lambda: "/other/python")
    if mutation in {"redirect", "replacement"}:
        old = root.rename(root.with_name("old"))
        if mutation == "redirect":
            root.symlink_to(old, target_is_directory=True)
        else:
            shutil.copytree(old, root)
    if mutation == "version":
        info = root / "bound_fixture-1.0.dist-info" / "METADATA"
        info.write_text(info.read_text().replace("Version: 1.0", "Version: 1.1"))
    if mutation == "run":
        state.run_id = "different"
    monkeypatch.setattr(sandbox, "prepare_launch", lambda *_a, **_kw: pytest.fail("submitted"))
    result = await _run_bash(state, "true", cwd=str(work), managed=True)
    assert result["reason"] == "python_environment_changed", result
    assert result["installation_attempted"] is result["code_executed"] is False
    assert not job_wait.load(state)


@pytest.mark.asyncio
async def test_bound_job_restores_original_environment_without_reprobe(owner, monkeypatch):
    import shlex
    from shared.tools.library import python_exec

    state, work = owner
    root, env = await _prepare(owner)
    class Restart(BaseException):
        pass

    async def interrupted(*args, **kwargs):
        raise Restart

    # An explicit executable gets the original shell environment. The injected
    # default launcher and the receipt are both outside model write grants.
    cmd = f"""
        {shlex.quote(env['interpreter'])} -c 'import importlib.util; assert importlib.util.find_spec("bound_fixture") is None' || exit 2
        test "$(command -v python3)" = {shlex.quote(str(state.root / ("python-bin-" + env["runtime_ref"].split(":")[1]) / "python3"))} || exit 5
        echo changed > "$(command -v python3)" 2>/dev/null && exit 3
        echo changed > {shlex.quote(str(state.root / 'python_environment.json'))} 2>/dev/null && exit 4
        python3 -c 'import bound_fixture; print(bound_fixture.value)'
    """
    with monkeypatch.context() as patch:
        patch.setattr(job_wait, "poll", interrupted)
        with pytest.raises(Restart):
            await _run_bash(state, cmd, managed=True, cwd=str(work))
    identity = job_wait.load(state)["identity"]
    (state.root / "python_environment.json").unlink()
    monkeypatch.setattr(python_exec, "managed_python_environment", lambda *_a, **_kw: pytest.fail("reprobed"))
    monkeypatch.setattr(sandbox, "prepare_launch", lambda *_a, **_kw: pytest.fail("submitted twice"))
    from core.managed_command import observe
    result = await observe(state, identity)
    assert result["status"] == "success", result
    assert result["stdout_tail"].strip() == "42"
    assert result["environment"]["runtime_ref"] == env["runtime_ref"] == identity["runtime_ref"]


@pytest.mark.asyncio
async def test_submission_during_dependency_check_keeps_the_first_job(owner, monkeypatch):
    from core import jobs
    from shared.tools.library import python_exec
    state, work = owner
    await _prepare(owner)
    original = python_exec.managed_python_environment

    async def concurrent(*args, **kwargs):
        checked = await original(*args, **kwargs)
        jobs.declare(state, purpose="run_bash", scheduler_job_id="already-started")
        return checked

    monkeypatch.setattr(python_exec, "managed_python_environment", concurrent)
    monkeypatch.setattr(sandbox, "prepare_launch", lambda *_a, **_kw: pytest.fail("submitted twice"))
    result = await _run_bash(state, "true", managed=True, cwd=str(work))
    assert result["do_not_resubmit"] and result["job_id"] == "already-started"


@pytest.mark.asyncio
async def test_interrupted_installer_invalidates_prior_sharing(owner, monkeypatch):
    from shared.tools.library import python_exec
    state, _ = owner
    root, _ = await _prepare(owner)

    async def interrupted(*args, **kwargs):
        if "download" in args:
            return "done", 0, b"", b""
        assert "install" in args
        return "unknown", None, b"", b"HARNESS_SUBPROCESS_CLEANUP unconfirmed"

    monkeypatch.setattr(python_exec, "spawn_and_wait", interrupted)
    result = await python_exec._install_requirements(["pkg"], state, root)
    assert result["do_not_resubmit"] and result["status"] == "unknown"
    checked = await python_exec.managed_python_environment(state, timeout=10)
    assert "environment" not in checked
