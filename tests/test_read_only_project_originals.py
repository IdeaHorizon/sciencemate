"""A directory grant says where a node works, not who created the files in it."""
from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from core import isolation
from core.bootstrap import bootstrap
from core.project_workspace import ProjectWorkspaceError, resolve_tool_path, run_scratch_directory
from core.sandbox import model_path_is_writable, model_tool_roots, model_tool_wall
from core.side_effect_contract import (
    declare_read_only, dispatch_promise, end_read_only, promised_read_only,
    refuse_user_source_write, requires_new_evidence,
)
from core.state import State
from core.tool_registry import execute


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    for name in ("data/raw.csv", "paper/main.tex", "literature/references.bib", "notes/check.md"):
        (root / name).parent.mkdir(parents=True)
        (root / name).write_text("original\n")
    for args in (("init", "-b", "main"), ("add", "."),
                 ("-c", "user.name=Test", "-c", "user.email=test@example.test",
                  "commit", "-m", "Originals")):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    bootstrap()
    return root.resolve()


def _state(project, node="data"):
    return State.new(node, project.parent / "runs", project_worktree=project)


@pytest.mark.parametrize(("node", "name"), [
    ("data", "raw.csv"), ("writing", "main.tex"), ("literature", "references.bib"),
])
def test_untrusted_existing_files_do_not_become_node_evidence(project, node, name):
    state = _state(project, node)
    original = state.workspace_root / name
    rel = original.relative_to(project).as_posix()
    with pytest.raises(ProjectWorkspaceError, match="只读约束"):
        refuse_user_source_write(dispatch_promise(state, True), rel)
    declare_read_only(state)
    for path in (name, rel, "project/" + rel, str(original)):
        result = asyncio.run(execute("write_file", state, path=path, content="edited"))
        assert result["status"] == "error" and "只读约束" in result["error"], result
    assert original.read_text() == "original\n"
    assert not model_path_is_writable(state, original)

    report = state.workspace_root / "audit.md"
    assert requires_new_evidence(state, report)
    result = asyncio.run(execute("write_file", state, path="audit.md", content="findings"))
    assert result["status"] == "success", result
    with pytest.raises(ProjectWorkspaceError, match="只读约束"):
        resolve_tool_path(state, "audit.md", write=True)
    assert report.read_text() == "findings"
    end_read_only(state, reason="new_user_message")
    assert resolve_tool_path(state, name, write=True) == original


def test_external_mounts_and_workdirs_are_narrowed_and_probe_stays_ephemeral(project):
    state = _state(project)
    external = project.parent / "external"
    external.mkdir()
    state.sandbox_manifest = {"mounts": [{"mode": "rw", "path": str(external)}]}
    state.hook_state["_cli_workdir"] = str(external)
    assert model_path_is_writable(state, external)
    declare_read_only(state)
    scratch = run_scratch_directory(state)
    assert model_tool_roots(state)[0] == [scratch]
    assert resolve_tool_path(state, str(scratch / "draft"), write=True) == scratch / "draft"
    assert not model_path_is_writable(state, external)
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(state, str(external / "other.csv"), write=True)
    state.hook_state["_shell_probe_only"] = True
    wall = model_tool_wall(state)
    assert wall.ephemeral and not wall.writable_roots


def test_reopened_run_rebinds_protection_even_if_the_contract_is_damaged(project):
    state = _state(project)
    declare_read_only(state)
    contract = state.root / "side_effect_contract.json"
    assert str(project) not in contract.read_text()
    for broken in (False, True):
        if broken:
            contract.write_text("{")
        resumed = State.reopen("data", state.root.parent, state.run_id, project_worktree=project)
        assert promised_read_only(resumed) is not None
        with pytest.raises(ProjectWorkspaceError, match="只读约束"):
            resolve_tool_path(resumed, "raw.csv", write=True)
        assert model_tool_wall(resumed).writable_roots == [run_scratch_directory(state)]


def test_an_already_open_worker_observes_a_later_promise(project):
    state = _state(project)
    worker = State.reopen("data", state.root.parent, state.run_id, project_worktree=project)
    assert model_path_is_writable(worker, project / "data/raw.csv")
    declare_read_only(state)
    wall = asyncio.run(asyncio.to_thread(model_tool_wall, worker))
    assert wall.writable_roots == [run_scratch_directory(state)]


