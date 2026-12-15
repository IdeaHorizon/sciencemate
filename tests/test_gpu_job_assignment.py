"""Offline driver fixtures plus an explicit dedicated-host acceptance test."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from pathlib import Path

import pytest

from core import capability_grants as grants
from core import gpu, isolation, resource_budget, sandbox
from core.isolation import linux
from core.state import State
from shared.lib.json_file import read_object, write_object


def _uuid(index):
    return f"GPU-00000000-aaaa-bbbb-cccc-{index:012d}"


@pytest.fixture
def devices(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_JOBS_ROOT", str(tmp_path / "jobs"))
    available = {i: gpu.Device(i, _uuid(i), 5 - i) for i in range(3)}
    monkeypatch.setattr(gpu, "visible_indices", lambda: [0, 1, 2])
    monkeypatch.setattr(gpu, "site_devices", lambda: available)
    monkeypatch.setattr(sandbox, "_gpu_backend", lambda: ("private_dev", ""))
    return available


def _state(tmp_path):
    return State.new("experiment", tmp_path / "runs")


def _prepare(state, tmp_path, count=1, **overrides):
    args = dict(cwd=tmp_path, writable_roots=[tmp_path], detached=True,
                stdout_path=tmp_path / "out", stderr_path=tmp_path / "err",
                gpus=count, gpu_lease=grants.gpu_lease(state), state=state)
    return sandbox.prepare_launch(["true"], **{**args, **overrides})


@pytest.fixture
def launch_specs(monkeypatch):
    specs = []
    def record(argv, **kwargs):
        specs.append(kwargs)
        return SimpleNamespace(argv=argv, env=kwargs["environment"], cleanup=lambda: None)
    monkeypatch.setattr(sandbox, "_native_launch", record)
    return specs


@pytest.mark.parametrize("clients", [
    "<processes>N/A</processes>", "",
    "<processes><process_info><pid>813</pid></process_info></processes>",
    "<processes/><mig_mode><current_mig>Enabled</current_mig></mig_mode>",
])
def test_only_assigned_idle_physical_uuids_are_candidates(monkeypatch, clients):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("NVIDIA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setenv(gpu.ASSIGNED_UUIDS, ",".join(_uuid(i) for i in (0, 2)))
    monkeypatch.setattr(gpu, "_device_nodes_ready", lambda d: True)
    rows = "\n".join(f"{i},{_uuid(i)}" for i in range(3))
    cards = [f"<gpu><uuid>{_uuid(i)}</uuid><minor_number>{8-i}</minor_number>"
             f"{clients if i == 0 else '<processes/>'}</gpu>" for i in (2, 0, 1)]
    xml = "<nvidia_smi_log>" + "".join(cards) + "</nvidia_smi_log>"
    assert gpu._site_devices(rows, xml) == {2: gpu.Device(2, _uuid(2), 6)}
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", _uuid(0))
    assert gpu._site_devices(rows, xml) == {}
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    assert gpu._site_devices(rows, xml) == {}
    with pytest.raises(ValueError):
        gpu._site_devices(rows, xml.replace(_uuid(1), _uuid(2)))


def test_unknown_site_or_driver_state_cannot_create_a_lease(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_JOBS_ROOT", str(tmp_path / "jobs"))
    monkeypatch.setattr(gpu, "visible_indices", lambda: [0])
    monkeypatch.setattr(sandbox, "_gpu_backend", lambda: ("private_dev", ""))
    monkeypatch.delenv(gpu.ASSIGNED_UUIDS, raising=False)
    assert sandbox.gpu_capability().visible == 1
    assert not sandbox.gpu_capability().schedulable
    assert not gpu.free_indices()
    monkeypatch.setenv(gpu.ASSIGNED_UUIDS, _uuid(0))
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", lambda *_a, **_k: SimpleNamespace(stdout="unavailable"))
        assert gpu.site_devices() is None
    assert gpu.ledger() == []


def test_preflight_counts_free_devices_and_this_runs_reservation(tmp_path, devices):
    state = _state(tmp_path)
    del devices[1], devices[2]
    assert sandbox.gpu_capability().available_count == 1
    refused = grants.require(state, grants.GPU_CAPABILITY, 2)
    assert refused["status"] == "error" and refused["side_effects"] == "none"
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    assert not sandbox.gpu_capability().schedulable
    assert grants.gpu_count_available(state, sandbox.gpu_capability(), 1)
    assert grants.require(state, grants.GPU_CAPABILITY, 1) is None


def test_narrow_to_job_release_unused_and_keep_live_job_after_worker_exit(tmp_path, devices, launch_specs):
    state = _state(tmp_path)
    assert grants.grant_gpu_from_answer(state, 3, "approve")
    first = grants.gpu_lease(state)
    job = _prepare(state, tmp_path)
    spec = launch_specs[-1]
    assert spec["gpu_minors"] == (5,)
    assert spec["environment"]["CUDA_VISIBLE_DEVICES"] == _uuid(0)
    assert grants.gpu_lease(state) is None and gpu.free_indices() == [1, 2]
    with pytest.raises(sandbox.SandboxContractError):
        _prepare(state, tmp_path, gpu_lease=first)
    assert grants.require(state, grants.GPU_CAPABILITY, 2) is None
    assert grants.gpu_lease(state).indices == (1, 2)
    assert grants.release_gpu(state) == [1, 2]
    record_path = job.control_dir / "record.json"
    record = read_object(record_path)
    assert record["gpu_assignment"]["indices"] == [0]
    gpu.verify_job_assignment(job.control_dir, record)
    assert sandbox.inspect_container(job.container_name)["gpu_assignment"]["uuids"] == [_uuid(0)]
    write_object(record_path, {"status": "exited"}, merge=True)
    assert gpu.free_indices() == [0, 1, 2]


def test_approval_cannot_be_spent_twice_while_the_job_is_alive(tmp_path, devices, launch_specs):
    state = _state(tmp_path)
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    job = _prepare(state, tmp_path)
    assert grants.require(state, grants.GPU_CAPABILITY, 1)["error_code"] == "gpu_reservation_unavailable"
    job.cleanup()  # abandoned before submission
    assert gpu.free_indices() == [0, 1, 2]
    assert grants.require(state, grants.GPU_CAPABILITY, 1) is None


def test_wrong_owner_unsupported_launch_or_lease_replay_rejected(tmp_path, devices, launch_specs):
    state, other = _state(tmp_path), _state(tmp_path)
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    lease = grants.gpu_lease(state)
    for overrides in ({"gpu_lease": gpu.GpuLease((0,), state.run_id)}, {"detached": False},
                      {"network_access": True}, {"managed_command": True}, {"gpus": 2}):
        with pytest.raises(sandbox.SandboxContractError):
            _prepare(state, tmp_path, **overrides)
    with pytest.raises(sandbox.SandboxContractError):
        _prepare(other, tmp_path, gpu_lease=lease)
    assert not launch_specs
    grants.release_gpu(state)
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    assert not gpu.release_run(lease)
    assert gpu.reserved(grants.gpu_lease(state))


def test_occupancy_change_and_budget_errors_do_not_leak_reservations(tmp_path, devices, launch_specs):
    state = _state(tmp_path)
    resource_budget.declare(state, {"concurrent_jobs": 1})
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    card = devices.pop(0)
    with pytest.raises(sandbox.SandboxContractError, match="occupancy"):
        _prepare(state, tmp_path)
    devices[0] = card
    assert gpu.free_indices() == [0, 1, 2]
    assert not list((tmp_path / "jobs").glob("hf-job-*"))
    assert grants.require(state, grants.GPU_CAPABILITY, 1) is None
    job = _prepare(state, tmp_path)
    assert grants.grant_gpu_from_answer(state, 2, "approve")
    # This job already owns one card, so approval for two permits one more.
    assert grants.require(state, grants.GPU_CAPABILITY, 1) is None
    with pytest.raises(resource_budget.ResourceBudgetExhaustedError):
        _prepare(state, tmp_path)
    assert gpu.free_indices() == [1, 2]
    job.cleanup()


def test_simultaneous_claims_and_corrupt_ledgers_fail_closed(tmp_path, devices):
    with ThreadPoolExecutor(6) as pool:
        leases = list(pool.map(lambda i: gpu.acquire(f"r{i}", 1), range(6)))
    assert sorted(lease.indices for lease in leases if lease) == [(0,), (1,), (2,)]
    (gpu._locks_dir() / "1.json").write_text("damaged")
    assert not sandbox.gpu_capability().schedulable
    with pytest.raises(OSError):
        gpu.acquire("other", 1)
    write_object(gpu._locks_dir() / "1.json", {"index": 1, "holders": [{"role": "unknown"}]})
    assert not sandbox.gpu_capability().schedulable
    with pytest.raises(OSError, match="malformed GPU holder"):
        gpu.acquire("other", 1)


def test_partial_job_handoff_releases_all_cards(tmp_path, devices, launch_specs, monkeypatch):
    state = _state(tmp_path)
    assert grants.grant_gpu_from_answer(state, 2, "approve")
    original = gpu._write
    def fail_second(path, row):
        if path.name == "1.json" and row["holders"][0]["role"] == "job":
            raise OSError("interrupted write")
        original(path, row)
    monkeypatch.setattr(gpu, "_write", fail_second)
    with pytest.raises(sandbox.SandboxContractError, match="interrupted write"):
        _prepare(state, tmp_path, 2)
    assert gpu.free_indices() == [0, 1, 2]
    assert not gpu.ledger()


def test_live_payload_keeps_lease_after_supervisor_lost(tmp_path, devices, launch_specs, monkeypatch):
    from shared.lib import process_control
    state = _state(tmp_path)
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    job = _prepare(state, tmp_path)
    write_object(job.control_dir / "record.json", {
        "status": "dead", "child_pid": 4321, "child_birth_identity": "live",
    }, merge=True)
    monkeypatch.setattr(process_control, "identity_matches", lambda pid, birth: birth == "live")
    assert gpu.free_indices() == [1, 2]
    assert not job.terminate()
    assert job.control_dir.is_dir()
    monkeypatch.setattr(process_control, "identity_matches", lambda pid, birth: False)
    assert job.terminate()
    assert gpu.free_indices() == [0, 1, 2]


def test_driver_contexts_attributed_by_uuid_and_job_tree(tmp_path, devices, launch_specs, monkeypatch):
    import threading
    from core import jobs
    from core.isolation import _native_job

    state = _state(tmp_path)
    assert grants.grant_gpu_from_answer(state, 2, "approve")
    job = _prepare(state, tmp_path, 2)
    assert sandbox.inspect_container(job.container_name)["gpu_observation"] is None
    record = read_object(job.control_dir / "record.json")
    monkeypatch.setattr("shutil.which", lambda *_: "nvidia-smi")
    monkeypatch.setattr(jobs, "_ps_table", lambda: [(100, 1, ""), (101, 100, ""), (200, 1, "")])
    outputs = {"--query-compute-apps=pid,gpu_uuid": f"101,{_uuid(1)}\n200,{_uuid(2)}",
               "--query-gpu=index,uuid": f"2,{_uuid(2)}\n1,{_uuid(1)}"}
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw:
                        SimpleNamespace(returncode=0, stdout=outputs[argv[1]]))
    assert jobs.observed_gpus() == {101: [1], 200: [2]}
    assert jobs.sample_compute_uuids(4321) is None
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _: stop.set())
    _native_job._sample_gpu(job.control_dir, dict(record, child_pid=100), stop)
    sample = sandbox.inspect_container(job.container_name)["gpu_observation"]
    assert sample["samples"] == 1 and sample["observed_uuids"] == [_uuid(1)]
    outputs["--query-compute-apps=pid,gpu_uuid"] = "101,[N/A]"
    assert jobs.observed_gpus() is None
    stop.clear()
    _native_job._sample_gpu(job.control_dir, dict(record, child_pid=100), stop)
    sample = sandbox.inspect_container(job.container_name)["gpu_observation"]
    assert sample["samples"] == 0 and sample["observed_uuids"] is None
    outputs["--query-compute-apps=pid,gpu_uuid"] = ""
    assert jobs.sample_compute_uuids(100) == []
    job.cleanup()


def test_read_only_probe_has_no_device_capability_even_with_run_approval(tmp_path, devices):
    import asyncio
    from shared.lib.cancellable_subprocess import spawn_and_wait
    state = _state(tmp_path)
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    status, rc, out, err = asyncio.run(spawn_and_wait(
        sys.executable, "-c", "import os; print(os.environ['CUDA_VISIBLE_DEVICES'])",
        state=state, timeout=10, cwd=str(tmp_path), writable_roots=[],
        sandbox_ephemeral=True, sandbox_environment={"CUDA_VISIBLE_DEVICES": "0"}))
    assert (status, rc, out.strip()) == ("done", 0, b"-1"), err
    assert gpu.reserved(grants.gpu_lease(state))


def test_linux_device_boundaries_are_physical_and_default_empty(tmp_path):
    cpu = linux._bwrap_base("bwrap", ())
    assert "--dev" in cpu and "--dev-bind" not in cpu and "--unshare-pid" in cpu
    job = linux._bwrap_base("bwrap", (7, 4))
    nodes = [job[i+1] for i, arg in enumerate(job) if arg == "--dev-bind"]
    assert nodes == ["/dev/nvidiactl", "/dev/nvidia-uvm", "/dev/nvidia7", "/dev/nvidia4"]
    from core.isolation import _landlock_exec as ll
    rules = dict(ll._filesystem_rules(["/dev", str(tmp_path), "/dev/nvidia7"],
                                    ll.READ_FILE | ll.WRITE_FILE | ll.IOCTL_DEV))
    assert "/dev" not in rules
    assert rules["/dev/nvidia7"] & ll.IOCTL_DEV and not rules[str(tmp_path)] & ll.IOCTL_DEV
    with pytest.raises(isolation.IsolationContractError):
        isolation.CommandSpec(("true",), str(tmp_path), (tmp_path,), capabilities=frozenset({"gpu_runtime"}))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux kernel device check")
def test_landlock_really_restricts_nonstandard_dev_nodes(tmp_path):
    from core.isolation._landlock_exec import landlock_abi
    if not landlock_abi() or not Path("/dev/shm").is_dir():
        pytest.skip("requires Landlock")
    # Only standard devices are directly accessible without a GPU grant.
    script = """import os
