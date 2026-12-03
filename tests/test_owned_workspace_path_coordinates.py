"""Project coordinates for a node's own files must not create a second owner directory."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from core.project_workspace import (
    ProjectWorkspaceError,
    resolve_tool_path,
    tool_relpath,
    working_directory,
)
from core.state import State
from shared.tools.builtin import _list_files, _read_file, _search_files, _write_file


def _bound_state(tmp_path: Path, node_type: str = "writing") -> State:
    project = tmp_path / "project"
    project.mkdir()
    for directory in ("paper", "plan", "experiments", "figures", "reviews", "notes"):
        (project / directory).mkdir()
        (project / directory / "README.md").write_text(f"# {directory}\n")
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Path contract test"),
        ("config", "user.email", "path-test@example.test"),
        ("add", "."),
        ("commit", "-m", "Initialize workspace"),
    ):
        subprocess.run(["git", "-C", str(project), *args], check=True,
                       capture_output=True, text=True)
    return State.new(node_type, tmp_path / "runtime", project_id="path-contract",
                     project_worktree=project)


@pytest.mark.asyncio
async def test_own_project_coordinate_creates_the_real_manuscript(tmp_path):
    state = _bound_state(tmp_path)
    result = await _write_file(state, "paper/manuscript/sections/results.tex", "measured result\n")
    target = state.project_worktree / "paper/manuscript/sections/results.tex"
    assert result["status"] == "success"
    assert Path(result["path"]) == target
    assert target.read_text() == "measured result\n"
    assert not (state.project_worktree / "paper/paper").exists()


@pytest.mark.asyncio
async def test_nested_history_cannot_shadow_generic_read_write_list_or_search(tmp_path):
    state = _bound_state(tmp_path)
    canonical = state.project_worktree / "paper/manuscript"
    shadow = state.project_worktree / "paper/paper/manuscript"
    canonical.mkdir()
    shadow.mkdir(parents=True)
    (canonical / "results.tex").write_text("canonical evidence\n")
    (shadow / "results.tex").write_text("historical shadow\n")
    (shadow / "shadow-only.txt").write_text("historical shadow\n")

    read = await _read_file(state, "paper/manuscript/results.tex")
    listing = await _list_files(state, "paper/manuscript")
    search = await _search_files(state, "evidence", "paper/manuscript")
    assert "canonical evidence" in read["content"]
    assert "historical shadow" not in read["content"]
    assert listing["status"] == "success"
    assert not any("shadow-only" in entry["path"] for entry in listing["entries"])
    assert search["root"] == str(canonical)
    assert [match["text"] for match in search["matches"]] == ["canonical evidence"]

    written = await _write_file(state, "paper/manuscript/results.tex", "revised evidence\n")
    assert written["status"] == "success"
    assert (canonical / "results.tex").read_text() == "revised evidence\n"
    assert (shadow / "results.tex").read_text() == "historical shadow\n"


@pytest.mark.asyncio
async def test_missing_canonical_file_does_not_fall_back_to_nested_history(tmp_path):
    state = _bound_state(tmp_path)
    shadow = state.project_worktree / "paper/paper/manuscript/results.tex"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("do not overwrite\n")
    read = await _read_file(state, "paper/manuscript/results.tex")
    assert read["status"] == "error"
    written = await _write_file(state, "paper/manuscript/results.tex", "new result\n")
    assert written["status"] == "success"
    assert Path(written["path"]) == state.project_worktree / "paper/manuscript/results.tex"
    assert shadow.read_text() == "do not overwrite\n"


def test_intentional_nested_owner_directory_has_an_unambiguous_receipt(tmp_path):
    state = _bound_state(tmp_path)
    nested = state.project_worktree / "paper/paper/manuscript/results.tex"
    nested.parent.mkdir(parents=True)
    nested.write_text("intentional nested file\n")
    receipt = tool_relpath(state, nested)
    assert receipt == "workspace/paper/manuscript/results.tex"
    assert resolve_tool_path(state, receipt) == nested
    assert resolve_tool_path(state, receipt, write=True) == nested
    assert tool_relpath(state, state.project_worktree / "paper/manuscript/new.tex") == "manuscript/new.tex"


@pytest.mark.parametrize("node_type,owned", [
    ("writing", "paper"), ("analysis", "plan"), ("experiment", "experiments"),
    ("postprocess", "figures"), ("_reviewer", "reviews"),
])
def test_own_directory_coordinates_apply_to_each_directory_owner(tmp_path, node_type, owned):
    state = _bound_state(tmp_path, node_type)
    target = state.project_worktree / owned / "new/result.txt"
    assert resolve_tool_path(state, f"{owned}/new/result.txt") == target
    assert resolve_tool_path(state, f"{owned}/new/result.txt", write=True) == target


def test_existing_node_relative_and_explicit_coordinates_keep_their_meaning(tmp_path):
    state = _bound_state(tmp_path)
    root = state.project_worktree
    assert resolve_tool_path(state, "manuscript/new.tex", write=True) == root / "paper/manuscript/new.tex"
    assert resolve_tool_path(state, "workspace/paper/new.tex", write=True) == root / "paper/paper/new.tex"
    assert resolve_tool_path(state, "project/paper/new.tex", write=True) == root / "paper/new.tex"
    assert resolve_tool_path(state, "paperwork/new.tex", write=True) == root / "paper/paperwork/new.tex"
    # Another owner's name does not become a second write anchor.
    assert resolve_tool_path(state, "figures/new.svg", write=True) == root / "paper/figures/new.svg"


def test_cross_node_reads_stay_available_and_writes_remain_refused(tmp_path):
    state = _bound_state(tmp_path)
    target = state.project_worktree / "experiments/measured.txt"
    target.write_text("measured result\n")
    assert resolve_tool_path(state, "experiments/measured.txt") == target
    for path in ("project/experiments/measured.txt", "paper/../experiments/measured.txt",
                 str(target), "paper/../../outside.txt"):
        with pytest.raises(ProjectWorkspaceError):
            resolve_tool_path(state, path, write=True)
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(state, "paper/../../outside.txt")


@pytest.mark.requires_symlink
def test_own_coordinate_never_falls_back_after_a_symlink_escape(tmp_path):
    state = _bound_state(tmp_path)
    root = state.project_worktree
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "result.txt").write_text("outside\n")
    (root / "paper/link").symlink_to(outside, target_is_directory=True)
    shadow = root / "paper/paper/link/result.txt"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("shadow\n")
    for write in (False, True):
        with pytest.raises(ProjectWorkspaceError):
            resolve_tool_path(state, "paper/link/result.txt", write=write)


@pytest.mark.requires_symlink
def test_symlink_into_another_owner_does_not_grant_write_access(tmp_path):
    state = _bound_state(tmp_path)
    root = state.project_worktree
    (root / "paper/linked-figures").symlink_to(root / "figures", target_is_directory=True)
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(state, "paper/linked-figures/new.svg", write=True)
    # In-scope symlinks retain their existing semantics.
    (root / "paper/real").mkdir()
    (root / "paper/alias").symlink_to(root / "paper/real", target_is_directory=True)
    assert resolve_tool_path(state, "paper/alias/new.txt", write=True) == root / "paper/real/new.txt"


def test_scratch_anchored_orchestrator_keeps_its_existing_default(tmp_path):
    state = _bound_state(tmp_path, "_orchestrator")
    scratch = working_directory(state)
    assert resolve_tool_path(state, "notes/draft.txt", write=True) == scratch / "notes/draft.txt"
    assert resolve_tool_path(state, "project/notes/final.txt", write=True) == state.project_worktree / "notes/final.txt"


def test_project_binding_alone_does_not_change_a_different_working_directory(tmp_path):
    state = _bound_state(tmp_path)
    state.workspace_root = Path(state.root) / "work" / "private-work"
    target = state.workspace_root / "paper/manuscript/results.tex"
    assert resolve_tool_path(state, "paper/manuscript/results.tex", write=True) == target
    assert tool_relpath(state, target) == "paper/manuscript/results.tex"


def test_unbound_cli_paths_do_not_gain_project_coordinates(tmp_path):
    state = State.new("writing", tmp_path / "runtime")
    target = working_directory(state) / "paper/manuscript/results.tex"
    assert resolve_tool_path(state, "paper/manuscript/results.tex", write=True) == target
    assert tool_relpath(state, target) == "paper/manuscript/results.tex"