def test_an_original_appearing_after_resolution_is_never_truncated(project):
    from shared.tools.builtin import _write_file_content

    state = _state(project)
    declare_read_only(state)
    target = resolve_tool_path(state, "concurrent.csv", write=True)
    target.write_text("original")
    with pytest.raises(FileExistsError):
        _write_file_content(state, target, b"changed")
    assert target.read_text() == "original"


def test_handoff_tool_cannot_overwrite_an_existing_readme_under_read_only(project):
    state = _state(project)
    original = project / "data/README.md"
    original.write_text("study codebook")
    declare_read_only(state)
    result = asyncio.run(execute("write_node_readme", state, content="handoff"))
    assert result["status"] == "error", result
    assert original.read_text() == "study codebook"


def test_project_prefix_cannot_read_a_different_node_local_copy_if_original_missing(project):
    state = _state(project)
    other = state.workspace_root / "project/data/not-here.csv"
    other.parent.mkdir(parents=True)
    other.write_text("local")
    assert resolve_tool_path(state, "project/data/not-here.csv") == project / "data/not-here.csv"
    assert resolve_tool_path(state, "workspace/project/data/not-here.csv") == other


def test_text_edit_preserves_untouched_bytes_and_refuses_lossy_decoding(project):
    state = _state(project)
    file = project / "data/raw.csv"
    file.write_bytes(b"name,unit\r\nlength,km\r\n")
    changed = asyncio.run(execute("edit_file", state, path="raw.csv",
                                  old_string="length,km", new_string="length,m"))
    assert changed["status"] == "success", changed
    assert file.read_bytes() == b"name,unit\r\nlength,m\r\n"
    invalid = b"name,unit\r\n\xff,km\r\n"
    file.write_bytes(invalid)
    refused = asyncio.run(execute("edit_file", state, path="raw.csv", old_string="km", new_string="m"))
    assert refused["status"] == "error"
    assert file.read_bytes() == invalid


def test_writing_a_project_relative_read_cannot_silently_create_a_shadow(project):
    state = _state(project, "writing")
    assert resolve_tool_path(state, "data/raw.csv") == project / "data/raw.csv"
    with pytest.raises(ProjectWorkspaceError, match="project/data/raw.csv.*workspace/data/raw.csv"):
        resolve_tool_path(state, "data/raw.csv", write=True)
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(state, "project/data/raw.csv", write=True)
    local = resolve_tool_path(state, "workspace/data/raw.csv", write=True)
    assert local == project / "paper/data/raw.csv"
    local.parent.mkdir()
    local.write_text("local")
    assert resolve_tool_path(state, "data/raw.csv", write=True) == local
    assert resolve_tool_path(state, "data/raw.csv") == local
    assert resolve_tool_path(state, "project/data/raw.csv") == project / "data/raw.csv"
    assert resolve_tool_path(state, "data/new.csv", write=True) == local.parent / "new.csv"


@pytest.mark.parametrize("tool", ["run_bash", "execute_python"])
def test_real_command_reads_original_and_writes_only_private_scratch(project, monkeypatch, tool):
    native = "darwin" if sys.platform == "darwin" else "linux"
    if not (sys.platform == "darwin" or sys.platform.startswith("linux")):
        pytest.skip("requires a native sandbox")
    monkeypatch.setenv(isolation.EXECUTOR_ENV, native)
    isolation._reset_for_tests()
    try:
        backend = isolation.select_backend(native)
        if isolation.Invariant.WRITE_BOUNDARY not in backend.capabilities():
            pytest.skip("native write isolation unavailable")
        state = _state(project)
        declare_read_only(state)
        draft = run_scratch_directory(state) / "draft.csv"
        args = ({"cmd": f'cat raw.csv > "{draft}" && echo changed > raw.csv'}
                if tool == "run_bash" else
                {"code": f"from pathlib import Path\nPath({str(draft)!r}).write_text(Path('raw.csv').read_text())\n"
                         "Path('raw.csv').write_text('changed')"})
        result = asyncio.run(execute(tool, state, **args))
        assert (project / "data/raw.csv").read_text() == "original\n", result
        assert draft.is_file() and draft.read_text() == "original\n", result
    finally:
        isolation._reset_for_tests()
