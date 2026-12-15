"""A separate runtime is host authority, never an external data volume."""
from dataclasses import replace
from pathlib import Path
import sys

import pytest

from core import sandbox
from core.bootstrap import bootstrap
from core.executor import _inherit_sandbox_capability
from core.project_workspace import working_directory
from core.state import State
from core.tool_registry import execute
from tests.test_project_workspace import _worktree


def _separate_layout(tmp_path, modern, node="experiment"):
    bootstrap()
    workspace = _worktree(tmp_path)
    runs = tmp_path / "runtime/session/runs"
    parent = State.new("_orchestrator", runs, project_worktree=workspace)
    child = State.new(node, runs, project_worktree=workspace)
    volume = tmp_path / "external"
    protected = volume / "inputs"
    protected.mkdir(parents=True)
    mounts = {workspace: "rw", runs: "rw", Path(__file__).resolve().parents[1]: "ro",
              volume: "rw", protected: "ro"}
    manifest = sandbox.SandboxManifest(
        attempt_id="platform", run_id=parent.run_id,
        mounts=tuple((str(p.resolve()), mounts[p]) for p in
                     sorted(mounts, key=lambda p: (len(p.parts), str(p)))),
        resource_writes=(str(volume.resolve()),) if modern else None,
    )
    manifest.validate()
    parent.sandbox_manifest = manifest.canonical_payload()
    parent.sandbox_manifest_hash = manifest.sha256
    _inherit_sandbox_capability(child, parent)
    assert child.sandbox_manifest_hash == manifest.sha256
    return parent, child, volume


@pytest.mark.parametrize("modern", [True, False])
@pytest.mark.asyncio
async def test_real_experiment_tools_inherit_only_the_work_and_scratch_paths(tmp_path, modern):
    from nodes.experiment.tools.safe_bash import _ensure_hardened_attempt_manifest
    from nodes.experiment.tools.run_contract import _classify_experiment_scope
    parent, state, volume = _separate_layout(tmp_path, modern)
    state.hook_state["node_inputs"] = {"experiment_focus": "Check projection", "stage": "diagnostic"}
    classification = await _classify_experiment_scope(
        state, scope="operation", reason="Check the workspace projection")
    assert classification["status"] == "success"
    original = state.sandbox_manifest_hash
    assert _ensure_hardened_attempt_manifest(state).sha256 == original
    assert state.root.parent.resolve() not in sandbox.model_tool_roots(state)[0]
    assert state.root.resolve() in sandbox.write_roots_for(state)
    assert sandbox.model_path_is_writable(state, state.root / "scratch/probe")
    assert sandbox.model_path_is_writable(state, volume / "new")
    for protected in (parent.root, state.root, volume / "inputs"):
        assert not sandbox.model_path_is_writable(state, protected / "approval.json")
    for tool, args in (("safe_run_bash", {"cmd": "echo projection_ok"}),
                       ("safe_execute_python", {"code": "print('projection_ok')"})):
        result = await execute(tool, state, **args)
        assert result["status"] == "success", result
        assert "projection_ok" in str(result)
    assert state.sandbox_manifest_hash == original


@pytest.mark.parametrize("modern", [True, False])
@pytest.mark.parametrize("tool", ["run_bash", "execute_python"])
@pytest.mark.asyncio
async def test_controls_and_read_only_volumes_are_immutable_in_child_process(tmp_path, modern, tool):
    import shlex
    parent, state, volume = _separate_layout(tmp_path, modern, node="postprocess")
    victims = [p / "fact" for p in (parent.root, state.root, volume / "inputs")]
    for path in victims:
        path.write_text("original")
    code = f"""from pathlib import Path
for path in {list(map(str, victims))!r}:
    try:
        Path(path).write_text("changed")
    except OSError:
        pass
Path("result").write_text("ok")
"""
    args = {"code": code} if tool == "execute_python" else {"cmd": shlex.join([sys.executable, "-c", code])}
    result = await execute(tool, state, timeout=30, **args)
    assert result["status"] == "success", result
    assert (working_directory(state) / "result").read_text() == "ok"
    assert all(path.read_text() == "original" for path in victims)


def test_resource_roles_are_frozen_and_legacy_hashes_do_not_change(tmp_path):
    _, state, volume = _separate_layout(tmp_path, False)
    old = sandbox.parse_manifest(state.sandbox_manifest)
    assert old.sha256 == state.sandbox_manifest_hash
    assert "resource_writes" not in old.canonical_payload()
    host_only = replace(old, resource_writes=())
    assert host_only.sha256 != old.sha256
    state.sandbox_manifest = host_only.canonical_payload()
    state.sandbox_manifest_hash = host_only.sha256
    assert not sandbox.model_path_is_writable(state, volume / "file")
    with pytest.raises(sandbox.SandboxContractError, match="resource_writes"):
        replace(old, resource_writes=(str(volume / "inputs"),)).validate()


@pytest.mark.requires_symlink
def test_redirected_resource_cannot_delegate_write_to_an_unrelated_location(tmp_path):
    _, state, volume = _separate_layout(tmp_path, True)
    victim = tmp_path / "victim"
    volume.rename(victim)
    volume.symlink_to(victim, target_is_directory=True)
    with pytest.raises(sandbox.SandboxContractError, match="symlink"):
        sandbox.model_tool_roots(state)


@pytest.mark.requires_symlink
def test_landlock_complement_skips_symlinked_siblings(tmp_path):
    from core.isolation._native import write_layers
    hole = tmp_path / "volume/protected"
    hole.mkdir(parents=True)
    alias = hole.parent / "alias"
    alias.symlink_to(hole, target_is_directory=True)
    allowed, honored, _ = write_layers([hole.parent], [hole], persistent_cache=False).allow_list()
    assert honored and alias not in allowed and hole not in allowed