assert open('/dev/null', 'rb').read() == b''
assert len(open('/dev/urandom', 'rb').read(5)) == 5
for name in os.listdir('/dev'):
    if name.startswith('nvidia') and not os.path.isdir('/dev/' + name):
        try:
            os.open('/dev/' + name, os.O_RDONLY)
        except PermissionError:
            continue
        raise AssertionError('nonstandard device unexpectedly open')
"""
    subprocess.run([*linux._landlock_argv([str(tmp_path)], network=False),
                    sys.executable, "-I", "-c", script], check=True, timeout=20)


@pytest.mark.skipif(sys.platform != "linux" or os.environ.get("HARNESS_TEST_DEDICATED_GPU") != "1",
                    reason="requires explicit permission and a dedicated Linux NVIDIA test host")
def test_dedicated_gpu_real_driver_and_job_boundary(tmp_path):
    """Run only in an isolated test deployment with its own operator-assigned pool."""
    import time

    assert os.environ.get(gpu.ASSIGNED_UUIDS) and os.environ.get("HARNESS_JOBS_ROOT")
    state = _state(tmp_path)
    cap = sandbox.gpu_capability()
    assert cap.schedulable, cap.sentence()
    assert grants.grant_gpu_from_answer(state, 1, "approve")
    lease = grants.gpu_lease(state)
    assert lease and len(lease.devices) == 1
    expected = lease.devices[0]
    work = tmp_path / "work"
    work.mkdir()
    # Confirm that device access remains restricted even if a CPU payload
    # discards its CUDA hints. Do not attempt to initialize any other GPU.
    guard = """
