"""交付写权（harness.deliverable_writes，2026-08-31）。

背景：orchestrator 此前没有任何写文件工具，"用户要一份 md"也只能起完整
producing 节点——实测一次 9 文件的文献梳理走了 26 分钟 / 82 次工具调用，
产物还落在 literature/artifacts/*.json 里而不是用户点名的文件。

放开的只是**无主之地**（项目根的普通文件）。三道闸并立，每道各测：
  1. producing 节点的目录 / MEMORY.md —— 写边界照旧拦，报错指路属主
  2. artifacts/ / project.yaml 等框架状态 —— _PROTECTED_SIG 硬拒
     （与 shell/python 同一份签名：同一条不变量的第三条到达路径）
  3. 其余 .research/* —— 框架状态，交付写权不涉足

全部用例走真入口 execute()——判据不落在"函数返回什么"，落在"盘上有没有那个
文件"（教训：断言只落 verdict 上分不清走的是哪条路）。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

import shared.tools.builtin  # noqa: F401  # register shared filesystem tools
from core.state import State
from core.tool_registry import execute
from shared.lib import dangerous_commands as dc


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   capture_output=True, text=True)


def _worktree(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test Platform")
    _git(root, "config", "user.email", "platform@example.test")
    (root / "project.yaml").write_text("schema_version: 2\nname: Test\n", encoding="utf-8")
    (root / "MEMORY.md").write_text("# memory\n", encoding="utf-8")
    for directory in ("literature", "hypothesis", "data", "experiment", "postprocess", "writing"):
        (root / directory).mkdir()
        (root / directory / "README.md").write_text(f"# {directory}\n", encoding="utf-8")
    _git(root, "add", "--all")
    _git(root, "commit", "-m", "Initialize Project")
    return root


def _orchestrator(tmp_path: Path, *, flag: bool = True) -> tuple[State, Path]:
    project = _worktree(tmp_path)
    state = State.new(
        "_orchestrator",
        tmp_path / "runtime",
        project_id="project-1",
        project_worktree=project,
    )
    state.hook_state["_deliverable_writes"] = flag
    return state, project


# ── 放行：无主之地 ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_user_named_deliverable_at_project_root(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    out = await execute("write_file", state,
                        path="project/LITERATURE_REVIEW.md", content="# 综述\n")
    assert out["status"] == "success", out
    assert (project / "LITERATURE_REVIEW.md").read_text() == "# 综述\n"


@pytest.mark.asyncio
async def test_edit_follows_the_same_scope(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    await execute("write_file", state,
                  path="project/NOTES.md", content="draft one\n")
    out = await execute("edit_file", state, path="project/NOTES.md",
                        old_string="one", new_string="two")
    assert out["status"] == "success", out
    assert (project / "NOTES.md").read_text() == "draft two\n"


@pytest.mark.asyncio
async def test_root_changes_are_reported_and_checkpointed_without_picking_up_unrelated_edits(tmp_path: Path) -> None:
    from core.project_workspace import request_completion_checkpoint

    state, project = _orchestrator(tmp_path)
    (project / "other.md").write_text("existing user work")
    for name in ("handoff [T2].md", "summary.md"):
        out = await execute("write_file", state, path="project/" + name, content="result")
        assert out["status"] == "success" and "workspace_scope_warning" not in out, out
    (project / "summary.md").write_text("newer edit by someone else")
    snapshot = request_completion_checkpoint(state, "completed")
    assert snapshot["paths"] == ["handoff [T2].md"]
    event = json.loads(state.transcript_path.read_text().splitlines()[-1])
    assert event["root_file_hashes"] == {"handoff [T2].md": hashlib.sha256(b"result").hexdigest()}


@pytest.mark.asyncio
async def test_absolute_delivery_path_and_read_only_request(tmp_path: Path) -> None:
    from core.side_effect_contract import declare_read_only

    state, project = _orchestrator(tmp_path)
    target = project / "handoff.md"
    assert (await execute("write_file", state, path=str(target), content="draft"))["status"] == "success"
    declare_read_only(state, "只读")
    result = await execute("edit_file", state, path=str(target), old_string="draft", new_string="final")
    assert result["status"] == "error"
    assert target.read_text() == "draft"


@pytest.mark.asyncio
async def test_explicit_read_only_resource_at_root_remains_read_only(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    target = project / "raw.csv"
    target.write_text("source")
    state.sandbox_manifest = {"mounts": [{"mode": "ro", "path": str(target)}]}
    result = await execute("edit_file", state, path="project/raw.csv", old_string="source", new_string="copy")
    assert result["status"] == "error"
    assert target.read_text() == "source"


@pytest.mark.asyncio
async def test_project_controls_and_source_directories_are_preserved(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    for name in ("PROJECT.YAML", "Profile.md", ".gitignore", "credential.key",
                 "sources/raw.csv", "artifacts", "project/source/../../outside", "records.jsonl"):
        target = project / name
        original = target.read_bytes() if target.is_file() else None
        result = await execute("write_file", state, path="project/" + name, content="changed")
        assert result["status"] == "error", name
        assert (target.read_bytes() if target.is_file() else None) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "notes-symlink"])
async def test_root_delivery_only_replaces_ordinary_files(tmp_path: Path, kind: str) -> None:
    state, project = _orchestrator(tmp_path)
    original = project / ("notes" if kind == "notes-symlink" else "sources") / "raw.csv"
    original.parent.mkdir(exist_ok=True)
    original.write_text("original")
    alias = project / "handoff.csv"
    if kind == "hardlink":
        os.link(original, alias)
    else:
        try:
            alias.symlink_to(original)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable on this volume: {exc}")
    for tool, args in [("write_file", {"content": "changed"}),
                       ("edit_file", {"old_string": "original", "new_string": "changed"})]:
        result = await execute(tool, state, path="project/handoff.csv", **args)
        assert result["status"] == "error", result
    assert original.read_text() == alias.read_text() == "original"


def test_root_grant_is_specific_to_orchestrator_file_tools(tmp_path: Path) -> None:
    from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
    from core.sandbox import model_path_is_writable

    state, project = _orchestrator(tmp_path)
    target = project / "handoff.md"
    assert not model_path_is_writable(state, target)
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(state, str(target), write=True)
    writer = State.new("writing", tmp_path / "runtime", project_id="project-1", project_worktree=project)
    writer.hook_state["_deliverable_writes"] = True
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(writer, str(target), write=True, root_file=True)


# ── 第 1 道：属主地盘照旧拦，报错指路 ──────────────────────────────────────

@pytest.mark.asyncio
async def test_producing_node_scope_still_owned(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    out = await execute("write_file", state,
                        path="project/literature/notes.md", content="x\n")
    assert out["status"] == "error"
    assert "literature" in out["error"] and "notes" in out["error"]
    assert not (project / "literature/notes.md").exists()


@pytest.mark.asyncio
async def test_memory_still_owned_by_curator(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    out = await execute("write_file", state,
                        path="project/MEMORY.md", content="scribble\n")
    assert out["status"] == "error"
    assert (project / "MEMORY.md").read_text() == "# memory\n"


# ── 第 2 道：框架状态签名（与 shell/python 同一份）────────────────────────

@pytest.mark.asyncio
async def test_artifact_namespace_hard_denied(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    out = await execute("write_file", state,
                        path="project/artifacts/survey__x.json", content="{}")
    assert out["status"] == "error"
    assert "save_artifact" in out["error"]
    assert not (project / "artifacts").exists()


@pytest.mark.asyncio
async def test_project_yaml_hard_denied(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    out = await execute("write_file", state,
                        path="project/project.yaml", content="name: Hijacked\n")
    assert out["status"] == "error"
    assert "name: Test" in (project / "project.yaml").read_text()


# ── 第 3 道：其余 .research/* 是框架状态 ──────────────────────────────────

@pytest.mark.asyncio
async def test_research_state_outside_own_scope_denied(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path)
    out = await execute("write_file", state,
                        path="project/.research/releases/x.md", content="x\n")
    assert out["status"] == "error"
    assert not (project / ".research/releases/x.md").exists()


# ── flag 关掉 = 今日行为一字不变 ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_without_flag_root_write_still_denied(tmp_path: Path) -> None:
    state, project = _orchestrator(tmp_path, flag=False)
    out = await execute("write_file", state,
                        path="project/LITERATURE_REVIEW.md", content="# 综述\n")
    assert out["status"] == "error"
    assert not (project / "LITERATURE_REVIEW.md").exists()


@pytest.mark.asyncio
async def test_producing_node_behaviour_unchanged(tmp_path: Path) -> None:
    """literature（无 flag）写自己作用域照旧成功——收缩要有边界。"""
    project = _worktree(tmp_path)
    state = State.new("literature", tmp_path / "runtime",
                      project_id="project-1", project_worktree=project)
    out = await execute("write_file", state, path="notes.md", content="ok\n")
    assert out["status"] == "success", out
    assert (project / "literature/notes.md").read_text() == "ok\n"


# ── 契约：orchestrator 的 harness 真的声明了这套 ──────────────────────────

def test_orchestrator_harness_declares_the_capability() -> None:
    """文案许诺的能力接口得给得出：flag 与工具必须同时在场——
    只给 flag 不给工具（或反过来）都是那种"广告与默认不一致"的断线。"""
    from core.loader import load_harness

    harness = load_harness("_orchestrator")
    assert harness.deliverable_writes is True
    assert "write_file" in harness.tools
    assert "edit_file" in harness.tools


def test_protected_path_matcher_shares_the_signature() -> None:
    assert dc.match_protected_file_path("artifacts/x.json")
    assert dc.match_protected_file_path("literature/artifacts/x.json")
    assert dc.match_protected_file_path("project.yaml")
    assert dc.match_protected_file_path("kb_claims.jsonl")
    assert dc.match_protected_file_path("LITERATURE_REVIEW.md") is None
    assert dc.match_protected_file_path("docs/summary_of_findings.md") is None


@pytest.mark.asyncio
async def test_missing_output_preserves_command_diagnostics_and_publishes_nothing(tmp_path):
    state, root = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    result = await execute(
        "run_bash", state,
        cmd="echo partial > first.txt; echo 'analysis failed' >&2; echo 'cleanup complete'",
        workspace={"outputs": ["first.txt", "second.txt"]},
    )
    assert result["status"] == "error" and "second.txt" in result["error"]
    assert result["published"] == [] and not (root / "first.txt").exists()
    assert result["returncode"] == 0
    assert "analysis failed" in result["stderr_tail"]
    assert "cleanup complete" in result["stdout_tail"]


@pytest.mark.asyncio
async def test_clean_reproduction_cannot_pass_with_an_existing_result(tmp_path):
    state, project = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    entry = project / "reproduce.sh"
    old_output = project / "estimate.txt"
    old_output.write_text("previous result")
    entry.write_text("exit 0\n")
    command = (
        'test ! -e estimate.txt && build=$(mktemp -d "$TMPDIR/rebuild.XXXXXX") && '
        'cp reproduce.sh "$build/" && cd "$build" && sh reproduce.sh && '
        'test -s estimate.txt && cat estimate.txt'
    )
    inputs = {"inputs": ["reproduce.sh"]}

    failed = await execute("run_bash", state, cmd=command, workspace=inputs)
    assert failed["status"] == "error" and failed["returncode"] == 1
    assert failed["published"] == []

    entry.write_text("echo regenerated > estimate.txt\n")
    verified = await execute("run_bash", state, cmd=command, workspace=inputs)
    assert verified["status"] == "success", (verified.get("stderr_tail") or verified.get("error") or str(verified))
    assert verified["published"] == []
    assert "regenerated" in verified["stdout_tail"]
    assert old_output.read_text() == "previous result"


@pytest.mark.asyncio
async def test_staged_shell_checks_and_publishes_only_selected_files(tmp_path):
    import hashlib
    from core.project_workspace import request_completion_checkpoint
    from core.workspace_files import recover

    state, root = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    (root / "src").mkdir()
    (root / "src/offset.py").write_text("OFFSET = 2\n")
    command = "sed 's/= 2/= 3/' src/offset.py > corrected && cp corrected src/offset.py && " \
              "python3 -c 'from src.offset import OFFSET; assert OFFSET == 3' && " \
              "mkdir -p out && cp src/offset.py out/value.txt"
    result = await execute("run_bash", state, cmd=command,
                           workspace={"inputs": ["src/offset.py"], "outputs": ["src/offset.py", "out/value.txt"]})
    assert result["status"] == "success", result
    assert sorted(result["published"]) == ["out/value.txt", "src/offset.py"]
    assert (root / "src/offset.py").read_text() == (root / "out/value.txt").read_text() == "OFFSET = 3\n"
    assert not (root / "corrected").exists()
    state.hook_state.pop("_project_root_deliveries")
    recover(state)
    assert state.hook_state["_project_root_deliveries"]["out/value.txt"] == hashlib.sha256(b"OFFSET = 3\n").hexdigest()
    assert set(request_completion_checkpoint(state, "completed")["paths"]) == {"src/offset.py", "out/value.txt"}


@pytest.mark.asyncio
async def test_staged_inputs_and_failed_commands_leave_originals_intact(tmp_path):
    from core.side_effect_contract import declare_read_only
    state, root = _orchestrator(tmp_path)
    state.hook_state["_shell_probe_only"] = True
    (root / "sources").mkdir()
    original = root / "sources/data.csv"
    original.write_text("x\n2\n")
    result = await execute("run_bash", state, cmd="mkdir -p out && cp sources/data.csv out/clean.csv && exit 2",
                           workspace={"inputs": ["sources/data.csv"], "outputs": ["out/clean.csv"]})
    assert result["status"] == "error" and not (root / "out").exists()
    assert original.read_text() == "x\n2\n"
    declare_read_only(state, "read only")
    result = await execute("run_bash", state, cmd="touch result", workspace={"outputs": ["result"]})
    assert result["status"] == "error" and not (root / "result").exists()


@pytest.mark.asyncio
async def test_staged_publication_rolls_back_and_preserves_parallel_edits(tmp_path, monkeypatch):
    from core import workspace_files as files
    state, root = _orchestrator(tmp_path)
    (root / "existing").write_bytes(b"old")
    async def generate(stage, readonly):
        (stage / "existing").write_bytes(b"new")
        (stage / "nested/new").write_bytes(b"second")
        return {"status": "success"}
    actual = files._replace
    def disk_full(target, *args):
        if target.name == "new":
            raise OSError("disk full")
        actual(target, *args)
    monkeypatch.setattr(files, "_replace", disk_full)
    with pytest.raises(OSError, match="disk full"):
        await files.execute(state, {"outputs": ["existing", "nested/new"]}, generate)
    assert (root / "existing").read_bytes() == b"old"
    assert not (root / "nested").exists()
    async def concurrent(stage, readonly):
        result = await generate(stage, readonly)
        (root / "existing").write_bytes(b"human edit")
        return result
    with pytest.raises(files.ProjectWorkspaceError, match="conflict"):
        await files.execute(state, {"outputs": ["existing", "nested/new"]}, concurrent)
    assert (root / "existing").read_bytes() == b"human edit"
    assert not (root / "nested").exists()


@pytest.mark.parametrize("name", ["paper/manuscript.tex", "plan/frozen.csv", "sources/input.csv",
                                  "access/nodes.yaml", ".research/config", "runs/other/answer", ".git/config"])
def test_ordinary_output_keeps_project_ownership(tmp_path, name):
    from core.project_workspace import ordinary_workspace_file
    assert not ordinary_workspace_file(tmp_path, tmp_path / name)


@pytest.mark.parametrize("after_commit", [False, True])
def test_process_exit_during_publication_recovers_on_project_reopen(tmp_path, after_commit):
    import subprocess
    import sys
    from core.workspace_files import recover
    state, root = _orchestrator(tmp_path)
    (root / "existing.txt").write_bytes(b"original")
    program = """
