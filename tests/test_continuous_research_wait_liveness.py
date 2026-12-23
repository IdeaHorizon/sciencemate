"""Unchanged job observations must not own the entire continuous assignment."""

import asyncio
import json

import pytest

from core import (
    cancellation,
    child_dispatch,
    completion_driver,
    job_wait,
    loop_hooks,
    pause,
    remote_resources,
)
from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint
from core.conversation_store import UnconfirmedToolOutcome
from core.llm import LLMMessage
from core.state import State
from tests.test_completion_continuation import setup
from tests.test_continuous_research import call, done, execute, reset_policy  # noqa: F401
from tests.test_managed_command import owner  # noqa: F401


@pytest.fixture
def study(tmp_path, monkeypatch):
    pause.clear_all()
    state = State.new("_orchestrator", tmp_path, project_id="completion", session_id="owner")
    state.hook_state.update(continuous_loop=True, autonomy_mode="continuous_research")
    cancellation.begin(state)
    monkeypatch.setattr(job_wait, "_RESEARCH_QUERY_S", 0.04, raising=False)
    yield state
    pause.clear_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("observer", ["absent", "stuck", "unchanged", "storage"])
async def test_suspended_completion_keeps_original_candidate_and_yields_without_replay(
    study, tmp_path, monkeypatch, observer
):
    state, harness, sealed, calls, runner = setup(tmp_path, monkeypatch, cap=1)
    state.parent_dispatch_id = "original"
    state.parent_run_id = study.run_id
    cancellation.begin(state).attach(study.execution)
    study.hook_state["_current_tool_call_id_being_executed"] = "child"
    msg = LLMMessage(
        role="assistant", tool_calls=call("run_node", "child", node_type=state.node_type).tool_calls
    )
    _persist_messages_checkpoint(study, [msg], turn=1)
    child_dispatch.prepare(study, dict(dispatch_id="original", node_type=state.node_type))
    child_dispatch.bind(study, "original", state)
    probes = []

    async def observe(observed_state, decision):
        probes.append(observed_state.run_id)
        if observer == "stuck":
            await asyncio.Future()
        return False

    if observer == "storage":
        original = completion_driver._checkpoint

        def checkpoint(frame, candidate, *, suspended):
            probes.append(frame.state.run_id)
            if len(probes) == 1:
                raise OSError("storage temporarily unavailable")
            return original(frame, candidate, suspended=suspended)

        monkeypatch.setattr(completion_driver, "_checkpoint", checkpoint)
    elif observer != "absent":
        monkeypatch.setattr(loop_hooks._HOOKS["test_admit"], "observe_completion_change", observe)
    with cancellation.bind_run(state), pytest.raises(UnconfirmedToolOutcome):
        await asyncio.wait_for(completion_driver.drive(harness, state, [], object(), runner), 1)
    assert calls == [state.run_id]
    assert probes == [state.run_id] * {"absent": 0, "storage": 2}.get(observer, 1)
    assert not pause.get_active_run(state.run_id)
    assert child_dispatch.checkpoint(state)["hook_state"]["_completion_admission"]["suspended"]
    assert not (state.root / "summary.json").exists()
    state.execution.finish("interrupted")
    reopened = State.reopen(
        state.node_type, tmp_path, state.run_id, project_id="completion", session_id="owner"
    )
    messages, _ = load_messages_checkpoint(reopened)
    cancellation.begin(reopened).attach(study.execution)
    sealed[0] = True
    with cancellation.bind_run(reopened):
        result = await completion_driver.drive(harness, reopened, messages, object(), runner)
    assert result.status == "completed" and calls == [state.run_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler", ["ssh", "slurm"])
async def test_hung_first_observation_does_not_wait_for_manual_stop(study, monkeypatch, scheduler):
    attempts = []

    async def stuck(*args, **kwargs):
        attempts.append(1)
        await asyncio.Future()

    if scheduler == "ssh":
        monkeypatch.setattr(remote_resources, "_handler", stuck)
        waiting = remote_resources.wait(study, "cluster", "original")
    else:
        from nodes.experiment.tools import resource_manager

        monkeypatch.setattr(resource_manager, "_probe_external_job_health_cancellable", stuck)
        waiting = resource_manager._wait_for_external_job(study, "slurm", "original")
    result = await asyncio.wait_for(waiting, 1)
    assert len(attempts) == 1 and result["job_id"] == "original"
    assert result["do_not_resubmit"] and result["wait_outcome"] == "connection_unconfirmed"
    assert not study.execution.signal


@pytest.mark.asyncio
async def test_repeated_wait_reobserves_same_job_once_and_never_reuses_a_stale_result(
    study, monkeypatch
):
    queries = []

    async def bridge(state, action, params):
        queries.append(action)
        return dict(
            status="success",
            project_id=state.project_id,
            resource_id=params["resource_id"],
            request_digest="same",
            job_id=params["job_id"],
            state="running" if len(queries) < 4 else "succeeded",
        )

    monkeypatch.setattr(remote_resources, "_handler", bridge)
    monkeypatch.setattr(job_wait, "_RESEARCH_OBSERVATION_S", 0.02)
    first = await remote_resources.wait(study, "r", "job", poll_interval_s=500)
    assert first["wait_outcome"] == "wait_elapsed_running"
    job_wait.acknowledge(study)
    monkeypatch.setattr(job_wait, "_RESEARCH_OBSERVATION_S", 120)
    second = await asyncio.wait_for(
        remote_resources.wait(study, "r", "job", poll_interval_s=500), 1
    )
    assert second["wait_outcome"] == "wait_elapsed_running" and len(queries) == 3
    job_wait.acknowledge(study)
    third = await remote_resources.wait(study, "r", "job", poll_interval_s=500)
    assert third["state"] == "succeeded" and queries == ["status"] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_native_running_command_yields_once_and_keeps_real_cancellation_owner(
    request, monkeypatch, stop
):
    from core import jobs, managed_command, sandbox
    from shared.tools.builtin import _run_bash

    state, work = request.getfixturevalue("owner")
    state.hook_state.update(continuous_loop=True, autonomy_mode="continuous_research")
    cancellation.begin(state)
    monkeypatch.setattr(job_wait, "_RESEARCH_OBSERVATION_S", 0.05)
    args = dict(
        cmd="echo once >> count; while [ ! -f release ]; do sleep .05; done; echo complete",
        managed=True,
        cwd=str(work),
        timeout=15,
    )
    messages = [
        LLMMessage(role="assistant", tool_calls=call("run_bash", "call", **args).tool_calls)
    ]
    _persist_messages_checkpoint(state, messages, turn=1)
    try:
        result = await asyncio.wait_for(_run_bash(state, **args), 4)
        assert result["do_not_resubmit"] and result["outcome"] == "unknown"
        assert result["wait_outcome"] == "wait_elapsed_running"
        identity = job_wait.load(state)["identity"]
        name = identity["name"]
        assert sandbox.inspect_container(name)["running"]
        job_wait.acknowledge(state)
        async with asyncio.timeout(2):
            while not (work / "count").exists():
                await asyncio.sleep(0.02)
        assert len(state.execution.pending_tasks) == 1
        assert not await managed_command.check_original(state, identity, "call")
        assert len(state.execution.pending_tasks) == 1
        if stop:
            cancellation.request(state, reason="user", requested_by="user")
        else:
            (work / "release").touch()
        await asyncio.wait_for(state.execution.join_children(), 4)
        assert not sandbox.inspect_container(name)["running"]
        if not stop:
            result = await managed_command.check_original(state, identity, "call")
            assert result["stdout_tail"].strip() == "complete" and result["status"] == "success"
        assert not jobs.load(state, only_open=True)
        assert (work / "count").read_text().splitlines() == ["once"]
    finally:
        (work / "release").touch()


@pytest.mark.asyncio
async def test_actual_experiment_owner_rejoins_only_original_run_after_independent_work(
    tmp_path,
    monkeypatch,
):
    import chat
    from core import custom_loop
    from core.agent_loop import LoopResult
    from nodes.experiment.tools import ledger
    from tests.test_platform_runtime import _FakeLLM

    runs = []
    resolve = custom_loop.resolve_custom_loop

    async def experiment(harness, state, messages, llm):
        led = ledger.open_ledger(state, write=True, bootstrap=True)
        ledger.mark_bootstrap_ready(state)
        led.append("intent", nonce="original-job", scheduler="slurm", output_root="results")
        runs.append((state, led))
        return LoopResult("核查中", 1, messages=messages, terminal_cause="model_finished")

    class Coordinator(_FakeLLM):
        async def chat(self, messages, **kwargs):
            if len(self.seen) == 2:
                ((child, led),) = runs
                assert not (child.root / "summary.json").exists()
                assert child_dispatch.checkpoint(child)["hook_state"]["_completion_admission"][
                    "suspended"
                ]
                led.append("job_bound", nonce="original-job", external_id="resolved")
                led.append(
                    "job_terminal", nonce="original-job", derived_state="COMPLETED", exit_code=0
                )
            return await super().chat(messages, **kwargs)

    monkeypatch.setattr(
        custom_loop,
        "resolve_custom_loop",
        lambda name: experiment if name == "experiment" else resolve(name),
    )
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    model = Coordinator(
        [
            call("run_node", "first", node_type="experiment", task="数值检查"),
            call("write_scratchpad", "proof", content="独立推导"),
            done("已推进"),
            done("核对结果"),
        ]
    )
    result = await asyncio.wait_for(execute(tmp_path, model, max_turns=2), 10)
    assert result["stop_reason"] == "turn_limit" and len(runs) == 1
    assert (runs[0][0].root / "summary.json").exists()
    observations = {
        m.tool_call_id: json.loads(m.content) for m in model.seen[-1][0] if m.role == "tool"
    }
    assert observations["first"]["child_run_id"] == runs[0][0].run_id
    assert observations["first"]["child_status"] == "completed"
    assert observations["proof"]["status"] == "success"
