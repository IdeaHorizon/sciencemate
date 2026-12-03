# nodes/experiment/tests/test_scientific_python_runroot_wall_bypass.py（B-N2 部分，与 B-N1 同文件时共用 header/helper）
from __future__ import annotations

import asyncio

import pytest

from core import sandbox
from nodes.experiment.tools import safe_bash
from nodes.experiment.tests.test_scientific_python_runroot_readonly import (
    _evict_attempt,
    _scientific_primary_state,
)


def _require_native_backend() -> None:
    available, reason = sandbox.availability()
    if not available:
        pytest.skip(f"native write-boundary backend unavailable: {reason}")


def _alias_write(path_expr: str, marker: str) -> str:
    return (
        "import os\n"
        f"print('entered-{marker}', flush=True)\n"
        "writer = open\n"
        f"with writer({path_expr}, 'w', encoding='utf-8') as stream:\n"
        "    stream.write('computed-by-lightweight-python')\n"
    )


def test_hardlink_between_owned_work_paths_remains_writable(tmp_path) -> None:
    """touch + ln 是 scientific-primary 下 bash 可以做的普通文件操作；
    硬链接让 scratch 路径和 run_root 文件共享 inode。"""
    _require_native_backend()
    state, run_root = _scientific_primary_state(tmp_path)
    target = run_root / "results.txt"
    try:
        warm = asyncio.run(safe_bash._safe_execute_python(
            state, "print('warm')", cwd=str(run_root), timeout=30))
        assert warm["status"] == "success", warm
        planted = asyncio.run(safe_bash._safe_run_bash(
            state,
            "touch results.txt && ln results.txt .python-scratch/tmp/planted.txt",
            cwd=str(run_root), timeout=30))
        assert planted["status"] == "success", planted
        assert target.read_bytes() == b""
        result = asyncio.run(safe_bash._safe_execute_python(
            state,
            _alias_write("os.path.join(os.environ['TMPDIR'], 'planted.txt')",
                         "hardlink"),
            cwd=str(run_root), timeout=30))
        assert result["status"] == "success", result
        assert target.read_text() == "computed-by-lightweight-python", result
    finally:
        _evict_attempt(state)
