"""One owned shell operation. A wait checkpoint contains no executable payload."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shlex
import subprocess
import time

from core import cancellation, job_wait, jobs, research_isolation, resource_budget, sandbox, secrets
from shared.lib.json_file import read_object, write_object


def _owner(state):
    return {k: str(getattr(state, k, "") or "") for k in
            ("project_id", "session_id", "run_id", "parent_dispatch_id")}


def _bound_command(state, cmd, environment):
    """Bind the default names, including exec/env and nested shells.

    A job-wide PYTHONPATH would also redirect explicitly selected interpreters.
    Launchers belong to the run's control area, never a writable work directory.
    """
    from shared.lib.private_files import mkdir_private
    from shared.tools.library.python_exec import _runtime_path

    directory = Path(state.root).resolve() / ("python-bin-" + environment["runtime_ref"].split(":")[1])
    if directory.resolve() != directory:
        raise ValueError("Redirected Python launcher directory")
    mkdir_private(directory)
    executable = environment["interpreter"]
    packages = environment["pythonpath"]
    path = _runtime_path(directory)
    if os.name == "nt" and environment["execution_target"] == "local":
        # Native Windows uses Git Bash for model commands.
        path = f"/{directory.drive[0].lower()}{directory.as_posix()[2:]}"
        executable = Path(executable).as_posix()
    source = ("#!/bin/sh\n"
              + (f"export PYTHONPATH={shlex.quote(packages)}\n" if packages else "")
              + f'exec {shlex.quote(executable)} "$@"\n').encode()
    for name in ("python", "python3"):
        wrapper = directory / name
        if wrapper.is_symlink():
            raise ValueError("Redirected Python launcher")
        if not wrapper.exists():
            with wrapper.open("xb") as stream:
                stream.write(source)
            wrapper.chmod(0o500)
        if not wrapper.is_file() or wrapper.read_bytes() != source or not os.access(wrapper, os.X_OK):
            raise ValueError("Python launcher is unavailable or changed")
    return f'export PATH={shlex.quote(path)}:"$PATH"\n' + cmd


def _binding(state, identity):
    found = sandbox._job_record(identity["name"])
    if not found:
        return None
    folder, record = found
    if record.get("runtime_id") != identity["id"] or record.get("name") != identity["name"]:
        return None
    binding = read_object(folder / "command.json")
    if binding["owner"] != _owner(state) or binding["identity"] != identity:
        raise ValueError("Managed command belongs to a different dispatch")
    return folder, record, binding


def _tail(path, limit):
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - limit))
        return stream.read(limit).decode("utf-8", "replace")


def _release(state, identity, status, binding, *, ended_at=None):
    jobs.update(state, identity["ledger"], status=status)
    if status != "unknown":
        _forget(state, identity)
        elapsed = max(0.0, (ended_at or time.time()) - binding["started"])
        resource_budget.release(state, job_key=identity["name"],
                                actual_core_hours=binding["cores"] * elapsed / 3600)


async def _stop(state, identity, binding):
    stopped = await asyncio.to_thread(sandbox.stop_container, identity["name"],
                                      remove=False, expected_container_id=identity["id"])
    _release(state, identity, "cancelled" if stopped else "unknown", binding)
    state.append_transcript("managed_command_stop", identity=identity, confirmed=stopped)
    if not stopped:
        raise cancellation.ExecutionCleanupError("Managed job stop not confirmed")


_OBSERVATIONS = "_managed_command_observations"


def _forget(state, identity):
    pending = state.hook_state.get(_OBSERVATIONS, {})
    call_id = identity.get("tool_call_id")
    if pending.get(call_id) == identity:
        del pending[call_id]
        if not pending:
            state.hook_state.pop(_OBSERVATIONS, None)


def _unknown(state, name):
    receipt = dict(status="unknown", job_id=name, do_not_resubmit=True,
                   safe_to_retry=False, execution_outcome="unconfirmed")
    if research_isolation.active(state):
        receipt["outcome"] = "unknown"
    return receipt


def _exit_receipt(folder, record, identity, binding, rc):
    timed_out = record.get("walltime_exceeded")
    status = "done" if rc == 0 and not timed_out else "failed"
    result = dict(status="timeout" if timed_out else "error" if rc else "success",
                  job_id=identity["name"], returncode=rc,
                  stdout_tail=_tail(folder / "stdout", 3000),
                  stderr_tail=_tail(folder / "stderr", 1500))
    if timed_out:
        result.update(timeout_s=binding["limit"], safe_to_retry=False,
                      resource="walltime", error_code="sandbox_resource_exhausted")
    result.update({key: binding[key] for key in ("shell_boundary", "environment") if key in binding})
    return status, result


def _read_exit(state, identity):
    # One snapshot from the original supervisor. No polling, command launcher,
    # cancellation, or access to the run's possibly unrelated current wait.
    found = _binding(state, identity)
    if not found:
        return None
    folder, record, binding = found
    rc = record.get("exit_code")
    if record.get("status") != "exited" or type(rc) is not int:
        return None
    status, result = _exit_receipt(folder, record, identity, binding, rc)
    return binding, record.get("ended_at"), status, result


def _retain_running(state, identity):
    """Keep Stop and the wall deadline attached to a yielded native supervisor.

    The original dispatch still owns result delivery and budget reconciliation.
    A worker reattaches this guard only after checking the exact same binding.
    """
    owner = research_isolation.root(state)
    execution = cancellation.execution_for(owner)
    key = f"managed-observation:{identity['id']}"
    if any(t.get_name() == key and not t.done() for t in execution.tasks):
        return
    found = _binding(state, identity)
    if not found:
        return
    _, record, binding = found
    if record.get("status") not in {"starting", "running"} or not record.get("pid"):
        return

    async def inspect():
        fact = await asyncio.to_thread(sandbox.inspect_container, identity["name"])
        return fact if fact.get("id") == identity["id"] else {}

    async def watch():
        try:
            fact = await job_wait.poll(owner, inspect, lambda row: not row.get("running"),
                                       steady_interval=2.0)
            if not fact.get("observation_cutoff"):
                return
        except (cancellation.RunCancelled, asyncio.CancelledError):
            if not execution.signal:
                raise  # Worker teardown is not permission to terminate the process.
        await _stop(state, identity, binding)

    execution.create_task(watch(), name=key)


async def check_original(state, identity, call_id):
    """Reconcile one held job with a single read, never by re-executing its shell."""
    anchor = getattr(state, "_tool_dispatches", {}).get(call_id)
    if not (call_id and anchor and isinstance(identity, dict)
            and identity.get("tool_call_id") == call_id and identity.get("dispatch_anchor") == anchor
            and all(identity.get(key) for key in ("name", "id", "ledger"))):
        return None
    job_wait.check_cancelled(state)
    if state.hook_state.setdefault(_OBSERVATIONS, {}).setdefault(call_id, identity) != identity:
        return None
    try:
        async with asyncio.timeout(3):
            observed = await asyncio.to_thread(_read_exit, state, identity)
            if observed is None and research_isolation.active(state):
                _retain_running(state, identity)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if observed is None:
        return None
    job_wait.check_cancelled(state)
    binding, ended_at, status, result = observed
    _release(state, identity, status, binding, ended_at=ended_at)
    state.append_transcript("managed_command_reconciled", identity=identity, status=result["status"])
    return secrets.redact(job_wait.explain_interruption(result))


async def recover(arguments, *, state, tool_call_id):
    if arguments.get("managed") is not True or not (
            research_isolation.active(state) or tool_call_id in research_isolation.held_names(state)):
        return None
    identity = state.hook_state.get(_OBSERVATIONS, {}).get(tool_call_id)
    result = await check_original(state, identity, tool_call_id)
    if result is not None:
        return {"result": result}


async def observe(state, identity):
    """Resume only by identity. Neither a missing record nor a lost reply allows submission."""
    unknown = _unknown(state, identity["name"])
    try:
        found = _binding(state, identity)
    except (OSError, ValueError, KeyError):
        if not research_isolation.active(state):
            raise
        return unknown
    if not found:
        return unknown
    from core import work_progress
    folder, _, binding = found
    launch_facts = {key: binding[key] for key in ("shell_boundary", "environment") if key in binding}
    unknown.update(launch_facts)

    async def inspect():
        fact = sandbox.inspect_container(identity["name"])
        if fact.get("id") != identity["id"]:
            return {}
        data = await asyncio.to_thread(work_progress.observe_file, state, identity["name"],
                                       folder / "stdout", terminal=not fact.get("running"))
        from core.supervision import observe_issue
        result = {**fact, **work_progress.report(data)}
        await observe_issue(state, result)
        return result

    try:
        limit = (job_wait._RESEARCH_OBSERVATION_S
                 if identity.get("dispatch_anchor") and research_isolation.active(state) else None)
        fact = await job_wait.poll(state, inspect, lambda item: not item.get("running"), max_wait_s=limit)
        if fact.get("observation_cutoff"):
            await _stop(state, identity, binding)
            return dict(unknown, status="incomplete", observation_cutoff=fact["observation_cutoff"])
    except (cancellation.RunCancelled, asyncio.CancelledError):
        await _stop(state, identity, binding)
        raise

    result = unknown
    status = "unknown"
    if fact.get("running") and limit is not None:
        _retain_running(state, identity)
        state.append_transcript("research_job_still_running", job_id=identity["name"])
        job_wait.finish(state)
        return dict(unknown, wait_outcome="wait_elapsed_running",
                    research_followup="本地受管命令仍在执行。保留原作业，继续独立核查，不重投。")
    if fact.get("status") == "exited" and isinstance(fact.get("exit_code"), int):
        rc = fact["exit_code"]
        record = read_object(folder / "record.json")
        status, result = _exit_receipt(folder, record, identity, binding, rc)
    _release(state, identity, status, binding)
    state.append_transcript("job_wait_observed", identity=identity, wait_outcome=result["status"])
    job_wait.finish(state)
    if "work_progress" in fact:
        result = {**result, "work_progress": fact["work_progress"]}
    return secrets.redact(result)


def _pending_command(state):
    previous = job_wait.load(state)
    if previous and not previous.get("finished"):
        raise ValueError("Another job wait owns this run")
    for entry in jobs.load(state, only_open=True):
        if entry.run_id == state.run_id and entry.purpose == "run_bash" and entry.scheduler_job_id:
            # Never replay an ambiguous side effect. Only the bound supervisor can settle it.
            if research_isolation.active(state):
                return _unknown(state, entry.scheduler_job_id)
            return dict(status="unknown", job_id=entry.scheduler_job_id,
                        do_not_resubmit=True, safe_to_retry=False)


async def run(state, cmd, cwd, wall, profile, timeout):
    from core.execution_context_facts import restricted_read_refusal, shell_boundary
    from core.research_deadline import remaining
    from shared.lib.shell import posix_shell_argv
    from shared.tools.library.python_exec import managed_python_environment

    if wall.ephemeral or not wall.writable_roots:
        return dict(status="error", error="Read-only probes cannot start persistent jobs")
    if pending := _pending_command(state):
        return pending
    left = remaining(state)
    if left is not None and left < 1:
        return dict(status="incomplete", observation_cutoff="research_deadline")
    if sandbox.research_read_grants(state, managed=True) and (refusal := restricted_read_refusal()):
        return refusal
    prepared = await managed_python_environment(
        state, timeout=min(timeout, int(left)) if left is not None else timeout)
    if prepared["status"] != "success":
        return prepared
    environment = prepared.get("environment")
    if environment:
        # An existing wait takes precedence even if another task registered it
        # while the read-only Python probe yielded to the event loop.
        if pending := _pending_command(state):
            return pending
        try:
            cmd = _bound_command(state, cmd, environment)
        except (OSError, ValueError) as exc:
            return dict(status="error", reason="python_launcher_unavailable", error=str(exc),
                        code_executed=False)
    limit = timeout
    left = remaining(state)
    if left is not None:
        if left < 1:
            return dict(status="incomplete", observation_cutoff="research_deadline")
        limit = min(limit, int(left))
    limits = sandbox.limits_for_profile(profile, walltime_seconds=limit)
    if not sandbox.SandboxCeiling.from_environment().admits(limits):
        raise sandbox.SandboxContractError("Command exceeds the operator ceiling")
    launch = sandbox.prepare_launch(
        posix_shell_argv(cmd), cwd=cwd, writable_roots=wall.writable_roots,
        readonly_roots=wall.readonly_roots, state=state, limits=limits,
        detached=True, managed_command=True, budget_cores=limits.cpus,
        budget_walltime_hours=limit / 3600,
    )
    folder = launch.control_dir
    name = launch.container_name
    ledger = jobs.declare(state, purpose="run_bash", scheduler_job_id=name,
                          resources=f"{limits.cpus} CPU")
    identity = dict(name=name, id=read_object(folder / "record.json")["runtime_id"],
                    ledger=ledger.job_id)
    call_id = state.hook_state.get("_current_tool_call_id_being_executed")
    anchor = getattr(state, "_tool_dispatches", {}).get(call_id)
    if call_id and anchor and research_isolation.active(state):
        identity.update(tool_call_id=call_id, dispatch_anchor=anchor)
    if environment:
        identity["runtime_ref"] = environment["runtime_ref"]
    binding = dict(owner=_owner(state), identity=identity, started=time.time(), shell_boundary=shell_boundary(),
                   cores=limits.cpus, limit=limit)
    if environment:
        binding["environment"] = environment
    try:
        write_object(folder / "command.json", binding)
        job_wait.register(state, "run_bash", {}, identity)
        if "dispatch_anchor" in identity:
            state.hook_state.setdefault(_OBSERVATIONS, {})[call_id] = identity
    except BaseException:
        jobs.update(state, ledger.job_id, status="failed")
        resource_budget.release(state, job_key=name, aborted=True)
        launch.cleanup()
        raise
    # Publish the wait *before* the only submit. On interruption during submit,
    # settle the launcher before acting on cancellation. Its stdout is not the receipt.
    task = asyncio.create_task(asyncio.to_thread(
        subprocess.run, launch.argv, capture_output=True, timeout=30, check=False))
    try:
        await asyncio.shield(task)
    except (cancellation.RunCancelled, asyncio.CancelledError):
        await asyncio.gather(task, return_exceptions=True)
        await _stop(state, identity, binding)
        raise
    except (OSError, subprocess.TimeoutExpired):
        pass  # reconcile the original job below, even if the launch reply was lost
    return await observe(state, identity)
