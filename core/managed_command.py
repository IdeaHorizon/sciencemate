"""One owned shell operation. A wait checkpoint contains no executable payload."""
from __future__ import annotations

import asyncio
import subprocess
import time

from core import cancellation, job_wait, jobs, resource_budget, sandbox, secrets
from shared.lib.json_file import read_object, write_object


def _owner(state):
    return {k: str(getattr(state, k, "") or "") for k in
            ("project_id", "session_id", "run_id", "parent_dispatch_id")}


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


def _release(state, identity, status, binding):
    jobs.update(state, identity["ledger"], status=status)
    if status != "unknown":
        elapsed = max(0.0, time.time() - binding["started"])
        resource_budget.release(state, job_key=identity["name"],
                                actual_core_hours=binding["cores"] * elapsed / 3600)


async def _stop(state, identity, binding):
    stopped = await asyncio.to_thread(sandbox.stop_container, identity["name"],
                                      remove=False, expected_container_id=identity["id"])
    _release(state, identity, "cancelled" if stopped else "unknown", binding)
    state.append_transcript("managed_command_stop", identity=identity, confirmed=stopped)
    if not stopped:
        raise cancellation.ExecutionCleanupError("Managed job stop not confirmed")


async def observe(state, identity):
    """Resume only by identity. Neither a missing record nor a lost reply allows submission."""
    found = _binding(state, identity)
    unknown = dict(status="unknown", job_id=identity["name"], do_not_resubmit=True,
                   safe_to_retry=False, execution_outcome="unconfirmed")
    if not found:
        return unknown
    from core import work_progress
    folder, _, binding = found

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
        fact = await job_wait.poll(state, inspect, lambda item: not item.get("running"))
        if fact.get("observation_cutoff"):
            await _stop(state, identity, binding)
            return dict(unknown, status="incomplete", observation_cutoff=fact["observation_cutoff"])
    except (cancellation.RunCancelled, asyncio.CancelledError):
        await _stop(state, identity, binding)
        raise

    result = unknown
    status = "unknown"
    if fact.get("status") == "exited" and isinstance(fact.get("exit_code"), int):
        rc = fact["exit_code"]
        record = read_object(folder / "record.json")
        timed_out = record.get("walltime_exceeded")
        status = "done" if rc == 0 and not timed_out else "failed"
        result = dict(status="timeout" if timed_out else "error" if rc else "success",
                      job_id=identity["name"], returncode=rc,
                      stdout_tail=_tail(folder / "stdout", 3000),
                      stderr_tail=_tail(folder / "stderr", 1500))
        if timed_out:
            result.update(timeout_s=binding["limit"], safe_to_retry=False)
    _release(state, identity, status, binding)
    state.append_transcript("job_wait_observed", identity=identity, wait_outcome=result["status"])
    job_wait.finish(state)
    if "work_progress" in fact:
        result = {**result, "work_progress": fact["work_progress"]}
    return secrets.redact(result)


async def run(state, cmd, cwd, wall, profile, timeout):
    from core.capability_grants import gpu_lease
    from core.research_deadline import remaining
    from shared.lib.shell import posix_shell_argv

    if wall.ephemeral or not wall.writable_roots:
        return dict(status="error", error="Read-only probes cannot start persistent jobs")
    previous = job_wait.load(state)
    if previous and not previous.get("finished"):
        raise ValueError("Another job wait owns this run")
    for entry in jobs.load(state, only_open=True):
        if entry.run_id == state.run_id and entry.purpose == "run_bash" and entry.scheduler_job_id:
            # Never replay an ambiguous side effect. Only the bound supervisor can settle it.
            return dict(status="unknown", job_id=entry.scheduler_job_id,
                        do_not_resubmit=True, safe_to_retry=False)
    limit = timeout
    left = remaining(state)
    if left is not None:
        if left < 1:
            return dict(status="incomplete", observation_cutoff="research_deadline")
        limit = min(limit, int(left))
    limits = sandbox.limits_for_profile(profile, walltime_seconds=limit)
    if not sandbox.SandboxCeiling.from_environment().admits(limits):
        raise sandbox.SandboxContractError("Command exceeds the operator ceiling")
    lease = gpu_lease(state)
    launch = sandbox.prepare_launch(
        posix_shell_argv(cmd), cwd=cwd, writable_roots=wall.writable_roots,
        readonly_roots=wall.readonly_roots, state=state, limits=limits,
        detached=True, managed_command=True, budget_cores=limits.cpus,
        budget_walltime_hours=limit / 3600,
        gpus=len(lease.indices) if lease else 0, gpu_lease=lease,
    )
    folder = launch.control_dir
    name = launch.container_name
    ledger = jobs.declare(state, purpose="run_bash", scheduler_job_id=name,
                          resources=f"{limits.cpus} CPU")
    identity = dict(name=name, id=read_object(folder / "record.json")["runtime_id"],
                    ledger=ledger.job_id)
    binding = dict(owner=_owner(state), identity=identity, started=time.time(),
                   cores=limits.cpus, limit=limit)
    try:
        write_object(folder / "command.json", binding)
        job_wait.register(state, "run_bash", {}, identity)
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
