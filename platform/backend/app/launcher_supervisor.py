"""Opt-in Linux supervision for the source launcher, outside the API process.

The supervisor only owns its direct child. Detached research workers have
their own lifetime and the new backend can reattach to them on startup.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path


def last_failure(root: Path) -> str | None:
    try:
        event = json.loads((root / "logs" / "launcher-last-failure.json").read_text("utf-8"))
        return f"{event['at']} {event['cause']} (pid {event['pid']})"
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _record_failure(directory: Path, pid: int, code: int) -> str:
    try:
        cause = signal.Signals(-code).name if code < 0 else f"exit {code}"
    except ValueError:
        cause = f"signal {-code}"  # e.g. an unnamed Linux real-time signal
    event = {"at": datetime.now(UTC).isoformat(), "pid": pid, "cause": cause, "returncode": code}
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as f:
        json.dump(event, f)
    os.replace(f.name, directory / "launcher-last-failure.json")
    return f"{event['at']} launcher pid {pid} terminated ({cause})"


def supervise(root: Path, argv: list[str], *, delay: float = 3, max_restarts: int = 3) -> int:
    """Restart abnormal exits, limiting consecutive crashes within a minute."""
    from app.services.harness_imports import harness_module

    directory = root / "logs"
    harness_module("shared.lib.private_files").mkdir_private(directory)
    log = directory / "launcher.log"
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    handlers = {s: signal.signal(s, stop) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    restarts = []
    try:
        while not stopping:
            if log.exists() and log.stat().st_size >= 10 * 1024**2:
                log.replace(log.with_suffix(".log.1"))
            fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab", buffering=0) as output:
                with subprocess.Popen(argv, stdout=output, stderr=subprocess.STDOUT) as child:
                    while child.poll() is None:
                        if stopping:
                            child.terminate()
                            try:
                                child.wait(timeout=30)
                            except subprocess.TimeoutExpired:
                                child.kill()
                            return 0
                        time.sleep(0.2)
                code = child.returncode
                if stopping or code in (0, -signal.SIGINT, -signal.SIGTERM, -signal.SIGHUP):
                    return 0
                message = _record_failure(directory, child.pid, code)
                now = time.monotonic()
                restarts = [t for t in restarts if now - t < 60]
                retry = code != 2 and len(restarts) < max_restarts
                message += f", restarting in {delay:g}s" if retry else ", stopped"
                output.write(("\n" + message + "\n").encode())
                print(message, file=sys.stderr, flush=True)
                if not retry:
                    return code if code > 0 else 128 - code
                restarts.append(now)
            time.sleep(delay)
        return 0
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
