"""Real bounded scientific processes may fork, but remain owned until settled."""
from __future__ import annotations

from core import cancellation as _test_cancellation

import asyncio
import shutil
import sys

import pytest

from core import isolation
from shared.lib import process_control
from shared.lib.cancellable_subprocess import process_tree_receipt, spawn_and_wait


class State:
    run_id = "bounded-process-test"

    def __init__(self):
        _test_cancellation.execution_for(self).event = asyncio.Event()
        self.events = []

    def append_transcript(self, event, **payload):
        self.events.append({"event": event, **payload})


@pytest.fixture
def native_backend():
    isolation._reset_for_tests()
    backend = isolation.select_backend()
    if getattr(backend, "unavailable_reason", ""):
        pytest.skip(backend.unavailable_reason)
    yield backend
    isolation._reset_for_tests()


@pytest.mark.asyncio
async def test_synchronous_subprocess_and_spawn_pool_keep_the_same_os_scope(tmp_path, native_backend):
    # Spawn requires an importable __main__, exactly as ordinary scientific code.
    readonly = tmp_path / "control"
    readonly.mkdir()
    protected = readonly / "control.txt"
    protected.write_text("runtime-owned")
    workspace = tmp_path / "work"
    workspace.mkdir()
    script = workspace / "science.py"
    script.write_text(
        "import multiprocessing as mp, subprocess, sys\n"
        "from pathlib import Path\n"
        "def square(x): return x*x\n"
        "if __name__ == '__main__':\n"
        "    with mp.get_context('spawn').Pool(2) as pool:\n"
        "        assert pool.map(square, [2,3,4]) == [4,9,16]\n"
        f"    child = {('from pathlib import Path; p=Path(' + repr(str(protected)) + '); p.write_text(chr(88))')!r}\n"
        "    result=subprocess.run([sys.executable, '-c', child], capture_output=True)\n"
        "    assert result.returncode != 0, result\n"
        "    Path('result.txt').write_text('4,9,16')\n"
        "    print('subprocess and pool completed')\n"
    )
    state = State()
    status, rc, out, err = await spawn_and_wait(
        sys.executable, str(script), state=state, timeout=30, cwd=str(workspace),
        writable_roots=[workspace], readonly_roots=[readonly])
    assert (status, rc) == ("done", 0), (status, rc, out, err)
    assert "completed" in out.decode()
    assert (workspace / "result.txt").read_text() == "4,9,16"
    assert protected.read_text() == "runtime-owned"
    receipt = [e for e in state.events if e["event"] == "process_tree_settlement"][-1]
    assert receipt["cleanup_confirmed"] is True
    assert receipt["remaining_pids"] == []


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX detached-session boundary; Windows uses Job")
@pytest.mark.parametrize("finish", ["done", "timeout", "kill_event", "task_cancel"])
async def test_observed_env_cleared_detached_child_is_settled_before_return(
    tmp_path, native_backend, finish,
):
    child_pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess,sys,time\nfrom pathlib import Path\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'], "
        "env={}, start_new_session=True, stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        # Existence signals readiness. Publish only after closing the complete PID.
        f"pid_path=Path({str(child_pid_file)!r})\n"
        "tmp=pid_path.with_suffix('.pending')\n"
        "tmp.write_text(str(child.pid))\n"
        "tmp.replace(pid_path)\n"
        f"time.sleep({0.4 if finish == 'done' else 60})\n"
    )
    state = State()
    task = asyncio.create_task(spawn_and_wait(
        sys.executable, "-c", code, state=state,
        timeout=0.7 if finish == "timeout" else 30,
        cwd=str(tmp_path), writable_roots=[tmp_path], readonly_roots=[]))
    child_pid = None
    try:
        async with asyncio.timeout(10):
            while not child_pid_file.exists():
                await asyncio.sleep(0.01)
        child_pid = int(child_pid_file.read_text())
        assert process_control.alive(child_pid)
        # Leave a real observation window; macOS does not expose kernel fork
        # tracking, and this test does not claim to cover an unobserved fork.
        await asyncio.sleep(0.15)
        if finish == "kill_event":
            _test_cancellation.execution_for(state).interrupt({"reason": "test stop", "requested_by": "test"})
        elif finish == "task_cancel":
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()  # a repeated cancel must not release the owner early
        if finish == "task_cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result[0] == ("cancelled" if finish == "kill_event" else finish), result
        assert not process_control.alive(child_pid)
        receipts = [e for e in state.events if e["event"] == "process_tree_settlement"]
        assert len(receipts) == 1
        assert receipts[0]["cleanup_confirmed"] is True
        assert child_pid in [p["pid"] for p in receipts[0]["known_processes"]]
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if child_pid is not None:
            process_control.kill(child_pid)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX detached-session fallback")
