"""Project Resources SSH backend for Experiment's existing job lifecycle."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shlex
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any
from weakref import WeakValueDictionary

from core import remote_resources, research_isolation
from core.secrets import is_sensitive_path
from core.side_effect_contract import promised_read_only
from shared.lib import dangerous_commands

from . import bash_semantics, job_settlement, ledger, persistence, shell_plan, slurm_files
from .execution_context import capture as capture_context
from .input_admission import check_consumed_input
from .timeout_escalation import looks_backgrounded

SCHEDULER = "ssh"
_FILE_LIMIT = 8 * 1024 * 1024  # current Project Resources per-file transport limit
_TERMINAL = {
    "succeeded": "COMPLETED",
    "failed": "FAILED",
    "cancelled": "CANCELLED",
    "timed_out": "TIMEOUT",
}
_ACTIVE = {"running", "launching"}
_SUBMISSION_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _job_scope(kind: str, resource_id: str, binding_sha256: str | None) -> dict[str, str] | None:
    """Core matches the target exactly. Reconnecting by name can reuse an SSH resource ID.

    Reuse the binding frozen by the job protocol. No reusable scope for historical
    receipts without a binding, and no fallback to old ID-only session grants.
    """
    if not binding_sha256:
        return None
    return {"kind": kind, "scheduler": SCHEDULER, "target": f"{resource_id}@{binding_sha256}"}


def _new_job_approval(state: Any, resource: dict, bound: tuple[str, ...]) -> str:
    """Explain Core's current gate, never authorize execution from a preview.

    Only fresh submissions have this gate. Recovery uses the original intent.
    A command, resource label or model-provided task cannot create a grant.
    """
    from core import approvals, execution_target, pause_driver

    from . import resource_manager as rm

    if dangerous_commands.bypass_enabled():
        return "bypass_enabled"
    if resource["resource_id"] in bound:
        return "project_bound"
    category = rm._managed_job_confirmation_category(action="submit", scheduler=SCHEDULER)
    if dangerous_commands.preauthorized(category):
        return "category_preauthorized"
    scope = _job_scope("external_job_submit", resource["resource_id"], resource["binding_sha256"])
    if approvals.match_session_grant(state, scope, execution_target=execution_target.current().spec) is not None:
        return "session_grant"
    return "unattended_would_deny" if pause_driver.unattended() else "confirmation_required"


async def discover(state: Any, resource_id: str | None = None) -> dict:
    result = await _list_resources(state, resource_id)
    resources = result["project_resources"]
    if resources:
        read_only = promised_read_only(state) is not None
        bound = () if read_only else await remote_resources.bound_resources(state)
        for resource in resources:
            resource["new_job_approval"] = (
                "read_only" if read_only else _new_job_approval(state, resource, bound)
            )
    return result


def _already_challenged(state: Any) -> bool:
    """A prior decision for this exact dispatch still belongs to Core.

    A resource ID can become bound or change accounts while an offer is open.
    Never turn that offer (or its denial) into a fresh project submission.
    """
    from core import approvals

    operation = approvals.current_operation(state)
    if operation is None:
        return False
    operation_id = approvals.invocation_arguments_digest(operation)
    try:
        approvals._path(state, operation_id).stat()
    except FileNotFoundError:
        return False
    return True


async def _list_resources(state: Any, resource_id: str | None, *, cleanup=False) -> dict:
    scope = {"cleanup_resource_id": resource_id} if cleanup and resource_id else {}
    listing = await remote_resources.call(state, "list", **scope)
    if listing.get("status") != "success":
        return {"project_resources": [], "project_resources_status": "unavailable"}
    resources = []
    for row in listing.get("resources", []):
        if (
            row.get("provider") != "ssh"
            or row.get("resource_type") != "compute"
            or (row.get("is_enabled") is not True
                and not (scope and row.get("is_enabled") is False))
            or (resource_id and row.get("id") != resource_id)
        ):
            continue
        observation = (row.get("config") or {}).get("observation") or {}
        resources.append(
            {
                "resource_id": row["id"],
                "name": row.get("name"),
                "binding_sha256": remote_resources.ssh_binding_sha256(row),
                "execution_backend": SCHEDULER,
                "execution_boundary": "remote_account",
                "remote_write_isolation": "missing",
                "health_status": row.get("health_status", "unknown"),
                "observation": {
                    key: observation[key]
                    for key in (
                        "observed_at",
                        "cpu_count",
                        "memory_total_bytes",
                        "gpu_csv",
                        "schedulers",
                        "isolation",
                    )
                    if key in observation
                },
            }
        )
    return {"project_resources": resources, "project_resources_status": "observed"}


async def _binding_error(
    state: Any, resource_id: str, expected: str | None, *, cleanup=False
) -> str | None:
    """Check project metadata locally, without opening a connection to a replacement host."""
    resources = (await _list_resources(state, resource_id, cleanup=cleanup))["project_resources"]
    if len(resources) != 1:
        return "ssh_resource_unavailable"
    if resources[0]["binding_sha256"] != expected:
        return "ssh_resource_binding_changed"
    return None


async def _job_binding_error(state: Any, intent: dict, *, cleanup=False) -> str | None:
    return await _binding_error(
        state, intent["ssh_request"]["resource_id"], intent.get("resource_binding_sha256"),
        cleanup=cleanup
    )


async def _job_binding_block(state: Any, intent: dict, *, cleanup=False) -> dict | None:
    if not (problem := await _job_binding_error(state, intent, cleanup=cleanup)):
        return None
    return {
        **_unresolved(intent),
        "reason": problem,
        "error": "Restore the original SSH connection to manage this job. Do not resubmit.",
    }


async def _check_transfer_binding(state: Any, intent: dict) -> None:
    if problem := await _job_binding_error(state, intent):
        raise OSError(f"{problem}: restore the original SSH connection for file transfer")


def _relative(value: str, *, directory: bool = False) -> str:
    path = PurePosixPath(value)
    if (
        not value.strip()
        or value.startswith(("~", "/"))
        or "\\" in value
        or len(value) > 200
        or any(ord(char) < 32 for char in value)
        or any(part in {"..", ".git", ".ssh", ".research", ".harness"} for part in path.parts)
        or (not directory and str(path) == ".")
    ):
        raise ValueError("expected an application-relative POSIX path without traversal")
    return str(path)


def _error(reason: str, error: str, **fields: Any) -> dict:
    return {"status": "error", "reason": reason, "error": error, "scheduler": SCHEDULER, **fields}


def _remote_mutation_refusal(state: Any) -> dict | None:
    if promised_read_only(state) is not None:
        return _error("read_only", "This run has no authority to change the remote account.")
    return None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _output_paths(paths: list[str] | None) -> list[str]:
    # Exact files keep discovery and observations bounded by the bridge reply.
    normalized = sorted({_relative(path) for path in paths or []})
    if len(normalized) > 16:
        raise ValueError("declare at most 16 exact output files for SSH collection")
    return normalized


async def _snapshot(state: Any, request: dict, binding_sha256: str) -> dict:
    paths = request["output_paths"]
    if not paths:
        return {"entries": {}, "root_coverage": [], "truncated": False}
    command = shlex.join(slurm_files._argv("project_file_snapshot", {"paths": paths}))
    result = await remote_resources.call(
        state,
        "exec",
        expected_binding_sha256=binding_sha256,
        resource_id=request["resource_id"],
        cwd=request["cwd"],
        command=command,
        timeout=30,
    )
    if result.get("status") != "success" or result.get("exit_code") != 0:
        raise OSError("project SSH output observation unavailable")
    snapshot = json.loads(result.get("stdout") or "")
    cwd = PurePosixPath(snapshot["cwd"])
    if not cwd.is_absolute() or not str(cwd).endswith("/" + request["cwd"]):
        raise ValueError("observed working directory does not match the submitted SSH workspace")
    expected = {str(cwd / path) for path in paths}
    if (
        set(snapshot["entries"]) != expected
        or {entry["root"] for entry in snapshot["root_coverage"]} != expected
    ):
        raise ValueError("SSH file observation did not cover the exact output selection")
    return snapshot


def _intent_for(
    state: Any, job_id: str, nonce: str | None = None
) -> tuple[dict, list[dict]] | None:
    records = ledger.open_ledger(state).records()
    jobs = ledger.project_jobs(records)
    matching = [
        row
        for row in records
        if row.get("kind") == "intent"
        and row.get("scheduler") == SCHEDULER
        and (not nonce or row.get("nonce") == nonce)
        and job_id in {row["nonce"], (jobs.get(row["nonce"]) or {}).get("external_id")}
    ]
    return (matching[0], records) if len(matching) == 1 else None


def _unresolved(intent: dict, *, can_replay: bool = False) -> dict:
    return _error(
        "ssh_job_unconfirmed",
        "SSH job acceptance or current state is unconfirmed; query the same job.",
        state="unknown",
        do_not_resubmit=True,
        job_id=intent["nonce"],
        submission_nonce=intent["nonce"],
        resource_id=intent["ssh_request"]["resource_id"],
        next_action={"tool": "job_status", "scheduler": SCHEDULER, "job_id": intent["nonce"]},
        safe_retry_same_request=can_replay,
        **(
            {
                "retry_note": (
                    "If status stays unknown, repeat submit_job with the same job name, "
                    "resource, and inputs."
                )
            }
            if can_replay
            else {}
        ),
    )


def _bind(state: Any, intent: dict, result: dict) -> bool:
    nonce = intent["nonce"]
    led = ledger.open_ledger(state, write=True)
    job = ledger.project_jobs(led.records()).get(nonce) or {}
    if job.get("external_id"):
        return job["external_id"] == result["job_id"]
    led.append_once(
        "job_bound",
        f"ssh-job-bound:{nonce}",
        nonce=nonce,
        scheduler=SCHEDULER,
        external_id=result["job_id"],
    )
    return True


async def _submission(state: Any, action: str, intent: dict) -> dict:
    request = intent["ssh_request"]
    return await remote_resources.call(
        state,
        action,
        expected_binding_sha256=intent["resource_binding_sha256"],
        resource_id=request["resource_id"],
        command=request["command"],
        cwd=request["cwd"],
        timeout=request["timeout"],
        idempotency_key=intent["nonce"],
        input_manifest_sha256=request.get("input_manifest_sha256"),
    )


async def recover_submission(state: Any, dispatch: dict, resource_id: str | None) -> dict | None:
    """Authenticate the original launch. Do not start, cancel or collect a job."""
    rows = ledger.open_ledger(state).records()
    markers = [row for row in rows if row.get("kind") == "submission_attempted"
               and row.get("scheduler") == SCHEDULER and row.get("original_dispatch") == dispatch]
    if len(markers) != 1 or not resource_id:
        return None
    nonce = markers[0]["nonce"]
    intent, _ = _intent_for(state, nonce, nonce) or (None, [])
    if not intent or intent["ssh_request"]["resource_id"] != resource_id:
        return None
    # Project Resources lookup authenticates the stored command, cwd, timeout
    # and input manifest under the original key. It never starts an absent job.
    try:
        async with asyncio.timeout(5):
            if await _job_binding_error(state, intent, cleanup=True):
                return None
            result = await _submission(state, "lookup", intent)
    except TimeoutError:
        return None
    params = {"idempotency_key": nonce, "input_manifest_sha256": intent["ssh_request"].get("input_manifest_sha256")}
    if not remote_resources.matches_submission(state, resource_id, params, result):
        return None
    if not _bind(state, intent, result):
        return None
    return {"scheduler": SCHEDULER, "resource_id": resource_id,
            "submission_nonce": nonce, "job_id": result["job_id"]}


def _project_output_path(request: dict, observed_path: str) -> str:
    """Use Core's project-relative coordinates, not a redacted absolute prefix.

    The frozen snapshot already validated the exact output selection. Match
    only one original declared output under this intent's own job directory;
    never reverse redaction, guess an account home, or fetch an undeclared file.
    """
    path = PurePosixPath(observed_path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid frozen SSH output path")
    cwd = _relative(request["cwd"], directory=True)
    matches = [str(PurePosixPath(cwd) / _relative(name))
               for name in request["output_paths"]
               if path.as_posix().endswith("/" + str(PurePosixPath(cwd) / _relative(name)))]
    if len(matches) != 1:
        raise ValueError("frozen SSH file does not match one declared job output")
    return matches[0]


async def _collect(state: Any, terminal: dict, intent: dict, max_bytes: int) -> dict:
    request = intent["ssh_request"]
    # Local receipts remain usable offline. Only a fresh transfer needs the original host.
    observation = slurm_files._frozen_observation(terminal)
    report: dict[str, Any] = {"status": "complete", "files": [], "unavailable": []}
    candidates = set(observation.get("created", [])) | set(observation.get("modified", []))
    if observation.get("truncated") or observation.get("unknown"):
        report["status"] = "partial"
    for path in sorted(candidates):
        identity = observation["identities"][path]["after"]
        if identity.get("kind") != "file":
            continue
        try:
            digest = identity.get("sha256")
            size = identity["size"]
            if not digest or size > min(_FILE_LIMIT, max_bytes):
                raise ValueError("file exceeds the transfer budget or has no frozen SHA-256")
            root = slurm_files._mirror_root(state, terminal["nonce"])
            suffix = re.sub(r"[^A-Za-z0-9_.-]", "_", PurePosixPath(path).name)[-60:]
            local = root / (hashlib.sha256(path.encode()).hexdigest()[:24] + "_" + suffix)
            if not local.exists() and not local.is_symlink():
                await _check_transfer_binding(state, intent)
                received = await remote_resources.call(
                    state, "get", resource_id=request["resource_id"],
                    expected_binding_sha256=intent["resource_binding_sha256"],
                    path=_project_output_path(request, path),
                )
                if received.get("status") != "success":
                    raise OSError("SSH output transfer failed")
                data = base64.b64decode(received["content_base64"], validate=True)
                if (
                    len(data) != size
                    or hashlib.sha256(data).hexdigest() != digest
                    or received.get("sha256") != digest
                ):
                    raise ValueError("download differs from the frozen job output")
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
                        temporary = Path(stream.name)
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    # Windows cannot remove an open NamedTemporaryFile. Close
                    # the flushed object before linking/unlinking its name.
                    os.link(temporary, local)  # never overwrite an existing mirror
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
                max_bytes -= size
            persistence.fsync_directory(root)
            receipt = slurm_files._receipt(state, terminal, path, identity, local, digest)
            report["files"].append(
                {
                    "path": str(local),
                    "remote_path": path,
                    "sha256": digest,
                    "receipt_seq": receipt["seq"],
                }
            )
        except (OSError, ValueError, KeyError, ledger.LedgerError) as exc:
            report["status"] = "partial"
            report["unavailable"].append({"remote_path": path, "reason": str(exc)})
    _account_declared_outputs(report, request, observation)
    return report


def _account_declared_outputs(report: dict, request: dict, observation: dict) -> None:
    """A complete diff can still contain none of the requested files.

    Use only the original job window. Re-reading the live directory could
    attribute another writer's later result to an already terminal job.
    """
    remaining = {str(PurePosixPath(request["cwd"]) / path): path for path in request["output_paths"]}
    for item in report["files"] + report["unavailable"]:
        try:
            remaining.pop(_project_output_path(request, item["remote_path"]), None)
        except ValueError:
            continue
    if not remaining:
        return
    entries = (observation.get("remote_snapshot") or {}).get("entries") or {}
    by_project = {}
    for path, entry in entries.items():
        try:
            by_project[_project_output_path(request, path)] = (path, entry)
        except ValueError:
            continue
    for relative, name in remaining.items():
        path, entry = by_project.get(relative, (relative, {}))
        kind = entry.get("kind")
        if path in observation.get("unknown", ()) or kind in (None, "error"):
            reason = "identity_unavailable"
        elif kind == "missing":
            reason = "deleted" if path in observation.get("deleted", ()) else "missing"
        elif kind != "file":
            reason = "not_a_file"
        elif (observation.get("truncated") or path in observation.get("modified", ())
              or path in observation.get("created", ())):
            reason = "identity_unavailable"
        else:
            reason = "unchanged"
        report["unavailable"].append({"remote_path": path, "declared_path": name, "reason": reason})
    report["status"] = "partial"


async def _observe(state: Any, intent: dict, result: dict, max_bytes: int) -> dict:
    nonce = intent["nonce"]
    request = intent["ssh_request"]
    if result.get("status") != "success" or not result.get("job_id"):
        return _unresolved(intent)
    try:
        bound = _bind(state, intent, result)
    except (OSError, ledger.LedgerError):
        bound = False
    if not bound:
        return _unresolved(intent)
    physical = result.get("state")
    terminal_state = _TERMINAL.get(physical)
    if physical not in _ACTIVE and terminal_state is None:
        return _unresolved(intent)
    if not terminal_state:
        return {
            "status": "success",
            "scheduler": SCHEDULER,
            "state": physical,
            "scheduler_phase": "running",
            "job_id": result["job_id"],
            "submission_nonce": nonce,
            "resource_id": request["resource_id"],
            **({"cpu_activity": result["cpu_activity"]}
               if physical == "running" and isinstance(result.get("cpu_activity"), dict) else {}),
            "stdout": result.get("stdout"),
            "stderr": result.get("stderr"),
        }
    rc = result.get("exit_code")
    failed_to_start = physical == "failed" and rc is None and not result.get("pid")
    if (
        not result.get("finished_at")
        or (type(rc) is not int and not failed_to_start)
        or (physical == "succeeded" and rc != 0)
        or (physical == "failed" and rc == 0)
    ):
        return _unresolved(intent)
    existing = job_settlement.existing_terminal(state, nonce)
    if existing is None:
        marker = next(
            row
            for row in ledger.open_ledger(state).records()
            if row.get("kind") == "submission_attempted" and row.get("nonce") == nonce
        )
        before = marker["output_baseline"]
        if request["output_paths"] and (blocked := await _job_binding_block(state, intent)):
            # Keep the original job recoverable rather than freezing a new
            # host's output tree or a permanently incomplete snapshot.
            if blocked["reason"] == "ssh_resource_unavailable" and not await _job_binding_error(
                state, intent, cleanup=True
            ):
                # The original account still permits status and cancellation.
                # A disabled account cannot authorize a snapshot command.
                return {
                    **blocked,
                    "state": physical,
                    "job_id": result["job_id"],
                    "exit_code": rc,
                    "terminal_settlement": {"settled": False, "reason": "output_snapshot_pending"},
                    "error": (
                        "Job finished. Re-enable the original SSH account to collect outputs. "
                        "Do not resubmit."
                    ),
                }
            return blocked
        try:
            after = await _snapshot(state, request, intent["resource_binding_sha256"])
            output = {
                **slurm_files.remote_diff(before, after),
                "coordinate_space": "project_ssh",
                "baseline_seq": marker["seq"],
            }
        except (OSError, ValueError, KeyError, TypeError) as exc:
            output = {
                "created": [],
                "modified": [],
                "deleted": [],
                "unknown": [],
                "identities": {},
                "truncated": True,
                "status": "unavailable",
                "limitation": f"Terminal observed, but output identity unavailable: {exc}",
            }
        settled = job_settlement.settle_terminal(
            state,
            {
                "scheduler": SCHEDULER,
                "job_id": result["job_id"],
                "submission_nonce": nonce,
                "resource_id": request["resource_id"],
            },
            evidence={
                "source": "project_ssh_supervisor",
                "state": terminal_state,
                "exit_code": rc,
                "finished_at": result["finished_at"],
                "stdout": result.get("stdout"),
                "stderr": result.get("stderr"),
                "error": result.get("error"),
            },
            observed_by="project_ssh",
            output_observation=output,
        )
        if not settled.get("settled"):
            return {**_unresolved(intent), "terminal_settlement": settled.get("reason")}
        existing = settled["record"]
    return await _terminal_response(state, intent, existing, max_bytes)


async def _terminal_response(state: Any, intent: dict, terminal: dict, max_bytes: int) -> dict:
    from core import resource_budget as _resource_budget

    _resource_budget.release(state, job_key=str(intent.get("nonce") or ""))
    request = intent["ssh_request"]
    evidence = (terminal.get("raw") or {}).get("evidence") or {}
    return {
        "status": "success",
        "scheduler": SCHEDULER,
        "scheduler_phase": "terminal",
        "state": next(
            key for key, value in _TERMINAL.items() if value == terminal["derived_state"]
        ),
        "exit_code": terminal.get("exit_code"),
        "job_id": terminal["external_id"],
        "stdout": evidence.get("stdout"),
        "stderr": evidence.get("stderr"),
        "resource_id": request["resource_id"],
        "submission_nonce": intent["nonce"],
        "terminal_settlement": {"settled": True, "seq": terminal["seq"]},
        "output_collection": await _collect(state, terminal, intent, max_bytes),
    }


async def status(
    state: Any,
    job_id: str,
    nonce: str | None = None,
    *,
    max_bytes: int = 256 * 1024**2,
    cancel_reason: str | None = None,
) -> dict:
    intent, rows = _intent_for(state, job_id, nonce) or (None, [])
    if intent is None or not any(
        row.get("kind") == "submission_attempted" and row.get("nonce") == intent["nonce"]
        for row in rows
    ):
        reason, message = (
            ("ssh_job_not_owned", "No unique SSH job with this handle belongs to the current run.")
            if intent is None
            else ("ssh_job_not_submitted", "The submission did not cross the launch boundary.")
        )
        return _error(reason, message, job_id=job_id)
    if terminal := job_settlement.existing_terminal(state, intent["nonce"]):
        return await _terminal_response(state, intent, terminal, max_bytes)
    # Even a lookup sends the original command and working directory. Never
    # send these to a newly connected account under a recycled resource ID.
    if blocked := await _job_binding_block(state, intent, cleanup=True):
        return blocked
    result = await _submission(state, "lookup", intent)
    if result.get("status") != "success" or not result.get("job_id"):
        bound = ledger.project_jobs(rows).get(intent["nonce"], {}).get("external_id")
        return _unresolved(intent, can_replay=not bound and not research_isolation.active(state))
    if cancel_reason is not None and result.get("state") in _ACTIVE:
        if blocked := _remote_mutation_refusal(state):
            return blocked
        if blocked := await _job_binding_block(state, intent, cleanup=True):
            return blocked
        identity = {"resource_id": intent["ssh_request"]["resource_id"], "job_id": result["job_id"]}
        approval = _json(
            {"operation": "cancel_external_job", "identity": identity, "reason": cancel_reason}
        )
        approval_key = hashlib.sha256(approval.encode()).hexdigest()
        cancellation_key = f"ssh-cancel:{intent['nonce']}:{approval_key}"
        requested = any(row.get("idempotency_key") == cancellation_key for row in rows)
        if not requested and not dangerous_commands.bypass_enabled():
            if not dangerous_commands.is_confirmed(state, approval):
                return dangerous_commands.build_pause_payload(
                    state,
                    tool="cancel_job",
                    text=approval,
                    category="取消真实外部作业",
                    reusable_scope=_job_scope(
                        "cancel_job", identity["resource_id"], intent.get("resource_binding_sha256")
                    ),
                    preview=approval,
                )
        try:
            if not _bind(state, intent, result):
                return _unresolved(intent)
            ledger.open_ledger(state, write=True).append_once(
                "job_cancel_requested",
                cancellation_key,
                scheduler=SCHEDULER,
                nonce=intent["nonce"],
                external_id=result["job_id"],
                resource_id=identity["resource_id"],
                reason=cancel_reason,
            )
        except (OSError, ledger.LedgerError):
            return _error(
                "ssh_cancel_not_durable", "Cancellation was not sent; repair the Experiment ledger."
            )
        result = await remote_resources.call(
            state, "cancel", expected_binding_sha256=intent["resource_binding_sha256"], **identity
        )
        if result.get("status") != "success" or result.get("job_id") != identity["job_id"]:
            return _unresolved(intent)
    return await _observe(state, intent, result, max_bytes)


async def _stage(state: Any, intent: dict) -> None:
    request = intent["ssh_request"]
    for item in intent["stage_in"]:
        path = Path(item["src"])
        if is_sensitive_path(path):
            raise ValueError("protected files cannot be staged")
        with slurm_files._open_source(path) as source:
            data = source.read(_FILE_LIMIT + 1)
        digest = hashlib.sha256(data).hexdigest()
        if len(data) > _FILE_LIMIT or digest != item["sha256"]:
            raise ValueError("stage input exceeds the transfer limit or changed after approval")
        await _check_transfer_binding(state, intent)
        stored = await remote_resources.call(
            state,
            "put",
            expected_binding_sha256=intent["resource_binding_sha256"],
            resource_id=request["resource_id"],
            cwd=request["cwd"],
            path=item["dst"],
            content_base64=base64.b64encode(data).decode("ascii"),
        )
        if stored.get("status") != "success" or stored.get("sha256") != digest:
            raise OSError("SSH input staging could not be verified")


async def submit(
    state: Any,
    *,
    resource_id: str | None = None,
    command: str,
    dry_run: bool = True,
    workdir: str | None = None,
    output_paths: list[str] | None = None,
    job_name: str = "experiment_job",
    walltime_minutes: int | None = None,
    hard_deadline_s: int | None = None,
    foreground_wait_s: int | None = None,
    stage_in: list[dict] | None = None,
    execution_params: dict | None = None,
    input_package_artifact_id: str | None = None,
    input_package_bindings: dict | None = None,
    **unsupported: Any,
) -> dict:
    from . import resource_manager as rm

    if unsupported:
        return _error(
            "ssh_contract_unsupported",
            "SSH enforces walltime at the remote account boundary. "
            "Omit the unsupported options or select a backend that provides them.",
            unsupported=sorted(unsupported),
            job_submitted=False,
        )
    if blocked := rm._submission_static_validity_block(state, command):
        return {**blocked, "job_submitted": False}
    plan = shell_plan.prepare_job(command)
    if plan.source != command:
        if blocked := rm._submission_static_validity_block(state, plan.source):
            return {**blocked, "job_submitted": False}
    if looks_backgrounded(plan.source):
        return _error(
            "ssh_background_payload",
            "Submit each independent foreground payload as a managed job.",
            job_submitted=False,
        )
    if blocked := _remote_mutation_refusal(state):
        return {**blocked, "job_submitted": False}
    resources = (await _list_resources(state, resource_id))["project_resources"] if resource_id else []
    if len(resources) != 1:
        reason = "ssh_resource_unavailable" if resource_id else "ssh_resource_required"
        return _error(
            reason,
            "Select an enabled SSH resource available to this project from discover_resources.",
            job_submitted=False,
        )
    try:
        subdir = _relative(workdir or ".", directory=True)
        paths = _output_paths(output_paths)
        staged = rm._validate_stage_in(
            state, stage_in, remote=True, max_bytes=_FILE_LIMIT,
            script=bash_semantics.direct_shell_script(plan.source) if stage_in else None,
        )
        for item in staged:
            item["dst"] = _relative(item["dst"])
        staged = sorted(staged, key=lambda item: item["dst"])
        if set(paths) & {item["dst"] for item in staged}:
            raise ValueError("stage inputs and declared result files must be distinct")
        if len({item["dst"] for item in staged}) != len(staged):
            raise ValueError("stage destinations must be unique")
        if len(staged) > 16:
            raise ValueError("stage at most 16 files per SSH job")
        limits = (walltime_minutes * 60 if walltime_minutes is not None else None, hard_deadline_s)
        timeout = min((limit for limit in limits if limit is not None), default=86400)
        if not 0 < timeout <= 604800:
            raise ValueError("SSH walltime must be positive and no longer than seven days")
    except shell_plan.StagedScriptError as exc:
        return {**exc.report, "scheduler": SCHEDULER}
    except (OSError, ValueError) as exc:
        return _error("ssh_invalid_request", str(exc), job_submitted=False)
    if blocked := rm._ssh_submission_path_guard(
        "/job", "/job", [], command=plan.command, confine_to_workdir=True
    ):
        return blocked
    preamble = "set -eo pipefail\n"
    request = {
        "resource_id": resource_id,
        "command": preamble + plan.command,
        "timeout": timeout,
        "output_paths": paths,
    }
    binding_sha256 = resources[0]["binding_sha256"]
    confirmation = {
        "operation": "submit_external_job",
        "scheduler": SCHEDULER,
        **request,
        "job_name": job_name,
        "workdir": subdir,
        "stage_in": staged,
        "execution_params": execution_params,
        "input_package_artifact_id": input_package_artifact_id,
        "input_package_bindings": input_package_bindings,
    }
    planned_inputs = [{"src": item["src"], "dst": item["dst"]} for item in staged]
    # Retain the logical request key across upgrades. Confirmation and the
    # supervisor still bind the exact executable payload, not this raw key.
    planned = _json({**confirmation, "command": preamble + command, "stage_in": planned_inputs})
    nonce = hashlib.sha256(f"{state.project_id}:{state.run_id}:{planned}".encode()).hexdigest()[:32]
    request["cwd"] = str(PurePosixPath("experiment-jobs") / nonce / subdir)
    script = shell_plan.target_script(plan, staged)
    if script:
        confirmation["target_script_check"] = script.approval
        request["command"] = preamble + script.guard + plan.command
    if plan.launch_digest:
        confirmation["runtime_script_check_sha256"] = plan.launch_digest
        request["command"] = preamble + plan.launch
    if dry_run:
        return {
            "status": "success",
            "scheduler": SCHEDULER,
            "dry_run": True,
            "job_submitted": False,
            "resource_id": resource_id,
            "new_job_approval": _new_job_approval(state, resources[0], await remote_resources.bound_resources(state)),
            "workdir": request["cwd"],
            "output_paths": paths,
            "timeout": timeout,
            "execution_boundary": "remote_account",
            "remote_write_isolation": "missing",
        }
    if ledger.bootstrap_phase(state) != "ready":
        return _error(
            "bootstrap_incomplete",
            "SSH submission requires a ready current Experiment ledger.",
            job_submitted=False,
        )
    lock_key = f"{state.root}:{nonce}"
    lock = _SUBMISSION_LOCKS.setdefault(lock_key, asyncio.Lock())
    async with lock:
        return await _submit_intent(
            state, nonce, request, confirmation, binding_sha256, foreground_wait_s, script
        )


async def _submit_intent(
    state: Any,
    nonce: str,
    request: dict,
    confirmation: dict,
    binding_sha256: str,
    foreground_wait_s: int | None,
    script: shell_plan.TargetScript | None = None,
) -> dict:
    from core.task_constraints import submission_refusal
    from . import resource_manager as rm

    led = ledger.open_ledger(state, write=True)
    records = led.records()
    previous = ledger.project_jobs(records).get(nonce) or {}
    old_intent = next(
        (row for row in records if row.get("kind") == "intent" and row.get("nonce") == nonce), None
    )
    if old_intent and old_intent["ssh_request"]["command"] != request["command"]:
        # A pre-upgrade submission may already have run. Never replace or
        # relaunch its bytes, including when the old ACK was lost.
        observed = await status(state, nonce)
        observed.pop("retry_note", None)
        return {**observed, "safe_retry_same_request": False, "do_not_resubmit": True,
                "submission_plan_changed": True}
    staged = confirmation["stage_in"]
    inputs_changed = old_intent is not None and old_intent.get("stage_in") != staged
    if inputs_changed or previous.get("state") == "absent":
        reason, message = (
            (
                "ssh_staged_inputs_changed",
                "The previous attempt bound different input bytes. Query its original handle.",
            )
            if inputs_changed
            else ("ssh_previous_attempt_closed", "The previous attempt ended before launch.")
        )
        return _error(
            reason,
            f"{message} Use a new job_name for a new attempt.",
            job_id=nonce,
            submission_nonce=nonce,
            job_submitted=False,
        )
    if any(
        row.get("kind") == "submission_attempted" and row.get("nonce") == nonce for row in records
    ):
        observed = await status(state, nonce)
        if not observed.get("safe_retry_same_request"):
            return observed
        if old_intent.get("resource_binding_sha256") != binding_sha256:
            return {**_unresolved(old_intent), "reason": "ssh_resource_binding_changed"}
        if blocked := await _job_binding_block(state, old_intent):
            return blocked
        if staged:
            try:
                evidence = await _snapshot(
                    state, {**request, "output_paths": [row["dst"] for row in staged]},
                    binding_sha256
                )
            except (OSError, ValueError, KeyError, TypeError):
                return observed
            identities = evidence["entries"]
            if any(
                identities[str(PurePosixPath(evidence["cwd"]) / row["dst"])].get("sha256")
                != row["sha256"]
                for row in staged
            ):
                return {
                    **observed,
                    "safe_retry_same_request": False,
                    "reason": "ssh_remote_staged_inputs_changed",
                }
        # An explicit repeat of the same submission can deliver a request
        # that never reached the server. Reuse the stored key and exact bytes;
        # the supervisor's durable lock prevents a second accepted execution.
        if staged and (blocked := await _job_binding_block(state, old_intent)):
            return blocked
        if refusal := submission_refusal(state):
            return {**refusal, "submission_nonce": nonce}
        return await _launch(state, led, old_intent, foreground_wait_s)
    input_observation: dict = {}
    if blocked := check_consumed_input(
        state,
        runner="submit_job",
        input_package_artifact_id=confirmation["input_package_artifact_id"],
        input_package_bindings=confirmation["input_package_bindings"],
        observation=input_observation,
    ):
        return blocked
    if not previous:
        # A list entry is visible under view_session; probe uses the existing
        # drive_session and account checks before a write intent is opened.
        probe = await remote_resources.call(
            state, "probe", resource_id=request["resource_id"],
            expected_binding_sha256=binding_sha256
        )
        isolation = probe.get("isolation") or {}
        if (
            probe.get("status") != "success"
            or isolation.get("process_group") is not True
            or isolation.get("walltime") is not True
        ):
            return _error(
                "ssh_resource_probe_failed",
                "The current run could not reach the account or verify its supervisor capability.",
                job_submitted=False,
            )
        # Probing an account can take time. Re-read the binding before
        # producing a card, reserving budget or sending any input bytes.
        if problem := await _binding_error(state, request["resource_id"], binding_sha256):
            return _error(
                problem, "SSH resource changed during preflight. Check the target before submitting.",
                job_submitted=False,
            )
    # Resolve authority after the live probe, before reserving budget or staging.
    # The platform still verifies the exact binding on every remote operation.
    project_bound = (
        not previous
        and request["resource_id"] in await remote_resources.bound_resources(state)
        and not _already_challenged(state)
    )
    if not previous and not project_bound and not dangerous_commands.bypass_enabled():
        approval = _json(
            {
                **confirmation,
                "job_workdir": request["cwd"],
                "resource_binding_sha256": binding_sha256,
            }
        )
        if not dangerous_commands.is_confirmed(state, approval):
            category = rm._managed_job_confirmation_category(
                action="submit",
                scheduler=SCHEDULER,
            )
            return dangerous_commands.build_pause_payload(
                state,
                tool="submit_job",
                text=approval,
                category=category,
                reusable_scope=_job_scope("external_job_submit", request["resource_id"], binding_sha256),
                preview=(
                    "会话授权仅适用于当前 SSH 连接。更换主机、账号或跳板需重新确认。\n"
                    f"{approval}\nSSH uses remote account rights. "
                    "The account's usual filesystem and memory permissions apply."
                ),
            )
    if script and not previous:
        # Only after the resource probe and authorization. No remote script
        # bytes in the response. A changed file is checked again at launch.
        observation = await remote_resources.call(
            state, "exec", resource_id=request["resource_id"], cwd=request["cwd"],
            command=script.check, timeout=15, expected_binding_sha256=binding_sha256,
        )
        if problem := script.failure(observation):
            return {**problem, "scheduler": SCHEDULER}
        if observation.get("status") == "error" and observation.get("exit_code") is None:
            return _error(
                "ssh_resource_probe_failed", "The remote script inspection did not complete. "
                "Check the SSH resource and job directory before submitting.",
                job_submitted=False,
            )
    budget_reserved = False
    if not previous:
        from core import resource_budget as _resource_budget

        _exhausted = _resource_budget.reserve(
            state,
            job_key=nonce,
            cores=float(confirmation.get("cores") or 1.0),
            walltime_hours=float(request.get("timeout") or 0) / 3600.0,
            disk_bytes=int(confirmation.get("disk_bytes") or 0),
            source="managed_ssh.submit_job",
        )
        if _exhausted is not None:
            return _exhausted
        budget_reserved = True
    refusal = None
    try:
        context = capture_context(
            state,
            execution_params=confirmation["execution_params"],
            input_observation=input_observation,
        )
        # Hash the input declaration already recorded by this intent. This
        # binds verified staged bytes and protocol references, not arbitrary
        # files the payload might open at runtime.
        inputs = {
            "stage_in": staged,
            "prereg_binding": context["prereg_binding"],
            "execution_params": context["execution_params"],
            "input_verification": context["input_verification"],
        }
        request = {
            **request,
            "input_manifest_sha256": hashlib.sha256(_json(inputs).encode()).hexdigest(),
        }
        intent = led.append_once(
            "intent",
            f"ssh-job-intent:{nonce}",
            nonce=nonce,
            scheduler=SCHEDULER,
            job_name=confirmation["job_name"],
            workdir=request["cwd"],
            output_root=request["cwd"],
            ssh_request=request,
            resource_binding_sha256=binding_sha256,
            **({"submit_authority": "project_bound"} if project_bound else {}),
            stage_in=staged,
            requested_resources={"walltime_seconds": request["timeout"]},
            execution_context=context,
        )
        baseline = await _snapshot(state, request, binding_sha256)
        await _stage(state, intent)
        if staged or request["output_paths"]:
            await _check_transfer_binding(state, intent)
        # A user may have withdrawn the launch while awaiting staging. Use the
        # normal pre-launch cleanup, before recording any submission attempt.
        if refusal := submission_refusal(state):
            raise PermissionError(refusal["error"])
        led.append_once(
            "submission_attempted",
            f"ssh-job-attempted:{nonce}",
            nonce=nonce,
            scheduler=SCHEDULER,
            output_baseline=baseline,
            **rm._submission_dispatch(state),
        )
    except (OSError, ValueError, KeyError, TypeError, ledger.LedgerError) as exc:
        rows = led.records()
        if any(
            row.get("kind") == "submission_attempted" and row.get("nonce") == nonce for row in rows
        ):
            return await status(state, nonce)
        if any(row.get("kind") == "intent" and row.get("nonce") == nonce for row in rows):
            led.append_once(
                "job_absent",
                f"ssh-job-absent:{nonce}",
                nonce=nonce,
                scheduler=SCHEDULER,
                reason="pre_launch_staging_or_observation_failed",
            )
        if budget_reserved:
            from core import resource_budget as _resource_budget

            _resource_budget.release(state, job_key=nonce, aborted=True)
        if refusal:
            return {**refusal, "submission_nonce": nonce}
        return _error(
            "ssh_pre_launch_failed", str(exc), job_submitted=False, submission_nonce=nonce
        )
    return await _launch(state, led, intent, foreground_wait_s)


async def _launch(
    state: Any, led: ledger.Ledger, intent: dict, foreground_wait_s: int | None
) -> dict:
    nonce = intent["nonce"]
    submitted = await _submission(state, "submit", intent)
    if submitted.get("status") != "success" or not submitted.get("job_id"):
        job = ledger.project_jobs(led.records()).get(nonce) or {}
        if job.get("state") == "intent":
            try:
                led.append_once(
                    "job_unknown",
                    f"ssh-job-unknown:{nonce}",
                    scheduler=SCHEDULER,
                    nonce=nonce,
                    reason="ssh_ack_unconfirmed",
                )
            except (OSError, ledger.LedgerError):
                pass  # The earlier attempted marker still keeps the effect open.
        return _unresolved(intent, can_replay=not job.get("external_id") and not research_isolation.active(state))
    response = await _observe(state, intent, submitted, 256 * 1024**2)
    if foreground_wait_s and response.get("scheduler_phase") == "running":
        return await wait(state, response["job_id"], nonce, foreground_wait_s, None)
    return response


async def wait(
    state: Any, job_id: str, nonce: str | None, seconds: int | None, interval: int | None
) -> dict:
    from core import job_wait
    from core.research_deadline import ResearchTimeExpired, wall_window
    initial = None
    try:
        async with wall_window(state):
            initial = await status(state, job_id, nonce)
    except ResearchTimeExpired:
        return job_wait.deadline_observation(initial, scheduler=SCHEDULER, job_id=job_id,
                                             submission_nonce=nonce)
    if initial.get("scheduler_phase") != "running":
        return initial
    selected = _intent_for(state, job_id, nonce)
    if selected is None:
        return initial
    intent, _ = selected
    arguments = {key: value for key, value in dict(
        scheduler=SCHEDULER, job_id=initial["job_id"], submission_nonce=intent["nonce"],
        max_wait_s=seconds, poll_interval_s=interval).items() if value is not None}
    observed = await remote_resources.wait(
        state, intent["ssh_request"]["resource_id"], initial["job_id"],
        max_wait_s=seconds, poll_interval_s=interval,
        expected_binding_sha256=intent["resource_binding_sha256"],
        resume_tool="wait_for_external_job", resume_arguments=arguments)
    if observed.get("observation_cutoff"):
        last = observed if observed.get("state") else initial
        return {**job_wait.deadline_observation(last, scheduler=SCHEDULER,
                                                 submission_nonce=intent["nonce"]),
                "status": "incomplete", "wait_outcome": "research_deadline"}
    if observed.get("status") != "success":
        return observed
    # Physical completion is not scientific evidence. Reuse the existing
    # observation/freezing path before delivering the Experiment result.
    try:
        async with wall_window(state):
            result = await status(state, initial["job_id"], intent["nonce"])
    except ResearchTimeExpired:
        return job_wait.deadline_observation(observed, scheduler=SCHEDULER, submission_nonce=nonce)
    if result.get("scheduler_phase") == "running":
        result["wait_outcome"] = "wait_elapsed_running"
    return result