import os
os.environ.pop("CUDA_VISIBLE_DEVICES", None)
for name in os.listdir("/dev"):
    if not name.startswith("nvidia") or os.path.isdir("/dev/" + name):
        continue
    try:
        os.open("/dev/" + name, os.O_RDONLY)
    except PermissionError:
        continue
    raise AssertionError(name)
"""
    check = sandbox.prepare_launch([sys.executable, "-I", "-c", guard], cwd=work,
                                   writable_roots=[work], state=state)
    try:
        subprocess.run(check.argv, cwd=work, env=check.env, check=True, timeout=20)
    finally:
        check.cleanup()
    exercise = """
import ctypes as c
import os, sys, time, uuid
from pathlib import Path
assert os.environ["CUDA_VISIBLE_DEVICES"] == sys.argv[1]
driver = c.CDLL("libcuda.so.1")
assert driver.cuInit(0) == 0
count = c.c_int()
assert driver.cuDeviceGetCount(c.byref(count)) == 0 and count.value == 1
device = c.c_int()
assert driver.cuDeviceGet(c.byref(device), 0) == 0
identity = c.create_string_buffer(16)
assert driver.cuDeviceGetUuid(c.byref(identity), device) == 0
assert "GPU-" + str(uuid.UUID(bytes=identity.raw)) == sys.argv[1]
context = c.c_void_p()
assert driver.cuDevicePrimaryCtxRetain(c.byref(context), device) == 0
assert driver.cuCtxSetCurrent(context) == 0
buf = c.c_uint64()
assert driver.cuMemAlloc_v2(c.byref(buf), c.c_size_t(4096)) == 0
assert driver.cuMemsetD8_v2(buf, 1, c.c_size_t(4096)) == 0
assert driver.cuCtxSynchronize() == 0
assert driver.cuMemFree_v2(buf) == 0
for _ in range(300):
    if Path("observed").is_file():
        break
    time.sleep(0.25)
"""
    launch = sandbox.prepare_launch(
        [sys.executable, "-I", "-c", exercise, expected.uuid],
        cwd=work, writable_roots=[work], state=state, gpu_lease=lease, gpus=1, detached=True,
        stdout_path=tmp_path / "out", stderr_path=tmp_path / "err",
        limits=sandbox.SandboxLimits(walltime_seconds=120),
    )
    try:
        runtime_id = subprocess.run(launch.argv, capture_output=True, text=True, timeout=30,
                                    check=True).stdout.strip()
        grants.release_gpu(state)
        deadline = time.monotonic() + 115
        while time.monotonic() < deadline:
            info = sandbox.inspect_container(runtime_id)
            sample = info.get("gpu_observation") or {}
            if sample.get("observed_uuids") == [expected.uuid]:
                (work / "observed").touch()
            if not info["running"]:
                break
            time.sleep(0.25)
        assert info.get("exit_code") == 0, (tmp_path / "err").read_text(errors="replace")
        assert sample.get("observed_uuids") == [expected.uuid]
        assert all(item.get("uuid") != expected.uuid for item in gpu.ledger())
    finally:
        launch.terminate()
