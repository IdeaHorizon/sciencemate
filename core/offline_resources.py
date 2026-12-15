"""Project-scoped inputs for unattended work, read from the operator's grant registry.

A protocol, node input or checkpoint can describe a source but cannot authorize
it. Re-evaluate the registry on each request (including redirects), independently
of the longer-lived compute inventory used for planning.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from core import capabilities, execution_target, runtime_capabilities

SCOPED_KINDS = {"egress_host", "model_weight"}
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")


def valid_entry(row: dict) -> bool:
    kind = row.get("kind")
    required = {"kind", "project_id", "node_type", "execution_target", "expires_at"}
    required |= {"host"} if kind == "egress_host" else {"model", "path", "sha256"}
    if set(row) - {"task_contract_digest"} != required:
        return False
    if not all(isinstance(v, str) and v.strip() and "*" not in v for v in row.values()):
        return False
    try:
        if datetime.fromisoformat(row["expires_at"]).tzinfo is None:
            return False
        execution_target.parse(row["execution_target"])
    except ValueError:
        return False
    if kind == "egress_host":
        return len(row["host"]) <= 253 and bool(_DNS.fullmatch(row["host"]))
    return (
        kind == "model_weight"
        and Path(row["path"]).is_absolute()
        and bool(re.fullmatch(r"[0-9a-f]{64}", row["sha256"]))
    )


def _scoped(state: Any, kind: str) -> list[dict]:
    project = getattr(state, "project_id", None)
    if not project:
        return []
    # The admin-owned registry is per organisation. _load_grants limits it to
    # this account and the explicit 'default' section. Never cache authority.
    try:
        rows, error = capabilities._load_grants()
        target = execution_target.current().spec
    except (OSError, ValueError, KeyError):
        return []
    if error or not any(row.get("kind") == kind for row in rows):
        return []

    # Even a configured path cannot delegate authority to a worktree, an
    # agent-writable mount or a checkpoint. Fail closed for incomplete scopes.
    from core.sandbox import model_path_is_writable

    try:
        registry = capabilities.grants_path()
        path = registry.resolve(strict=True)
        if (
            registry.is_symlink()
            or any(
                root and path.is_relative_to(Path(root).resolve())
                for root in (state.root, getattr(state, "project_worktree", None))
            )
            or model_path_is_writable(state, path)
        ):
            return []
    except (AttributeError, OSError, RuntimeError, ValueError):
        return []
    now = datetime.now(UTC)
    return [
        row
        for row in rows
        if row.get("kind") == kind
        and valid_entry(row)
        and row["project_id"] == project
        and row["node_type"] == state.node_type
        and row["execution_target"] == target
        and (
            "task_contract_digest" not in row
            or row["task_contract_digest"] == getattr(state, "task_contract_digest", None)
        )
        and datetime.fromisoformat(row["expires_at"]) > now
    ]


def authorized_hosts(state: Any) -> dict[str, str]:
    if not runtime_capabilities.has_runtime_capability(
        state, runtime_capabilities.EXTERNAL_DOWNLOAD_CAPABILITY
    ):
        return {}
    return {row["host"]: row["expires_at"] for row in _scoped(state, "egress_host")}


def _identity(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=64)
def _digest(path: Path, identity: tuple[int, ...]) -> str:
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if _identity(path) != identity:
        raise OSError("Weight file changed during verification")
    return digest


async def prepare_weights(state: Any) -> None:
    """Keep large first-time hashes off the worker's control event loop."""
    import asyncio

    if (
        getattr(state, "sandbox_manifest", None)
        and execution_target.current().is_local
        and _scoped(state, "model_weight")
    ):
        # Only the digest of a particular file identity is reused. The prompt
        # rechecks the mount, identity, authority and expiry after hashing.
        await asyncio.to_thread(verified_weights, state)


