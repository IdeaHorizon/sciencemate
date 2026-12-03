"""Experiment-owned subprocess policy layered over the framework sandbox API."""
from __future__ import annotations

from pathlib import Path
from typing import Any


class PathRoleSandboxContractError(RuntimeError):
    """路径角色无法形成可信且可兑现的子进程写能力。"""


class PythonSandboxContractError(PathRoleSandboxContractError):
    """路径角色无法形成不自相矛盾的 Python 写能力。"""


class BashSandboxContractError(PathRoleSandboxContractError):
    """路径角色无法形成不自相矛盾的 Bash 写能力。"""


def _canonical_path(value: Any) -> Path | None:
    if value is None or not str(value).strip():
        return None
    try:
        return Path(str(value)).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _inside(path: Path | None, root: Path | None) -> bool:
    return bool(path is not None and root is not None
                and (path == root or path.is_relative_to(root)))


def _nearest_existing_overlay(path: Path | None) -> Path | None:
    """不存在的 protected role 由最近存在祖先承接只读覆盖。"""
    current = path
    while current is not None and not current.exists():
        parent = current.parent
        if parent == current:
            return current if current.exists() else None
        current = parent
    return current


def runtime_state_write_forbidden(state: Any, value: str | Path) -> bool:
    """Roles/grants cannot turn Core's runtime control tree into model work."""
    root = _canonical_path(getattr(state, "root", None))
    path = _canonical_path(value)
    if root is None or path is None:
        return False
    if _inside(root, path):
        return True
    if not _inside(path, root):
        return False
    from core.sandbox import model_path_is_writable
    return not model_path_is_writable(state, path)


def validate_model_payload_roots(state: Any, writable: list[Path], readonly: list[Path]) -> tuple[list[Path], list[Path]]:
    """Check the actual process/manifest projection, not code or role labels."""
    for value in writable:
        if runtime_state_write_forbidden(state, value):
            raise PathRoleSandboxContractError(f"framework_control_write_forbidden: {value}")
    root = _canonical_path(getattr(state, "root", None))
    readonly = list(readonly)
    if root is not None and root.exists() and root not in readonly:
        readonly.append(root)
    return list(writable), readonly


_APPROVED_WRITE_CAPABILITIES_KEY = "_approved_subprocess_write_roots"


def overlaps_project_worktree(state: Any, path: str | Path) -> bool:
    worktree = _canonical_path(getattr(state, "project_worktree", None))
    candidate = _canonical_path(path)
    return _inside(candidate, worktree) or _inside(worktree, candidate)


def approved_subprocess_write_roots(state: Any) -> list[Path]:
    hook_state = getattr(state, "hook_state", None)
    entries = hook_state.get(_APPROVED_WRITE_CAPABILITIES_KEY) if isinstance(hook_state, dict) else None
    if not isinstance(entries, list):
        return []
    return [path for value in entries
            if (path := _canonical_path(value)) is not None
            and not overlaps_project_worktree(state, path)
            and not runtime_state_write_forbidden(state, path)]


def register_approved_subprocess_write_root(state: Any, value: str) -> Path:
    """记录由本进程消费人工确认后签发的 run-local 路径能力。"""
    path = _canonical_path(value)
    if path is None or not path.is_absolute():
        raise PathRoleSandboxContractError("人工批准路径不是有效绝对路径")
    if overlaps_project_worktree(state, path):
        raise PathRoleSandboxContractError("项目目录的写入范围由 Core 分配")
    if runtime_state_write_forbidden(state, path):
        raise PathRoleSandboxContractError("runtime control directories cannot be granted to model code")
    hook_state = getattr(state, "hook_state", None)
    if not isinstance(hook_state, dict):
        raise PathRoleSandboxContractError("run 缺少可持久化 capability 状态")
    entries = hook_state.setdefault(_APPROVED_WRITE_CAPABILITIES_KEY, [])
    if not isinstance(entries, list):
        raise PathRoleSandboxContractError("路径 capability 状态损坏")
    rendered = str(path)
    if rendered not in entries:
        entries.append(rendered)
    return path


def _local_write_capability_roots(state: Any) -> list[Path]:
    """仅从 Core 已授予写根和本进程消费的人工批准构造能力。"""
    from core import sandbox

    writable, _readonly = sandbox.model_tool_roots(state)
    if writable is None:
        raise PathRoleSandboxContractError("model write boundary is unavailable")
    values = list(writable or [])
    values.extend(approved_subprocess_write_roots(state))
    roots: list[Path] = []
    for value in values:
        path = _canonical_path(value)
        if path is not None and path not in roots:
            roots.append(path)
    return roots


def path_has_local_write_capability(state: Any, value: str | Path) -> bool:
    if runtime_state_write_forbidden(state, value):
        return False
    path = _canonical_path(value)
    return any(_inside(path, root) for root in _local_write_capability_roots(state))


def _role_has_local_write_capability(state: Any, role_path: Path) -> bool:
    # 必须覆盖整个 role root；只因 role 内某个子路径已可写，不能反向扩成整树 bind。
    return any(
        _inside(role_path, root)
        for root in _local_write_capability_roots(state)
    )