import asyncio, os, sys
from pathlib import Path
from types import SimpleNamespace
from core import workspace_files as files
root = Path(sys.argv[1])
state = SimpleNamespace(project_worktree=root, root=Path(sys.argv[2]), node_type="_orchestrator",
    project_id=sys.argv[3], run_id=sys.argv[4], hook_state={"_deliverable_writes": True})
async def command(stage, _):
    (stage / "existing.txt").write_bytes(b"edited")
    (stage / "nested/new.txt").write_bytes(b"new")
    return {"status": "success"}
actual_replace = files._replace
actual_store = files._store
def interrupt_replace(*args):
    actual_replace(*args)
    os._exit(72)
def interrupt_store(path, value):
    actual_store(path, value)
    if value.get("phase") == "committed":
        os._exit(72)
if sys.argv[5] == "True":
    files._store = interrupt_store
else:
    files._replace = interrupt_replace
asyncio.run(files.execute(state, {"inputs":["existing.txt"], "outputs":["existing.txt","nested/new.txt"]}, command))
"""
    result = subprocess.run([sys.executable, "-c", program, str(root), str(state.root),
                             state.project_id, state.run_id, str(after_commit)], check=False)
    assert result.returncode == 72
    assert (root / "existing.txt").read_bytes() == b"edited"
    recover(state)
    recover(state)
    if after_commit:
        assert (root / "nested/new.txt").read_bytes() == b"new"
        assert set(state.hook_state["_project_root_deliveries"]) == {"existing.txt", "nested/new.txt"}
    else:
        assert (root / "existing.txt").read_bytes() == b"original"
        assert not (root / "nested").exists()
        assert not state.hook_state.get("_project_root_deliveries")


@pytest.mark.asyncio
async def test_workspace_subsequent_shell_command_keeps_explicit_readonly_mount(tmp_path):
    from core.workspace_files import execute as staged, ProjectWorkspaceError
    from core.sandbox import manifest_for
    state, root = _orchestrator(tmp_path)
    target = root / "selected.txt"
    target.write_text("immutable")
    manifest_for(state, writable_roots=[state.root], readonly_roots=[root, target])
    async def unused(*_):
        pytest.fail("An invalid output must be rejected before executing")
    with pytest.raises(ProjectWorkspaceError, match="grant"):
        await staged(state, {"outputs": ["selected.txt"]}, unused)
    assert target.read_text() == "immutable"

def test_bound_coordinator_sees_the_workspace_it_actually_uses(tmp_path):
    from core.context_engine import _workspace_and_provenance_section
    from core.execution_context_facts import render_section
    state, project = _orchestrator(tmp_path)
    panel = _workspace_and_provenance_section(state)
    assert str(project.resolve()) in panel and "workspace.outputs" in panel
    assert "scratch" in panel and "隔离副本的项目根" in panel
    assert "其余目录可读不可写" not in render_section()
    assert "只有" not in panel and "README" not in panel
