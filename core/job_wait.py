"""Harness-owned waiting, without model turns or a second job state machine.

The adapter owns physical facts. This file holds only the continuation of an
explicit wait, scoped to the existing run, so restarting a worker can reattach
before asking the model to act again. Submission is deliberately not a wait.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from asyncio import sleep
from pathlib import Path
from time import monotonic, time

from core.cancellation import RunCancelled, signal_for

_POLL_BACKOFF = (0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0)
_CANCEL_CHECK_S = 0.2


def interruption(result):
    """Distinguish a failed workload from a successful observation of that workload."""
    if not isinstance(result, dict):
        return None
    if result.get("execution_outcome") == "unconfirmed" or result.get("do_not_resubmit"):
        return "unconfirmed"
    if result.get("wait_outcome") == "connection_unconfirmed" or result.get("observation_cutoff"):
        return "observation_ended"
    if result.get("job_id") and result.get("state") == "failed":
        return "failed"
    if result.get("status") == "timeout":
        return "timeout"
    return None


def explain_interruption(result):
    """Keep native status and explicitly expose what happened to the operation."""
    cause = interruption(result)
    if cause == "failed":
        advice = ("The job failed even if its status query succeeded. Inspect the original "
                  "exit facts and partial outputs. Change the failure condition before retrying.")
    elif cause == "observation_ended":
        advice = "Resolve the original job by identity. A wait ending does not confirm termination."
    elif cause == "unconfirmed":
        advice = "Reconcile the original operation and its effects before any further submission."
    elif cause == "timeout":
        advice = ("Inspect partial results and the last valid checkpoint. Resume only compatible "
                  "work. For a new attempt, explain what changed and why replay is safe. "
                  "Use an owned job for long work where available.")
    else:
        return result
    return {"execution_outcome": cause, **result, "safe_to_retry": False, "recovery": advice}


def _path(state) -> Path:
    return Path(state.root) / "job_wait.json"


def load(state) -> dict | None:
    try:
        value = json.loads(_path(state).read_text())
    except FileNotFoundError:
        return None
    if value["project_id"] != str(state.project_id) or value["run_id"] != state.run_id:
        raise ValueError("Job wait does not belong to this project/run")
    arguments = value["arguments"]
    tool = value["tool"]
    if not (
        (tool == "run_bash" and arguments == {} and
         all(value["identity"].get(k) for k in ("name", "id", "ledger")))
        or (
            tool == "remote_job"
            and arguments.get("action") == "wait"
            and arguments.get("resource_id") == value["identity"].get("resource_id")
            and arguments.get("job_id") == value["identity"].get("job_id")
        )
        or (
            tool == "wait_for_external_job"
            and arguments.get("scheduler") == value["identity"].get("scheduler", "ssh")
            and arguments.get("job_id") == value["identity"].get("job_id")
        )
    ):
        raise ValueError("Continuation must select a read-only wait on the bound job")
    return value


def _write(state, value: dict) -> None:
    path = _path(state)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def register(state, tool: str, arguments: dict, identity: dict) -> None:
    value = {
        "project_id": str(state.project_id),
        "run_id": state.run_id,
        # A native orchestrator can host many independent App turns.
        "platform_run_id": getattr(state, "platform_run_id", None),
        "tool": tool,
        "arguments": arguments,
        "identity": identity,
        "tool_call_id": state.hook_state.get("_current_tool_call_id_being_executed"),
    }
    previous = load(state)
    if previous:
        if all(previous[key] == value[key] for key in ("tool", "arguments", "identity")):
            return
        if not previous.get("finished"):
            raise ValueError("Another job wait already owns this run's continuation")
    _write(state, value)
    state.append_transcript("job_wait_started", tool=tool, identity=identity)


def finish(state) -> None:
    value = load(state)
    if value:
        value["finished"] = True
        _write(state, value)


def acknowledge(state) -> None:
    """Call only after the actual result is in the messages checkpoint."""
    _path(state).unlink(missing_ok=True)


def check_cancelled(state) -> None:
    signal = signal_for(state)
    if signal:
        raise RunCancelled("job_wait", signal)


async def cancellable(state, awaitable):
    from core.cancellation import run
    return await run(awaitable, state=state, where="job_wait")


# Give control back without cancelling or duplicating a job. Local commands
# and completion owners separately retain their own native handles.
_RESEARCH_OBSERVATION_S = 120.0
_RESEARCH_QUERY_S = 15.0


async def read_observation(state, read, *, identity=None):
    """Bound a single read, including the very first probe before registration.

    No launcher, cancellation or file write may pass through this timeout.
    """
    from core.research_isolation import active
    if not active(state):
        return await read
    try:
        async with asyncio.timeout(_RESEARCH_QUERY_S):
            return await cancellable(state, read)
    except TimeoutError:
        if identity is None:
            raise
        return dict(status="error", error="Job observation timed out", **identity,
                    wait_outcome="connection_unconfirmed", do_not_resubmit=True,
                    safe_to_retry=False, retryable=False,
                    research_followup="尚未取得原作业状态。保留原编号，推进独立检验后再查，不重投。")


def _recent(state, job, *, record=False):
    """A second wait on a recently observed job needs a fresh read, not another sleep."""
    from core.research_isolation import root

    history = root(state).hook_state.setdefault("_recent_job_observations", {})
    key = hashlib.sha256(json.dumps(job, sort_keys=True).encode()).hexdigest()
    now = time()
    recent = key in history and 0 <= now - history[key] < _RESEARCH_OBSERVATION_S
    if record or recent:
        history.pop(key, None)
        history[key] = now
        while len(history) > 64:
            del history[next(iter(history))]
    return recent


def _research_job(state, observation):
    if not isinstance(observation, dict) or observation.get("status") != "success":
        return None
    from core.continuous_research import enabled
    execution = getattr(state, "execution", None)
    while execution is not None and execution.parent is not None:
        execution = execution.parent
    owner = getattr(execution, "owner_state", None) or state
    if not getattr(owner, "hook_state", {}).get("continuous_loop") or not enabled(owner):
        return None
    selected = load(state)
    if (selected and not selected.get("finished")
            and selected["tool"] in {"remote_job", "wait_for_external_job"}):
        return selected["identity"]


async def poll(
    state, observe, done, *, interval=None, steady_interval=None, max_wait_s=None, initial=None
):
    """Wait on adapter facts; elapsed time consumes no AgentLoop rounds.

    An explicit observation budget or a continuous research check-in can
    return an active job. Neither terminates the external computation.
    Cancellation interrupts both sleeping and an outstanding status query.
    """
    from core.research_deadline import ResearchTimeExpired, closing, wall_window
    deadline = None if max_wait_s is None else monotonic() + max_wait_s
    attempt = 0
    result = initial
    try:
        async with wall_window(state):
            if result is None:
                result = await cancellable(state, observe())
            job = None
            while not done(result):
                if job is None and (job := _research_job(state, result)):
                    check_in = monotonic() + (0 if _recent(state, job) else _RESEARCH_OBSERVATION_S)
                    deadline = min(check_in, deadline) if deadline is not None else check_in
                if deadline is not None and monotonic() >= deadline:
                    if job and result.get("status") == "success":
                        _recent(state, job, record=True)
                        state.append_transcript("research_job_still_running", job_id=job["job_id"])
                        return {**result, "wait_outcome": "wait_elapsed_running",
                                "research_followup": "作业仍在运行。保留原作业编号，先做独立检验或推导，"
                                                     "稍后用原编号复查，勿重复提交。"}
                    break
                ceiling = steady_interval if steady_interval is not None else _POLL_BACKOFF[-1]
                gap = interval if interval is not None else min(
                    _POLL_BACKOFF[attempt] if attempt < len(_POLL_BACKOFF) else ceiling, ceiling)
                attempt += 1
                if deadline is not None:
                    gap = min(gap, max(0, deadline - monotonic()))
                await cancellable(state, sleep(gap))
                if closing(state):
                    raise ResearchTimeExpired()
                result = await cancellable(state, observe())
        return result
    except ResearchTimeExpired:
        if result is not None and not isinstance(result, dict):
            raise  # completion-owner polling has no job observation to return
        return deadline_observation(result)


def deadline_observation(last=None, **identity):
    return {**identity, **(last or {"status": "incomplete"}),
            "observation_cutoff": "research_deadline", "last_observation_only": True}


async def resume(state, messages, *, turn: int) -> None:
    """Resolve only this run's selected wait before another model invocation.

    The original tool call result is the delivery key. If its checkpoint was
    committed before a crash, acknowledge it without another completion. Older
    checkpoints receive a notice, never an invented assistant/tool exchange.
    """
    value = load(state)
    if not value:
        return
    call_id = value.get("tool_call_id")
    delivery = {
        key: value.get(key)
        for key in ("project_id", "run_id", "tool", "arguments", "identity", "tool_call_id")
    }
    marker = "job-wait:" + hashlib.sha256(json.dumps(delivery, sort_keys=True).encode()).hexdigest()
    from core.conversation_store import unresolved_tool_calls

    unresolved = unresolved_tool_calls(messages)
    delivered = any(
        (call_id and m.role == "tool" and m.tool_call_id == call_id and call_id not in unresolved)
        or marker in (m.content or "") for m in messages
    )
    if not delivered:
        check_cancelled(state)
        from core import tool_registry
        from core.agent_loop import _inject_notice, _persist_messages_checkpoint

        if value["tool"] == "run_bash":
            from core import managed_command, research_isolation
            if research_isolation.active(state):
                result = await managed_command.check_original(state, value["identity"], call_id)
                if result is None:
                    result = explain_interruption(managed_command._unknown(state, value["identity"]["name"]))
            else:
                result = explain_interruption(await managed_command.observe(state, value["identity"]))
        else:
            result = await tool_registry.execute(value["tool"], state, **value["arguments"])
        if call_id and call_id in unresolved:
            from core.llm import LLMMessage

            actual = LLMMessage(role="tool", tool_call_id=call_id, name=value["tool"],
                                content=json.dumps(result, ensure_ascii=False))
            # Replace the protocol repair placeholder, or close the actual saved
            # assistant call. This is the original result identity, not a new call.
            from core.conversation_store import _place_tool_receipt, render_context_change

            updated = list(messages)
            _place_tool_receipt(updated, actual)
            render_context_change(state, messages, updated, turn=turn, source="job_wait_resumed")
        else:
            _inject_notice(
                state, messages, turn=turn, source="job_wait_resumed",
                text=marker + "\nHarness resumed the selected job wait:\n"
                + json.dumps(result, ensure_ascii=False),
            )
        _persist_messages_checkpoint(state, messages, turn=turn)
    acknowledge(state)
