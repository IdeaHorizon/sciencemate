"""Data computation files live in the model-owned workspace, not runtime state."""
from pathlib import Path
from typing import Any


def require_writable_output(state: Any, target: Path) -> Path:
    """Use Core's actual model scope before a host adapter writes business data."""
    from core.project_workspace import ProjectWorkspaceError
    from core.sandbox import SandboxContractError, model_path_is_writable

    try:
        writable = model_path_is_writable(state, target)
    except SandboxContractError as exc:
        raise ProjectWorkspaceError(str(exc)) from exc
    if not writable:
        raise ProjectWorkspaceError(f"Data output is outside the model work scope: {target}")
    return target


def work_root(state: Any) -> Path:
    from core.project_workspace import ProjectWorkspaceError, working_directory

    workspace = working_directory(state).resolve()
    root = (workspace / ".data_node_work" / str(state.run_id)).resolve(strict=False)
    if not root.is_relative_to(workspace):
        raise ProjectWorkspaceError("Data work directory escapes its workspace")
    return require_writable_output(state, root)


def generated_root(state: Any) -> Path:
    """Default directory shared by Python writers and consumers of their files."""
    return work_root(state) / "generated"


def readable_work_roots(state: Any) -> tuple[Path, ...]:
    """Old run-local material remains readable; new work never rewrites it."""
    current = work_root(state)
    legacy = Path(state.root).resolve() / ".data_node_work"
    return (current,) if current == legacy else (current, legacy)
