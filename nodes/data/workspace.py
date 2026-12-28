"""Data computation files live in the model-owned workspace, not runtime state."""
from pathlib import Path
from typing import Any


def require_writable_output(state: Any, target: Path) -> Path:
    """Use Core's actual model scope before a host adapter writes business data."""
    from core.project_workspace import ProjectWorkspaceError, checked_output_path, working_directory
    from core.sandbox import SandboxContractError, model_path_is_writable

    # Validate the path as declared, before following a link to a different
    # (even otherwise writable) asset or directory in this same workspace.
    root = working_directory(state, create=False).absolute()
    path = Path(target).absolute()
    if path.is_relative_to(root):
        path = root.resolve() / path.relative_to(root)
    try:
        writable = model_path_is_writable(state, path)
    except SandboxContractError as exc:
        raise ProjectWorkspaceError(str(exc)) from exc
    if not writable:
        raise ProjectWorkspaceError(f"Data output is outside the model work scope: {target}")
    return checked_output_path(path)


def work_root(state: Any) -> Path:
    from core.project_workspace import mutable_node_path, working_directory

    workspace = working_directory(state, create=False)
    return mutable_node_path(state, workspace / ".data_node_work" / str(state.run_id))


def generated_root(state: Any) -> Path:
    """Default directory shared by Python writers and consumers of their files."""
    return work_root(state) / "generated"


def readable_work_roots(state: Any) -> tuple[Path, ...]:
    """Old run-local material remains readable; new work never rewrites it."""
    current = work_root(state)
    legacy = Path(state.root).resolve() / ".data_node_work"
    return (current,) if current == legacy else (current, legacy)
