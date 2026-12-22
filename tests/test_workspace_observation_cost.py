"""A command's workspace observer must not consume other nodes' data."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from core import project_workspace as workspace, tool_registry
from core.state import State
from tests.test_project_workspace import _worktree


def _project(tmp_path, node="_orchestrator"):
    root = _worktree(tmp_path)
    state = State.new(node, tmp_path / "runtime", project_id="p", project_worktree=root)
    return state, root


@pytest.mark.asyncio
@pytest.mark.parametrize("node", ["_orchestrator", "analysis"])
async def test_real_dispatch_never_opens_unrelated_outputs(tmp_path, monkeypatch, node):
    state, root = _project(tmp_path, node)
    other = root / "experiments"
    files = [other / name for name in ("measurements.csv", "sample.bin", "checkpoint.npz")]
    for path, size in zip(files, (600, 200000, 12000000)):
        with path.open("wb") as stream:
            stream.truncate(size)
    original = Path.open
    opened = []

    def track(path, *args, **kwargs):
        if path in files:
            opened.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track)
    for _ in range(2):
        result = await tool_registry.execute("read_file", state, path=str(root / "plan/README.md"))
        assert result["status"] == "success", result
        assert "workspace_witness" not in result and "workspace_scope_warning" not in result
    assert not opened


@pytest.mark.asyncio
async def test_nested_and_overlapping_reads_keep_their_own_before_state(tmp_path, monkeypatch):
    state, root = _project(tmp_path)
    path = root / "experiments/reading.txt"
    path.write_text("first")
    started = asyncio.Event()
    release = asyncio.Event()

    async def dispatch(tool_name, state, **args):
        if args["task"] == "first":
            started.set()
            await release.wait()
        if args["task"] == "outer":
            inner = await tool_registry.execute("read_file", state, task="inner")
            assert "workspace_witness" not in inner
        return {"status": "success"}

    monkeypatch.setattr(tool_registry, "_execute_dispatch", dispatch)
    first = asyncio.create_task(tool_registry.execute("read_file", state, task="first"))
    await asyncio.wait_for(started.wait(), timeout=3)
    path.write_text("later")
    later = await tool_registry.execute("read_file", state, task="second")
    release.set()
    result = await first
    assert "out_of_scope_paths" not in later
    assert result.get("out_of_scope_paths") == ["experiments/reading.txt"], result
    assert "workspace_witness" not in result
    outer = await tool_registry.execute("read_file", state, task="outer")
    assert "workspace_witness" not in outer and "out_of_scope_paths" not in outer


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["overwrite", "replace", "remove", "restore"])
async def test_dirty_output_edits_are_witnessed_even_without_a_size_or_mtime_delta(tmp_path, monkeypatch, change):
    state, root = _project(tmp_path)
    path = root / "experiments/upstream.bin"
    if change == "restore":
        path = root / "experiments/README.md"
        clean = path.read_bytes()
    with path.open("wb") as stream:
        stream.truncate(8000000)
    earlier = path.stat()

    async def dispatch(tool_name, state, **args):
        if change == "remove":
            path.unlink()
        elif change == "restore":
            path.write_bytes(clean)
        else:
            target = path.with_suffix(".tmp") if change == "replace" else path
            with target.open("wb" if change == "replace" else "r+b") as stream:
                stream.seek(earlier.st_size - 1)
                stream.write(b"x")
            os.utime(target, ns=(earlier.st_atime_ns, earlier.st_mtime_ns))
            if target != path:
                target.replace(path)
        return {"status": "success"}

    monkeypatch.setattr(tool_registry, "_execute_dispatch", dispatch)
    result = await tool_registry.execute("write_file", state, path="notes/output")
    assert result.get("out_of_scope_paths") == [path.relative_to(root).as_posix()], result
    assert path.exists() == (change != "remove")


@pytest.mark.asyncio
async def test_inner_dispatch_cannot_consume_parent_delegation_or_leak_on_cancel(tmp_path, monkeypatch):
    state, root = _project(tmp_path)

    async def dispatch(tool_name, state, **args):
        if tool_name == "run_node":
            workspace.note_delegated_workspace(state, "experiment")
            if args.get("cancel"):
                raise asyncio.CancelledError
            await tool_registry.execute("read_file", state)
        if tool_name != "read_file":
            (root / "experiments" / args["file"]).write_text("observed\n")
        return {"status": "success"}

    monkeypatch.setattr(tool_registry, "_execute_dispatch", dispatch)
    delegated = await tool_registry.execute("run_node", state, file="child.txt")
    assert "out_of_scope_paths" not in delegated, delegated
    with pytest.raises(asyncio.CancelledError):
        await tool_registry.execute("run_node", state, cancel=True)
    other = await tool_registry.execute("write_file", state, file="unexpected.txt")
    assert other.get("out_of_scope_paths") == ["experiments/unexpected.txt"]


def test_root_delivery_is_verified_against_bytes_at_checkpoint(tmp_path):
    state, root = _project(tmp_path)
    path = root / "result.md"
    before = workspace.capture_before_tool(state)
    path.write_bytes(b"original")
    workspace.record_root_delivery(state, path, b"original")
    assert workspace.enforce_after_tool(state, "write_file", before) is None
    assert "result.md" in workspace.workspace_snapshot(state)["paths"]

    # Even if a change was never observed by a tool, its bytes must match at publication.
    stamp = path.stat()
    path.write_bytes(b"modified")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert workspace.workspace_snapshot(state) is None


def test_a_coarse_file_clock_is_only_waited_on_for_a_collision(tmp_path, monkeypatch):
    from types import SimpleNamespace

    ticks = iter([11, 11, 12, 12])
    waits = []
    clock = SimpleNamespace(
        fstat=lambda fd: SimpleNamespace(st_ctime_ns=next(ticks)),
        utime=lambda fd: None,
    )
    monkeypatch.setattr(workspace, "os", clock)
    monkeypatch.setattr(workspace, "time", SimpleNamespace(sleep=waits.append))
    entries = {"existing": (11,), "removed": ()}
    workspace._separate_timestamp_tick(tmp_path, entries)
    assert len(waits) == 2
    waits.clear()
    workspace._separate_timestamp_tick(tmp_path, entries)
    assert not waits
    assert not list(tmp_path.iterdir())