def verified_weights(state: Any) -> list[dict]:
    """Only attest bytes on an explicitly granted, read-only mount.

    This is a file inventory, never proof that a model or all of its shards
    can be loaded. No implicit scanning of the user's cache.
    """
    from core.sandbox import manifest_mount_paths, model_path_is_writable

    result = []
    for row in _scoped(state, "model_weight"):
        try:
            path = Path(row["path"]).resolve(strict=True)
            if (
                not path.is_file()
                or not any(path.is_relative_to(root) for root in manifest_mount_paths(state, "ro"))
                or model_path_is_writable(state, path)
            ):
                continue
            stat = _identity(path)
            if stat[2] and _digest(path, stat) == row["sha256"]:
                result.append({k: row[k] for k in ("model", "path", "sha256")})
        except (OSError, ValueError, RuntimeError):
            continue
    return result


def snapshot(state: Any) -> dict:
    """Planning facts, never a reservation or a capability."""
    from core import model_roles, resource_budget, sandbox
    from core.research_deadline import remaining

    policy = sandbox.effective_egress_policy(state)
    seconds = remaining(state)
    tokens = getattr(state, "tokens_limit", 0)
    allowed = runtime_capabilities.has_runtime_capability(
        state, runtime_capabilities.EXTERNAL_DOWNLOAD_CAPABILITY
    )
    budget = {}
    usage = resource_budget.usage(state)
    if usage:
        for name, used in (
            ("concurrent_jobs", "active_jobs"),
            ("core_hours", "used_core_hours"),
            ("disk_bytes", "used_disk_bytes"),
        ):
            cap = usage["limits"].get(name)
            if cap is not None:
                budget[name] = max(0, cap - usage[used])
    result = {
        "target": execution_target.current().spec,
        "roles": {role: binding.model for role, binding in model_roles.bound_roles().items()},
        "budget_remaining": budget,
        "external_download": allowed,
        "download_domains": policy["from_environment"] if allowed else [],
        "exact_hosts": policy["granted"] if allowed else [],
        "policy_expiry": authorized_hosts(state),
        "seconds_before_closeout": None if seconds is None else max(0, int(seconds)),
        "tokens_remaining": max(0, tokens - state.tokens_used) if tokens > 0 else None,
        "cost_limit": None,
    }
    if not execution_target.current().is_local:
        return result  # local hardware cannot establish a remote target's capacity
    from shared.lib import hostinfo

    raw = getattr(state, "sandbox_manifest", None)
    limits = (
        sandbox.parse_manifest(raw).ceiling if raw else sandbox.SandboxCeiling.from_environment()
    )
    cpus = hostinfo.available_cpus()
    memory = hostinfo.memory().available_bytes
    workspace = getattr(state, "workspace_root", None) or state.root
    walltime = limits.walltime_seconds
    if result["seconds_before_closeout"] is not None:
        walltime = min(walltime, result["seconds_before_closeout"])
    disk = hostinfo.disk(workspace).free_bytes
    result.update(
        cpu_limit=min(cpus, limits.cpus) if cpus is not None else None,
        memory_bytes=min(memory, limits.memory_bytes) if memory is not None else None,
        disk_bytes=min(disk, limits.storage_bytes, budget.get("disk_bytes", disk))
        if disk is not None
        else None,
        command_walltime_seconds=walltime,
        gpu=sandbox.gpu_capability().as_dict(),
        verified_weight_files=verified_weights(state),
    )
    return result


def render(state: Any) -> str:
    import json

    try:
        facts = snapshot(state)
    except Exception as exc:
        return f"任务资源暂无法核实（{type(exc).__name__}）。在承诺实验前请先探测。"
    return (
        "本轮启动时的资源快照（null 为未知或未设，提交时重新核对）。"
        "权重仅核对列出的文件摘要，仍须验证加载和评测。"
        "下载须逐跳核对，授权不足时改用合规来源或将缺口交回 Analysis，勿重复申请。\n"
        + json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
    )
