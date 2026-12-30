"""One ephemeral, killable diagnostics worker; never a model/job dispatcher."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

from app.services import diagnostics_progress, lifecycle

SLOT = threading.BoundedSemaphore(1)
CLEANUP_GRACE_SECONDS = 5.0
MAX_REQUEST_BYTES = 2 * 1024 * 1024
_CLEANUPS: set[asyncio.Task] = set()  # Retain only unfinished physical cleanup owners.
_RESTARTING = False


@dataclass
class _Owner:
    directory: Path | None = None
    process: object = None
    group: object = None
    communication: asyncio.Task | None = None
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    released: bool = False


_ACTIVE: _Owner | None = None  # Exactly the existing single slot's physical owner.


class DiagnosticsUnavailable(RuntimeError):
    """Public, content-free failure. No worker stderr or unredacted data escapes."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


# Share only fixed exit statuses across the redaction boundary. Never copy
# exception strings, paths, or the worker's stderr into an error response.
_STORAGE_ERRORS = {20: "diagnostics_storage_full", 21: "diagnostics_storage_denied"}


def _storage_status(exc: OSError) -> int:
    if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return 20
    if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return 21
    return 2


def _process_control():
    from app.services.harness_imports import harness_module

    return harness_module("shared.lib.process_control")


def _spawn_options() -> dict:
    return _process_control().group_spawn_kwargs()


def _kill(process) -> None:
    if process.poll() is not None:
        return
    active = _ACTIVE
    group = active.group if active is not None and active.process is process else None
    try:
        if group is not None:
            group.kill()
    except OSError:
        pass
    # Group creation/termination may fail. This is still the original live
    # Popen; only the shared primitive signals it, and communicate must reap it.
    if process.poll() is None:
        _process_control().kill(process.pid)


async def _settle(process, communication) -> bool:
    try:
        _kill(process)
    except OSError:
        pass
    try:
        await asyncio.wait_for(asyncio.shield(communication), CLEANUP_GRACE_SECONDS)
    except (Exception, asyncio.CancelledError):
        pass
    return process.poll() is not None and communication.done()


def acquire_slot() -> bool:
    return not _RESTARTING and SLOT.acquire(blocking=False)


def _release(active: _Owner, *, keep_output: bool = False) -> bool:
    global _ACTIVE
    if active.released:
        return True
    if not keep_output and active.directory is not None:
        shutil.rmtree(active.directory, ignore_errors=True)
        if active.directory.exists() or active.directory.is_symlink():
            return False
    if active.group is not None:
        active.group.close()
        active.group = None
    active.released = True
    if _ACTIVE is active:
        _ACTIVE = None
    active.settled.set()
    SLOT.release()
    return True


async def _retain_cleanup(active: _Owner) -> None:
    """An unconfirmed worker still owns the one slot; no blind second export."""
    while True:
        physically_settled = active.process is None or await _settle(active.process, active.communication)
        if physically_settled and _release(active):
            return
        await asyncio.sleep(0.25)


def _retain(active: _Owner) -> None:
    retained = asyncio.create_task(_retain_cleanup(active))
    _CLEANUPS.add(retained)
    retained.add_done_callback(_CLEANUPS.discard)


async def prepare_restart() -> None:
    """Close diagnostics ingress and drain only its original physical owner.

    Desktop restart deliberately uses os._exit, so this must run before that
    exit is scheduled. It never signals scientific workers or their owners.
    """
    global _RESTARTING
    _RESTARTING = True
    active = _ACTIVE
    if active is None:
        return
    try:
        if active.process is not None:
            _kill(active.process)
        await asyncio.wait_for(asyncio.shield(active.settled.wait()), CLEANUP_GRACE_SECONDS + 1)
    except (Exception, asyncio.CancelledError):
        _RESTARTING = False
        raise DiagnosticsUnavailable("diagnostics_cleanup_unconfirmed") from None


def cancel_restart() -> None:
    """Scheduling failed; do not strand ordinary diagnostics ingress."""
    global _RESTARTING
    _RESTARTING = False