def python_sandbox_roots(
    state: Any, cwd: str | None, *, authorized_targets: list[str] | None = None,
) -> tuple[list[Path], list[Path]]:
    """Python and Bash share actual capabilities and explicit readonly roles."""
    try:
        return bash_sandbox_roots(state, cwd, authorized_targets=authorized_targets)
    except BashSandboxContractError as exc:
        raise PythonSandboxContractError(str(exc)) from exc


_BASH_CWD_WRITABLE_ROLES = frozenset({
    "run_root", "build_root", "managed_source_root",
    "approved_write_root", "dependency_root",
})
_BASH_TARGET_WRITABLE_ROLES = frozenset({
    *_BASH_CWD_WRITABLE_ROLES, "source_worktree_root", "source_patch_root",
})


def bash_sandbox_roots(
    state: Any, cwd: str | None, *,
    authorized_targets: list[str] | None = None,
) -> tuple[list[Path], list[Path]]:
    """把已通过 scope guard 的路径角色精确回放到 Bash OS 沙箱。

    路径角色只描述语义，不能自行扩张 OS 能力。只有 Core 已授予写根，或
    本进程消费人工确认后登记的精确路径，才能成为新增 bind。cwd 只选择正常
    执行根；源码 worktree 还必须有已解析写目标。
    """
    from core import sandbox
    try:
        from .path_roles import collect_path_roles, validate_path_roles
    except ImportError:  # pragma: no cover - node runtime import style
        from tools.path_roles import collect_path_roles, validate_path_roles

    contract = validate_path_roles(state)
    if not contract["valid"]:
        raise BashSandboxContractError("; ".join(contract["errors"]))

    base_writable, readonly = sandbox.model_tool_roots(state)
    if base_writable is None:
        raise BashSandboxContractError("model write boundary is unavailable")
    roles = collect_path_roles(state)
    state_root = _canonical_path(getattr(state, "root", None))

    # Trusted lifecycle capability may include state.root; model payloads must
    # never inherit transcript/artifact/recovery writes. Keep runtime state and
    # 角色压成只读，再只回绑本次 cwd 或已确认目标对应的精确 role root。
    integrity_overlays: list[Path] = []
    integrity_values = [getattr(state, "root", None)]
    integrity_values.extend(
        role.path for role in roles
        if (not role.writable or role.container_only
            or role.role in {
                "source_baseline_root", "source_worktree_root",
                "source_patch_root", "dependency_root",
            })
    )
    for value in integrity_values:
        overlay = _nearest_existing_overlay(_canonical_path(value))
        if overlay is not None and overlay not in integrity_overlays:
            integrity_overlays.append(overlay)

    protected: list[Path] = []
    for value in [*(readonly or []), *integrity_overlays]:
        overlay = _nearest_existing_overlay(_canonical_path(value))
        if overlay is not None and overlay not in protected:
            protected.append(overlay)

    # 移除等于/位于只读覆盖内部的 Core 写根 —— 以及**包含**只读覆盖的宽祖先根。
    #
    # 后者曾经被认为无害（原注释：「祖先宽根仍保留，后续 readonly overlay 会遮住
    # 其中的 state/source 子树」）。2026-09-08 实测证伪：可写根一旦自身落在某个只读
    # 根内部（Project 绑定的 run 里 workspace_root 就住在只读的 project worktree
    # 内），core.isolation._native.write_layers 会把它归入 priority 层，而 bwrap 的
    # 绑定次序是 broad(rw) → readonly(ro) → priority(rw)：priority 在只读之后，于是
    # 这个宽根的 --bind 反过来盖掉了嵌套在它内部的 source_baseline_root 的 --ro-bind，
    # 不可变基线被成功改写。Landlock 更彻底 —— 纯放行清单没有 deny 层，放行祖先就
    # 等于放行全部子树。
    #
    # 只在真的存在嵌套只读覆盖时才丢弃：没有嵌套时宽根无害，保持既有行为。
    writable: list[Path] = []
    for value in base_writable or []:
        path = _canonical_path(value)
        if path is None or any(_inside(path, root) for root in integrity_overlays):
            continue
        if any(_inside(root, path) and root != path for root in integrity_overlays):
            continue
        if path not in writable:
            writable.append(path)

    cwd_path = _canonical_path(cwd)
    target_paths = [
        path for value in (authorized_targets or [])
        if (path := _canonical_path(value)) is not None
    ]

    for role in roles:
        path = _canonical_path(role.path)
        if path is None:
            continue
        cwd_allowed = (
            role.writable and not role.container_only
            and role.role in _BASH_CWD_WRITABLE_ROLES
            and _inside(cwd_path, path)
        )
        target_allowed = (
            role.writable and not role.container_only
            and role.role in _BASH_TARGET_WRITABLE_ROLES
            and any(_inside(target, path) for target in target_paths)
        )
        allowed = cwd_allowed or target_allowed
        if allowed:
            if path == state_root:
                raise BashSandboxContractError(
                    f"framework_state_root_write_forbidden: {role.role}={path}")
            if not _role_has_local_write_capability(state, path):
                raise BashSandboxContractError(
                    f"path_capability_required: {role.role}={path}")
            if not path.exists():
                raise BashSandboxContractError(
                    f"受权路径角色尚未物化：{role.role}={path}")
            if path not in writable:
                writable.append(path)

    return validate_model_payload_roots(state, writable, protected)
