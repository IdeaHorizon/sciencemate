"""Process-owned bridge from Harness tools to authenticated Project Resources."""

from __future__ import annotations

import hashlib
import json
import re

_handler = None
_bindings = None


TERMINAL_STATES = frozenset({"succeeded", "completed", "failed", "cancelled", "timed_out"})
ACTIVE_STATES = frozenset({"launching", "running"})


def ssh_binding_sha256(row: dict) -> str:
    """Stable identity shared by the Experiment ledger and authenticated SSH service."""
    binding = {key: row.get(key) for key in (
        "id", "project_id", "created_by_user_id", "endpoint", "workspace_binding"
    )}
    binding["ssh"] = (row.get("config") or {}).get("ssh")
    encoded = json.dumps(binding, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def submission_id(resource_id, params):
    # The authenticated SSH bridge uses the original (untrimmed) key.
    key = params.get("idempotency_key")
    if not isinstance(key, str) or not key.strip() or len(key) > 200:
        return None
    return hashlib.sha256(f"{resource_id}:{key}".encode()).hexdigest()[:32]


def matches_submission(state, resource_id, params, result, *, cancel=False):
    # The SSH supervisor verifies the full request digest against the original
    # record during lookup, including cwd resolved on the remote account.
    digest = result.get("request_digest")
    job_id = params.get("job_id") if cancel else submission_id(resource_id, params)
    return (
        result.get("status") == "success"
        and isinstance(job_id, str)
        and re.fullmatch("[0-9a-f]{32}", job_id) is not None
        and result.get("project_id") == str(state.project_id)
        and result.get("resource_id") == resource_id
        and result.get("job_id") == job_id
        and isinstance(digest, str)
        and re.fullmatch("[0-9a-f]{64}", digest) is not None
        and (cancel or result.get("input_manifest_sha256") == params.get("input_manifest_sha256"))
        and isinstance(result.get("state"), str)
        and result["state"] in ACTIVE_STATES | TERMINAL_STATES
        and (result["state"] != "succeeded" or result.get("exit_code") == 0)
    )


def install(handler, bindings=None):
    global _handler, _bindings
    _handler, _bindings = handler, bindings


async def bound_resources(state):
    if _bindings is None:
        return ()
    try:
        from core.job_wait import read_observation
        return tuple(await read_observation(state, _bindings(state)))
    except Exception as exc:
        state.append_transcript("resource_visibility_unavailable", error=type(exc).__name__)
        return ()


async def call(state, action, **params):
    if _handler is None:
        return dict(
            status="error",
            error="Project Resources execution bridge is not installed in this runtime",
        )
    try:
        if action in {"list", "status", "jobs", "lookup"}:
            from core.job_wait import read_observation
            identity = {k: params[k] for k in ("resource_id", "job_id") if k in params}
            result = await read_observation(state, _handler(state, action, params), identity=identity)
        else:
            result = await _handler(state, action, params)
    except Exception as exc:
        return dict(
            status="error",
            error=getattr(exc, "detail", str(exc)),
            retryable=getattr(exc, "status_code", 500) in (500, 502, 503, 504),
        )
    if action == "connect" and result.get("status") == "success":
        state.hook_state["_refresh_resource_bindings"] = True
    state.append_transcript(
        "remote_resource_operation",
        action=action,
        resource_id=result.get("resource_id") or (result.get("resource") or {}).get("id"),
        job_id=result.get("job_id"),
        remote_state=result.get("state"),
    )
    return result


async def wait(
    state,
    resource_id: str,
    job_id: str,
    *,
    poll_interval_s=None,
    max_wait_s=None,
    resume_tool="remote_job",
    resume_arguments=None,
    expected_binding_sha256=None,
) -> dict:
    """Yield to the harness for one exact SSH job, not a command/pgrep loop.

    Every observation still goes through the authenticated bridge. The remote
    record remains authoritative; a failed connection never becomes job failure.
    """
    from core import job_wait

    arguments = resume_arguments or {
        key: value
        for key, value in dict(
            action="wait",
            resource_id=resource_id,
            job_id=job_id,
            poll_interval_s=poll_interval_s,
            max_wait_s=max_wait_s,
        ).items()
        if value is not None
    }
    previous = job_wait.load(state)
    same_wait = previous and previous["tool"] == resume_tool and previous["arguments"] == arguments
    expected = (
        previous["identity"] if previous and (same_wait or not previous.get("finished")) else None
    )
    registered = False
    failures = 0

    binding = (
        {} if expected_binding_sha256 is None else {"expected_binding_sha256": expected_binding_sha256}
    )

    async def observe():
        nonlocal expected, failures, registered
        result = await call(state, "status", resource_id=resource_id, job_id=job_id, **binding)
        if result.get("status") != "success":
            failures += 1
            return {
                **result,
                "wait_outcome": "connection_unconfirmed",
                "job_id": job_id,
                "resource_id": resource_id,
                "do_not_resubmit": True,
            }
        identity = {
            key: result.get(key)
            for key in ("project_id", "resource_id", "job_id", "request_digest")
        }
        if (
            identity["project_id"] != str(state.project_id)
            or identity["resource_id"] != resource_id
            or identity["job_id"] != job_id
            or not identity["request_digest"]
            or (expected is not None and identity != expected)
        ):
            return dict(
                status="error",
                error="Job wait identity does not match the selected job",
                wait_outcome="identity_mismatch",
                do_not_resubmit=True,
            )
        failures = 0
        if not registered:
            expected = identity
            job_wait.register(state, resume_tool, arguments, identity)
            registered = True
        stdout = result.get("stdout")
        from core import work_progress
        source = f"{resource_id}/{job_id}/{identity['request_digest']}"
        lines = stdout.splitlines() if isinstance(stdout, str) else ()
        data = work_progress.ingest(state, source, lines)
        from core.supervision import observe_issue
        result = {**result, **work_progress.report(data)}
        await observe_issue(state, result)
        return result

    def done(result):
        if result.get("status") != "success":
            return not result.get("retryable") or failures >= 3
        return result.get("state") not in ("launching", "running")

    try:
        result = await job_wait.poll(
            state,
            observe,
            done,
            interval=poll_interval_s,
            steady_interval=30.0,
            max_wait_s=max_wait_s,
        )
    except job_wait.RunCancelled:
        state.append_transcript(
            "job_wait_cancelled",
            identity=expected,
            note="Wait stopped; use managed cancel to terminate the remote job",
        )
        job_wait.acknowledge(state)
        raise
    state.append_transcript(
        "job_wait_observed",
        identity=expected,
        remote_state=result.get("state"),
        wait_outcome=result.get("wait_outcome"),
    )
    if registered:
        job_wait.finish(state)
    if result.get("observation_cutoff"):
        result.update(status="incomplete", job_id=job_id, resource_id=resource_id,
                      wait_outcome="research_deadline")
    return result