async def test_known_live_child_never_becomes_done_when_cleanup_is_denied(
    tmp_path, native_backend, monkeypatch,
):
    child_pid_file = tmp_path / "child.pid"
    original_kill = process_control.kill
    monkeypatch.setattr(process_control.ProcessTree, "owns_group", lambda self: False)
    monkeypatch.setattr(process_control, "kill", lambda pid: False)
    state = State()
    code = (
        "import subprocess,sys,time\nfrom pathlib import Path\n"
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'], "
        "env={},start_new_session=True,stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        f"Path({str(child_pid_file)!r}).write_text(str(p.pid))\n"
        "time.sleep(0.4)\n"
    )
    child_pid = None
    receipt = None
    try:
        status, rc, out, err = await spawn_and_wait(
            sys.executable, "-c", code, state=state, timeout=10,
            cwd=str(tmp_path), writable_roots=[tmp_path], readonly_roots=[])
        child_pid = int(child_pid_file.read_text())
        assert process_control.alive(child_pid)
        assert (status, rc) == ("unknown", None), (status, rc, out, err)
        receipt = process_tree_receipt(err)
        assert receipt["payload_status"] == "done" and receipt["payload_returncode"] == 0
        assert receipt["cleanup_confirmed"] is False and receipt["safe_to_retry"] is False
        assert child_pid in receipt["remaining_pids"]
        assert receipt["owner"]["run_id"] == state.run_id
    finally:
        if child_pid is None and child_pid_file.exists():
            child_pid = int(child_pid_file.read_text())
        if child_pid is not None:
            original_kill(child_pid)
        if receipt and receipt.get("retained_scratch_path"):
            shutil.rmtree(receipt["retained_scratch_path"], ignore_errors=True)


def test_unconfirmed_backend_stop_keeps_scratch_for_the_same_owner(tmp_path, monkeypatch):
    from core.isolation import _native

    scratch = tmp_path / "launch"
    scratch.mkdir()
    monkeypatch.setattr(_native, "run_ok", lambda *a, **k: False)
    launch = _native.NativeLaunch(argv=["payload"], stop_argv=["stop", "scope"], scratch_dir=scratch)
    assert launch.cleanup() is False
    assert scratch.exists()


def test_confirmed_backend_stop_is_not_reissued_by_cleanup(tmp_path, monkeypatch):
    from core.isolation import _native

    calls = []
    monkeypatch.setattr(_native, "run_ok", lambda *a, **k: calls.append(a) or True)
    scratch = tmp_path / "launch"
    scratch.mkdir()
    launch = _native.NativeLaunch(argv=["payload"], stop_argv=["stop", "scope"], scratch_dir=scratch)
    assert launch.terminate() is True
    assert launch.cleanup() is True
    assert len(calls) == 1
    assert not scratch.exists()


@pytest.mark.asyncio
async def test_a_transient_native_observer_failure_never_repeats_the_payload(tmp_path, native_backend, monkeypatch):
    original = process_control.ProcessTree.settle
    inspections = []
    def settle(tree, **kwargs):
        inspections.append(tree)
        if len(inspections) == 1:
            raise SystemError("transient process table read")
        return original(tree, **kwargs)
    monkeypatch.setattr(process_control.ProcessTree, "settle", settle)
    state = State()
    status, rc, out, err = await spawn_and_wait(sys.executable, "-c",
        "from pathlib import Path; p=Path('count'); p.write_text(p.read_text()+'x' if p.exists() else 'x')",
        state=state, timeout=12, cwd=str(tmp_path), readonly_roots=[], writable_roots=[tmp_path])
    assert (status, rc) == ("done", 0), err
    assert (tmp_path / "count").read_text() == "x"
    assert len(inspections) == 2 and inspections[0] is inspections[1]
    assert any(e.get("cleanup_confirmed") is True for e in state.events)


@pytest.mark.asyncio
async def test_completed_command_returns_normal_output_if_independent_native_observation_succeeds(
        tmp_path, native_backend, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("Exercise the observed-tree backend on the production macOS platform")
    def broken_settlement(*args, **kwargs):
        raise SystemError("process table snapshot failed")
    monkeypatch.setattr(process_control.ProcessTree, "settle", broken_settlement)
    state = State()
    status, rc, stdout, err = await spawn_and_wait(sys.executable, "-c",
        "with open('sample', 'a') as f: f.write('one sample\\n')\nprint('complete')",
        state=state, timeout=12, cwd=str(tmp_path), readonly_roots=[], writable_roots=[tmp_path])
    assert (status, rc, stdout.strip()) == ("done", 0, b"complete"), err
    assert (tmp_path / "sample").read_text() == "one sample\n"
    receipt = next(e for e in state.events if e["event"] == "process_tree_settlement")
    assert receipt["cleanup_confirmed"] and not receipt["unknown_pids"]
    assert receipt["prior_observation_errors"] == ["tree_settlement_failed:SystemError"]
