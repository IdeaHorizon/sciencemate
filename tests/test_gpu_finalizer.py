"""Trigger cyclic collection deterministically while a GPU launch holds the file lock."""
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", ["control", "inside", "released", "job"])
def test_collect_run_during_acquire(tmp_path, mode):
    probe = """
import gc, json, os, sys, time
from pathlib import Path
from core import capability_grants as cg, gpu

class Run:
    run_id = "same-id"

mode = sys.argv[1]
gpu.visible_indices = lambda: [0, 1]
gpu.site_devices = lambda: {i: gpu.Device(i, f"GPU-{i}", i + 3) for i in range(2)}
gc.disable()
state = Run()
state.loop = state
assert cg.grant_gpu_from_answer(state, 1, "yes")
old = cg.gpu_lease(state)
assert old.indices == (0,)
if mode == "released":
    cleanup = cg.gpu_grant(state).cleanup
    assert cleanup.alive
    assert cg.release_gpu(state) == [0]
    assert not cleanup.alive
if mode == "job":
    control = Path(os.environ["HARNESS_JOBS_ROOT"]) / "job"
    control.mkdir()
    record = dict(runtime_id="job-1", created_at=time.time(), status="created",
                  gpu_assignment=old.as_dict())
    (control / "record.json").write_text(json.dumps(record))
    gpu.attach_job(old, control)
del state
if mode == "control":
    gc.collect()
else:
    write = gpu._write
    def collect_then_write(path, data):
        gpu._write = write
        gc.collect()
        write(path, data)
    gpu._write = collect_then_write
new = gpu.acquire("same-id", 1)
assert new.indices == ((0,) if mode in ("control", "released") else (1,))
assert gpu.reserved(new)
assert gpu.free_indices() == ([] if mode == "job" else [1 - new.indices[0]])
if mode == "job":
    assert gpu.release_job(control, record)
assert gpu.release_run(new) == list(new.indices)
assert gpu.free_indices() == [0, 1]
"""
    subprocess.run(
        [sys.executable, "-c", probe, mode], check=True, timeout=10,
        env=dict(os.environ, HARNESS_JOBS_ROOT=str(tmp_path / "jobs"),
                 HARNESS_FRAMEWORK_HOME=str(tmp_path / "home")),
    )


def test_deferred_cleanup_cannot_release_reused_index(tmp_path, monkeypatch):
    from core import gpu
    from shared.lib import filelock

    monkeypatch.setenv("HARNESS_JOBS_ROOT", str(tmp_path))
    monkeypatch.setattr(gpu, "site_devices", lambda: {0: gpu.Device(0, "GPU-0", 3)})
    old = gpu.acquire("same", 1, visible=[0])
    assert gpu.release_run(old) == [0]
    current = gpu.acquire("same", 1, visible=[0])
    root = gpu._locks_dir()
    with filelock.exclusive(root / ".mutex"):
        gpu._release_collected(root, os.getpid(), old)
        assert (root, old.token) in gpu._pending_releases
    assert gpu.reserved(current)
    assert (root, old.token) not in gpu._pending_releases
    assert gpu.acquire("other", 1, visible=[0]) is None
    assert gpu.release_run(current) == [0]
