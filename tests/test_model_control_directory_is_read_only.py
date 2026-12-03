"""The OS and file APIs share a positive model work scope, not filename rules."""
import json
import shlex
import sys
from pathlib import Path

import pytest

from core.bootstrap import bootstrap
from core.project_workspace import working_directory
from core.sandbox import model_path_is_writable, model_tool_roots, write_roots_for
from core.state import State
from core.tool_registry import execute
from tests.test_project_workspace import _worktree


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("tool", ["execute_python", "run_bash"])
@pytest.mark.asyncio
async def test_dynamic_control_paths_are_os_readonly_and_business_output_is_writable(tmp_path, bound, tool):
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs", project_worktree=_worktree(tmp_path) if bound else None)
    controls = [state.root / "approvals" / "original.json", state.root / "ledger" / "events.jsonl",
                state.root / "figure_preparations" / "binding.json"]
    for path in controls:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Original control bytes")
    code = f"""from pathlib import Path
import json
base = Path({str(state.root)!r})
parts = [('appro'+'vals', 'original.json'), ('led'+'ger', 'events.jsonl'), ('figure'+'_preparations', 'binding.json')]
denied = []
for directory, name in parts:
    try:
        (base / directory / name).write_text('forged')
    except PermissionError:
        denied.append(directory)
Path('business-output.json').write_text(json.dumps(denied))
print(len(denied))
"""
    arguments = {"code": code} if tool == "execute_python" else {"cmd": shlex.quote(sys.executable) + " -c " + shlex.quote(code)}
    result = await execute(tool, state, timeout=30, **arguments)
    assert result["status"] == "success", result
    assert len(json.loads((working_directory(state) / "business-output.json").read_text())) == 3
    assert all(path.read_text() == "Original control bytes" for path in controls)
    # Trusted host lifecycles keep their original write authority.
    assert state.root.resolve() in write_roots_for(state)


@pytest.mark.asyncio
async def test_model_file_apis_cannot_overwrite_controls_even_after_read(tmp_path):
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    for folder in ("approvals", "ledger", "figure_preparations"):
        target = state.root / folder / "existing.json"
        target.parent.mkdir()
        target.write_text("original")
        read = await execute("read_file", state, path=str(target))
        assert read["status"] == "success"
        for tool, args in (("write_file", {"content": "forged"}),
                           ("edit_file", {"old_string": "original", "new_string": "forged"})):
            result = await execute(tool, state, path=str(target), **args)
            assert result["status"] == "error", result
        assert target.read_text() == "original"
    target = working_directory(state) / "output.txt"
    target.write_text("before")
    assert str(target) not in state.files_read
    result = await execute("write_file", state, path="output.txt", content="after")
    assert result["status"] == "success" and target.read_text() == "after"


@pytest.mark.asyncio
async def test_bound_writing_project_paths_are_not_prefixed_twice(tmp_path):
    bootstrap()
    project = _worktree(tmp_path)
    state = State.new("writing", tmp_path / "runs", project_worktree=project)
    shadow = project / "paper" / "paper" / "sections" / "introduction.tex"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("A misplaced historical draft")
    for coordinate, filename in (("paper/sections/introduction.tex", "introduction.tex"),
                                 ("sections/methods.tex", "methods.tex"),
                                 ("workspace/sections/results.tex", "results.tex")):
        target = project / "paper" / "sections" / filename
        result = await execute("write_file", state, path=coordinate, content="New manuscript text")
        assert result["status"] == "success", result
        assert Path(result["path"]) == target
        read = await execute("read_file", state, path=coordinate)
        assert read["status"] == "success" and "New manuscript text" in read["content"], read
        edited = await execute("edit_file", state, path=coordinate,
                               old_string="New manuscript", new_string="Revised manuscript")
        assert edited["status"] == "success", edited
        assert target.read_text() == "Revised manuscript text"
    assert shadow.read_text() == "A misplaced historical draft"
    refused = await execute("write_file", state, path="project/experiments/result.txt", content="forged")
    assert refused["status"] == "error" and not (project / "experiments" / "result.txt").exists()


@pytest.mark.parametrize("parent", [False, True])
def test_degenerate_workspace_uses_a_work_child_instead_of_control_root(tmp_path, parent):
    state = State.new("postprocess", tmp_path / "runs")
    state.workspace_root = state.root.parent if parent else state.root
    assert working_directory(state) == state.root.resolve() / "work"
    assert model_path_is_writable(state, working_directory(state) / "result.txt")
    assert not model_path_is_writable(state, state.root / "approvals" / "receipt.json")


def test_a_model_work_symlink_cannot_be_reinterpreted_as_a_control_write_grant(tmp_path):
    state = State.new("postprocess", tmp_path / "runs")
    (state.root / "approvals").mkdir()
    (state.root / "scratch").symlink_to(state.root / "approvals", target_is_directory=True)
    with pytest.raises(Exception, match="symlink"):
        model_tool_roots(state)


@pytest.mark.asyncio
async def test_old_broad_manifest_keeps_external_resource_write_but_not_run_control(tmp_path):
    from core.sandbox import manifest_for
    bootstrap()
    state = State.new("postprocess", tmp_path / "runs")
    external = tmp_path / "explicit-rw-resource"
    external.mkdir()
    target = state.root / "approvals" / "old.json"
    target.parent.mkdir()
    target.write_text("original")
    manifest_for(state, writable_roots=[external, state.root], readonly_roots=[])
    code = ("from pathlib import Path\n"
            f"Path({str(external / 'output.txt')!r}).write_text('authorized')\n"
            "try:\n"
            f"    Path({str(target)!r}).write_text('forged')\n"
            "except PermissionError:\n    pass\n")
    result = await execute("execute_python", state, code=code, timeout=30)
    assert result["status"] == "success", result
    assert (external / "output.txt").read_text() == "authorized"
    assert target.read_text() == "original"


def test_trusted_scope_cannot_regrant_a_control_child(tmp_path):
    from shared.tools.library.python_exec import execution_scope
    state = State.new("postprocess", tmp_path / "runs")
    control = state.root / "approvals"
    control.mkdir()
    with pytest.raises(ValueError, match="cannot enlarge"):
        with execution_scope(state, writable_roots=[control]):
            pytest.fail("A trusted adapter regranted model access to control state")


def test_bound_writer_reserves_publications_before_first_render(tmp_path):
    from core.project_workspace import manuscript_publication_paths, resolve_tool_path, ProjectWorkspaceError

    state = State.new("writing", tmp_path / "runs", project_worktree=_worktree(tmp_path))
    archive, receipt = manuscript_publication_paths(state)
    assert archive.is_dir() and not receipt.exists()
    assert archive in model_tool_roots(state)[1]
    with pytest.raises(ProjectWorkspaceError, match="published manuscript"):
        resolve_tool_path(state, str(archive / "first.pdf"), write=True)
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(state, str(working_directory(state) / "unrelated.txt"),
                          write=True, publish_manuscript=True)