async def build_isolated(arguments: dict, *, is_disconnected=None, on_progress=None):
    """Caller owns SLOT. Release only after the original worker is confirmed dead.

    to_thread is used only for pipe I/O/waiting. All CPU/redaction/ZIP work is in
    a separate interpreter, so regex/native GIL stalls cannot freeze the App.
    """
    global _ACTIVE
    active = _Owner()
    _ACTIVE = active
    directory = process = communication = bundle = None
    successful = deferred = False
    try:
        if _RESTARTING:
            raise DiagnosticsUnavailable("diagnostics_interrupted_for_restart")
        from app.services.session_diagnostics import DiagnosticsBundle
        from app.services.harness_imports import harness_root
        try:
            directory = Path(tempfile.mkdtemp(prefix="session-diagnostics-owner-"))
        except OSError as exc:
            code = _STORAGE_ERRORS.get(_storage_status(exc), "diagnostics_temp_unavailable")
            raise DiagnosticsUnavailable(code) from None
        active.directory = directory
        arguments = {
            **arguments, "destination_dir": str(directory), "report_progress": on_progress is not None,
        }
        payload = json.dumps(arguments, ensure_ascii=False, default=str).encode()
        if len(payload) > MAX_REQUEST_BYTES:
            raise DiagnosticsUnavailable("diagnostics_input_limit")
        backend = Path(__file__).resolve().parents[2]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(backend)
        harness = harness_root()
        if harness is not None:
            env["HARNESS_ROOT"] = str(harness)
        process = subprocess.Popen(
            [sys.executable, "-m", "app.services.diagnostics_process", "--worker"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=backend, env=env, **_spawn_options(),
        )
        active.process = process
        # Windows joins the shared Job before stdin can start collection.
        # Keep that exact group/Job with the existing one-slot owner.
        active.group = _process_control().Group.of(process.pid)
        # This thread never runs redaction or user code. Killing the owned
        # process closes its stdin and lets communicate reap that exact process.
        communication = asyncio.create_task(asyncio.to_thread(process.communicate, payload))
        active.communication = communication
        if on_progress:
            on_progress("scanning", 0)
        while not communication.done():
            await asyncio.wait({communication}, timeout=0.2)
            if communication.done():
                break
            if lifecycle.is_shutting_down():
                raise DiagnosticsUnavailable("diagnostics_interrupted_for_restart")
            if is_disconnected is not None and await is_disconnected():
                raise DiagnosticsUnavailable("diagnostics_client_disconnected")
            if on_progress:
                update = diagnostics_progress.read_progress(directory)
                if update is not None:
                    on_progress(*update)
        await communication
        if _RESTARTING:
            raise DiagnosticsUnavailable("diagnostics_interrupted_for_restart")
        if process.returncode != 0:
            code = _STORAGE_ERRORS.get(process.returncode, "diagnostics_worker_failed")
            raise DiagnosticsUnavailable(code)
        receipt = directory / "complete.json"
        if not receipt.is_file() or receipt.stat().st_size > 16384:
            raise DiagnosticsUnavailable("diagnostics_completion_missing")
        completed = json.loads(receipt.read_text())
        name = completed.get("file")
        if (completed.get("redaction_complete") is not True or not isinstance(name, str)
                or Path(name).name != name or not name.endswith(".zip")):
            raise DiagnosticsUnavailable("diagnostics_completion_invalid")
        path = directory / name
        if (path.is_symlink() or not path.is_file()
                or path.stat().st_size != completed.get("bytes")):
            raise DiagnosticsUnavailable("diagnostics_output_invalid")
        successful = True
        bundle = DiagnosticsBundle(path=path, filename=completed["filename"], manifest={})
    except asyncio.CancelledError:
        raise
    except DiagnosticsUnavailable:
        raise
    except Exception:
        raise DiagnosticsUnavailable("diagnostics_worker_failed") from None
    finally:
        if process is not None:
            if communication is None:
                communication = asyncio.create_task(asyncio.to_thread(process.communicate))
                active.communication = communication
            cleanup = asyncio.create_task(_settle(process, communication))
            try:
                settled = await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                # A second client cancellation cannot release a live owner.
                # Also revoke a pending successful return: no response owns
                # that ZIP yet, so the retained owner must delete it.
                successful = False
                _retain(active)
                deferred = True
                raise
            if not settled:
                deferred = True
                _retain(active)
        if not deferred:
            if not _release(active, keep_output=successful and not _RESTARTING):
                deferred = True
                _retain(active)
    if deferred:
        raise DiagnosticsUnavailable("diagnostics_cleanup_unconfirmed")
    if _RESTARTING:
        raise DiagnosticsUnavailable("diagnostics_interrupted_for_restart")
    return bundle


def _worker() -> int:
    """Secrets arrive on stdin, never argv/env/logs. Only complete exports get a receipt."""
    from datetime import datetime
    from app.services.session_diagnostics import write_diagnostics_bundle

    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            return 2
        args = json.loads(raw)
        for name in ("runs_root", "logs_dir", "destination_dir"):
            args[name] = Path(args[name]) if args.get(name) is not None else None
        if args.get("session_created_at"):
            args["session_created_at"] = datetime.fromisoformat(args["session_created_at"])
        if args.pop("report_progress", False):
            args["progress"] = diagnostics_progress.Progress(args["destination_dir"])
        bundle = write_diagnostics_bundle(**args)
        done = {"redaction_complete": True, "file": bundle.path.name,
                "filename": bundle.filename, "bytes": bundle.path.stat().st_size}
        destination = args["destination_dir"] / "complete.json"
        temporary = destination.with_suffix(".tmp")
        temporary.write_text(json.dumps(done))
        temporary.replace(destination)
        return 0
    except OSError as exc:
        return _storage_status(exc)
    except BaseException:
        return 2  # Never serialize exception text, source data, credentials or a partial ZIP.


if __name__ == "__main__":
    raise SystemExit(_worker() if sys.argv[1:] == ["--worker"] else 2)
