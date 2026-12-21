"""GPU scheduling intersects site assignments, driver observations and live leases.

The operator assigns whole GPUs by UUID to one deployment. The run approves
a maximum count, and an individual job consumes a subset. Its supervisor
retains the devices after client/worker disconnect. A missing driver fact
cannot turn a card into an available one. Enforcement lives in isolation/.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import execution_target

LOCK_DIR = "gpu-locks"
#: 作业刚登记、还没起来（record 里没有 pid）时，给它多久算活着。
_JOB_STARTUP_GRACE_S = 300.0


ASSIGNED_UUIDS = "HARNESS_ASSIGNED_GPU_UUIDS"


@dataclass(frozen=True)
class Device:
    index: int
    uuid: str
    minor: int


@dataclass(frozen=True)
class GpuLease:
    """一个 run 拿到的卡。"""

    indices: tuple[int, ...]
    run_id: str
    target: str = "local"
    devices: tuple[Device, ...] = ()
    token: str = ""

    def narrow(self, count: int) -> GpuLease:
        if not 0 < count <= len(self.indices) or not self.token or len(self.devices) != len(self.indices):
            raise ValueError("Missing or insufficient physical GPU lease")
        return GpuLease(self.indices[:count], self.run_id, self.target, self.devices[:count], self.token)

    def env(self) -> dict[str, str]:
        return {"CUDA_VISIBLE_DEVICES": ",".join(d.uuid for d in self.devices) or "-1",
                "CUDA_DEVICE_ORDER": "PCI_BUS_ID"}

    def as_dict(self) -> dict[str, Any]:
        return {"indices": list(self.indices), "run_id": self.run_id, "target": self.target,
                "uuids": [d.uuid for d in self.devices], "minors": [d.minor for d in self.devices]}


#: 没拿到授权的 run：一张卡都不给看。值是 ``-1`` 不是空串：CUDA 遇到第一个不存在的编号
#: 就停，``-1`` 在 Linux 与 Windows 上都等于「没有卡」；空串在 Windows 上等于没设
#: （11-04 9800x3d 实测：Low IL 下 ``CUDA_VISIBLE_DEVICES=""`` 照样 cuInit=0、看得见 5080）。
#: 只是环境变量 —— 命令自己改掉它照样用得上（Windows 上没有墙管这件事；Linux 上没授权
#: 时墙本来就拦着 CUDA 初始化，cuInit=304）。
HIDDEN = {"CUDA_VISIBLE_DEVICES": "-1"}


def visible_indices() -> list[int] | None:
    """``nvidia-smi`` 看得见的卡的 index。查不出来（没有 nvidia-smi / 跑不通）→ None，不是空。"""
    try:
        target = execution_target.current()
    except execution_target.ExecutionTargetError:
        return None
    if target.kind == "wsl":
        from core.isolation import wsl_gpu_probe

        out = wsl_gpu_probe()
        if out is None or out.returncode != 0:
            return None
        text = out.stdout.decode("utf-8", errors="replace")
    elif target.is_local:
        exe = shutil.which("nvidia-smi")
        if not exe:
            return None
        try:
            out = subprocess.run([exe, "--query-gpu=index", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0:
            return None
        text = out.stdout
    else:
        return None
    found: list[int] = []
    for line in text.splitlines():
        index = line.strip()
        if index.isdecimal():
            found.append(int(index))
    return found


def _site_devices(indices: str, report: str) -> dict[int, Device]:
    """Match by UUID. Driver indices, CUDA ordinals and device minors can differ."""
    from defusedxml import ElementTree

    assigned = {s.strip() for s in os.environ.get(ASSIGNED_UUIDS, "").split(",")}
    mapping = {}
    for line in indices.splitlines():
        index, uuid = (s.strip() for s in line.split(","))
        if (not index.isdecimal() or not re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", uuid)
                or uuid in mapping or int(index) in mapping.values()):
            raise ValueError("ambiguous NVIDIA inventory")
        mapping[uuid] = int(index)
    available: dict[int, Device] = {}
    seen, minors = set(), set()
    for card in ElementTree.fromstring(report).findall("gpu"):
        uuid = (card.findtext("uuid") or "").strip()
        minor = (card.findtext("minor_number") or "").strip()
        if uuid not in mapping or uuid in seen or not minor.isdecimal() or int(minor) in minors:
            raise ValueError("ambiguous NVIDIA device identity")
        seen.add(uuid)
        minors.add(int(minor))
        # Both a positive site grant and positive absence of driver clients
        # are needed. MIG UUIDs and unknown process lists are never whole GPUs.
        processes = card.find("processes")
        if (uuid not in assigned or processes is None or len(processes)
                or (processes.text or "").strip()
                or card.findtext("mig_mode/current_mig") not in ("Disabled", "N/A", "[N/A]", None)):
            continue
        device = Device(mapping[uuid], uuid, int(minor))
        if _within_worker_masks(device) and _device_nodes_ready(device):
            available[device.index] = device
    if seen != set(mapping):
        raise ValueError("driver inventory changed during probe")
    return available


def _within_worker_masks(device: Device) -> bool:
    for name in ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES"):
        raw = os.environ.get(name)
        if raw is None or (name == "NVIDIA_VISIBLE_DEVICES" and raw == "all"):
            continue
        values = [s.strip() for s in raw.split(",")]
        if device.uuid in values:
            continue
        # CUDA ordinals can be reordered or container-relative. A numeric
        # CUDA mask alone cannot authorize a particular host GPU.
        if name == "NVIDIA_VISIBLE_DEVICES" and str(device.index) in values:
            continue
        return False
    return True


def _device_nodes_ready(device: Device) -> bool:
    for name in ("nvidiactl", "nvidia-uvm", f"nvidia{device.minor}"):
        path = Path("/dev") / name
        if not path.is_char_device() or path.is_symlink() or not os.access(path, os.R_OK | os.W_OK):
            return False
        if name == f"nvidia{device.minor}" and os.minor(path.stat().st_rdev) != device.minor:
            return False
    return True


def site_devices() -> dict[int, Device] | None:
    """Fresh operator-assigned, idle, addressable cards. None means unknown."""
    from xml.etree.ElementTree import ParseError

    if not execution_target.current().is_local or not os.environ.get(ASSIGNED_UUIDS):
        return None
    try:
        rows = subprocess.run(["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader"],
                              capture_output=True, text=True, timeout=15, check=True)
        report = subprocess.run(["nvidia-smi", "-q", "-x"],
                                capture_output=True, text=True, timeout=15, check=True)
        return _site_devices(rows.stdout, report.stdout)
    except (OSError, ValueError, ParseError, subprocess.SubprocessError):
        return None


def _locks_dir() -> Path:
    from core.sandbox import _jobs_root

    path = _jobs_root() / LOCK_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def job_observation(control: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    observation = _read(control / "gpu_observation.json")
    if observation and observation.get("runtime_id") == record["runtime_id"]:
        return observation
    return None


def child_alive(record: dict[str, Any]) -> bool:
    from shared.lib import process_control

    child = int(record.get("child_pid") or 0)
    if child <= 0:
        return False
    match = process_control.identity_matches(child, record.get("child_birth_identity"))
    return process_control.alive(child) if match is None else bool(match)


def _holder_alive(holder: dict[str, Any]) -> bool:
    from shared.lib import process_control

    role = holder.get("role")
    if role == "run":
        if holder.get("start_before") and time.time() >= float(holder["start_before"]):
            return False
        pid = int(holder.get("pid") or 0)
        if pid <= 0:
            return False
        match = process_control.identity_matches(pid, holder.get("birth"))
        return process_control.alive(pid) if match is None else bool(match)
    if role == "job":
        record = _read(Path(str(holder.get("control_dir") or "")) / "record.json")
        if record is None:
            # A vanished startup record releases the claim only after its
            # launch deadline. A corrupt/superseded record requires recovery.
            control = Path(holder["control_dir"])
            return control.exists() or time.time() < float(holder.get("start_before") or 0)
        if holder.get("runtime_id") and holder["runtime_id"] != record.get("runtime_id"):
            return True
        if child_alive(record):
            return True  # the payload may have outlived its supervisor
        status = str(record.get("status") or "created")
        if status in {"exited", "dead", "failed", "cancelled", "completed", "stopped"}:
            return False
        pid = int(record.get("pid") or 0)
        if not pid:
            created = float(record.get("created_at") or 0)
            return (time.time() - created) < _JOB_STARTUP_GRACE_S
        match = process_control.identity_matches(pid, record.get("birth_identity"))
        return process_control.alive(pid) if match is None else bool(match)
    return False


def _live_holders(data: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not data:
        return []
    holders = data.get("holders")
    if not isinstance(holders, list) or not holders:
        raise OSError("missing GPU ownership information")
    live = []
    for holder in holders:
        if (not isinstance(holder, dict) or holder.get("role") not in ("job", "run")
                or not holder.get("run_id") or holder["run_id"] != data.get("run_id")
                or (holder["role"] == "job" and not holder.get("control_dir"))
                or (holder["role"] == "run" and (type(holder.get("pid")) is not int
                                                 or holder["pid"] <= 0))):
            raise OSError("malformed GPU holder")
        try:
            if _holder_alive(holder):
                live.append(holder)
        except (TypeError, ValueError, OverflowError) as exc:
            raise OSError("malformed GPU holder identity") from exc
    return live


# A cyclic State may be collected *inside* any ledger operation. Never wait
# for another handle on that lock from the finalizer. Queue before trying the
# lock so its current owner can drain the original leases on the way out.
_pending_releases: dict[tuple[Path, str], GpuLease] = {}


def _drain_releases(root: Path) -> None:
    for key, lease in _pending_releases.copy().items():
        if key[0] == root:
            try:
                _release_run_locked(root, lease)
            except OSError:
                continue  # best effort, retry at the next ledger operation
            _pending_releases.pop(key, None)


@contextmanager
def _mutex():
    from shared.lib import filelock

    root = _locks_dir().absolute()
    with filelock.exclusive(root / ".mutex"):
        _drain_releases(root)
        try:
            yield root
        finally:
            _drain_releases(root)


def _release_collected(root: Path, pid: int, lease: GpuLease) -> None:
    from shared.lib import filelock

    if os.getpid() != pid or not root.is_dir():
        return
    _pending_releases[root, lease.token] = lease
    try:
        with filelock.exclusive(root / ".mutex", blocking=False):
            _drain_releases(root)
    except OSError:
        pass  # lock held here or elsewhere, leave the lease queued


def finalize_run_lease(state: Any, lease: GpuLease) -> weakref.finalize:
    return weakref.finalize(state, _release_collected, _locks_dir().absolute(), os.getpid(), lease)


def ledger(visible: list[int] | None = None) -> list[dict[str, Any]]:
    """每张卡现在是谁的（只列有活持有者的）。给开局说明、诊断与测试用。"""
    out = []
    for path in sorted(_locks_dir().glob("*.json")):
        data = _read(path)
        if (data is None or type(data.get("index")) is not int or path.is_symlink()
                or str(data.get("index")) != path.stem):
            raise OSError(f"unreadable GPU lease record: {path}")
        live = _live_holders(data)
        if live:
            out.append({"index": data.get("index"), "run_id": data.get("run_id"),
                        "target": data.get("target", "local"), "holders": live,
                        "uuid": data.get("uuid")})
    if visible is not None:
        out = [row for row in out if row.get("index") in visible]
    return out


def _free(visible: list[int], devices: dict[int, Device], holders: list[dict]) -> list[int]:
    target = execution_target.current().spec
    if any(row["target"] != target for row in holders):
        return []
    taken = {row["index"] for row in holders}
    taken_uuid = {row.get("uuid") for row in holders}
    return [i for i in dict.fromkeys(visible)
            if i in devices and i not in taken and devices[i].uuid not in taken_uuid]


def free_indices(visible: list[int] | None = None) -> list[int]:
    seen = visible_indices() if visible is None else visible
    if not seen:
        return []
    return _free(seen, site_devices() or {}, ledger())


def acquire(run_id: str, count: int, *, visible: list[int] | None = None,
            ceiling: int | None = None) -> GpuLease | None:
    """Reserve a short-lived launch lease. Jobs take ownership at prepare."""
    from shared.lib import process_control

    if count <= 0:
        return None
    target = execution_target.current().spec
    with _mutex():
        seen = visible_indices() if visible is None else visible
        holders = ledger()
        if ceiling is not None and count + sum(row["run_id"] == run_id for row in holders) > ceiling:
            return None
        devices = site_devices() or {}
        free = _free(seen or [], devices, holders)
        if len(free) < count:
            return None
        chosen = tuple(free[:count])
        token = secrets.token_hex(16)
        me = os.getpid()
        holder = {"role": "run", "pid": me, "birth": process_control.birth_identity(me),
                  "run_id": run_id, "start_before": time.time() + _JOB_STARTUP_GRACE_S}
        lease = GpuLease(chosen, run_id, target, tuple(devices[i] for i in chosen), token)
        created = []
        try:
            for index in chosen:
                path = _locks_dir() / f"{index}.json"
                _write(path, {"index": index, "run_id": run_id, "acquired_at": time.time(),
                              "target": target, "uuid": devices[index].uuid, "token": token, "holders": [holder]})
                created.append(path)
        except OSError:
            for path in created:
                path.unlink(missing_ok=True)
            raise
    return lease


def _reserved(lease: GpuLease) -> list[dict]:
    if (not lease.token or not lease.devices or tuple(d.index for d in lease.devices) != lease.indices
            or lease.target != execution_target.current().spec):
        return []
    rows = []
    for device in lease.devices:
        row = _read(_locks_dir() / f"{device.index}.json")
        if (not row or row.get("token") != lease.token or row.get("run_id") != lease.run_id
                or row.get("target") != lease.target or row.get("uuid") != device.uuid
                or not any(h.get("role") == "run" and h.get("pid") == os.getpid()
                           for h in _live_holders(row))):
            return []
        rows.append(row)
    return rows


def reserved(lease: GpuLease) -> bool:
    with _mutex():
        return bool(_reserved(lease))


def attach_job(lease: GpuLease, control_dir: Path | str) -> None:
    """Atomically validate ownership before handing each device to this job."""
    control = Path(control_dir)
    with _mutex():
        record = _read(control / "record.json")
        rows = _reserved(lease)
        if not record or not rows:
            raise ValueError("GPU launch reservation is absent, stale, or already consumed")
        devices = site_devices() or {}
        if any(devices.get(d.index) != d for d in lease.devices):
            raise ValueError("GPU assignment or driver occupancy changed before launch")
        for row in rows:
            row["holders"] = [{"role": "job", "control_dir": str(control),
                               "runtime_id": record.get("runtime_id"), "run_id": lease.run_id,
                               "start_before": float(record.get("created_at") or 0) + _JOB_STARTUP_GRACE_S}]
            _write(_locks_dir() / f"{row['index']}.json", row)


def verify_job_assignment(control: Path, record: dict[str, Any]) -> None:
    """Reconcile after daemonization, immediately before the first physical start."""
    assignment = record["gpu_assignment"]
    with _mutex():
        devices = site_devices() or {}
        for index, uuid, minor in zip(assignment["indices"], assignment["uuids"],
                                      assignment["minors"], strict=True):
            row = _read(_locks_dir() / f"{index}.json")
            if (not row or row.get("uuid") != uuid or devices.get(index) != Device(index, uuid, minor)
                    or row.get("run_id") != assignment["run_id"]
                    or row.get("target") != execution_target.current().spec
                    or not any(h.get("role") == "job" and h.get("runtime_id") == record["runtime_id"]
                               and time.time() < h["start_before"]
                               and Path(h["control_dir"]).resolve() == control.resolve()
                               for h in _live_holders(row))):
                raise ValueError("GPU job identity or device assignment is no longer valid")


def release_job(control: Path, record: dict[str, Any]) -> bool:
    """Remove only a confirmed terminal or explicitly abandoned job's claim."""
    if child_alive(record):
        return False
    with _mutex():
        for index in record["gpu_assignment"]["indices"]:
            path = _locks_dir() / f"{index}.json"
            row = _read(path)
            if not row:
                continue
            if any(h.get("role") == "job" and h.get("runtime_id") == record["runtime_id"]
                   and Path(h["control_dir"]).resolve() == control.resolve() for h in row["holders"]):
                path.unlink(missing_ok=True)
    return True


def release_run(lease: GpuLease) -> list[int]:
    """run 放掉自己那一份。返回这次真正空出来的卡（没有作业还占着的）。"""
    with _mutex() as root:
        return _release_run_locked(root, lease)


def _release_run_locked(root: Path, lease: GpuLease) -> list[int]:
    freed: list[int] = []
    me = os.getpid()
    for index in lease.indices:
        path = root / f"{index}.json"
        data = _read(path)
        if (not lease.token or data is None or data.get("run_id") != lease.run_id
                or data.get("token") != lease.token or data.get("target") != lease.target):
            continue
        holders = data.get("holders") or []
        remaining = [h for h in holders if not (
            isinstance(h, dict) and h.get("role") == "run" and h.get("pid") == me
            and h.get("run_id") == lease.run_id)]
        if len(remaining) == len(holders):
            continue  # already transferred to a job, or owned by another process
        if remaining:
            data["holders"] = remaining
            _write(path, data)
        else:
            path.unlink(missing_ok=True)
            freed.append(index)
    return freed


__all__ = ["GpuLease", "HIDDEN", "LOCK_DIR", "acquire", "attach_job", "free_indices", "ledger",
           "release_run", "visible_indices"]
