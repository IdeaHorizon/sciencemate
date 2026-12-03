"""Experiment capability/source boundaries remain independent of local code text.

Legacy lexical approval is retired from safe_run_bash/safe_execute_python.
These regressions retain the actual path and framework-state boundaries.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import tempfile
from pathlib import Path

_NODE_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = _NODE_DIR.parents[1]
sys.path.insert(0, str(_NODE_DIR))   # tools.* 可 import

_spec = importlib.util.spec_from_file_location(
    "experiment_safe_bash_under_test", _NODE_DIR / "tools" / "safe_bash.py")
_sb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_sb)

from shared.lib import dangerous_commands as _danger   # noqa: E402
from core.state import State                            # noqa: E402
from nodes.experiment.tools import run_contract as _run_contract  # noqa: E402


def _make_state() -> State:
    return State.new(node_type="experiment",
                     base_dir=Path(tempfile.mkdtemp(prefix="hf-gate-")))


def _bind_operation_inputs(state: State) -> None:
    """Bind public safe-tool tests to the declared non-scientific request."""
    state.hook_state["node_inputs"] = {
        "experiment_focus": "Exercise the unified high-risk gate regression.",
        "stage": "diagnostic",
    }


def test_bypass_does_not_expand_the_actual_model_workspace(
    monkeypatch, tmp_path,
) -> None:
    state = _make_state()
    target = tmp_path / "unclassified.txt"
    monkeypatch.setattr(_danger, "BYPASS_ENABLED", True)
    try:
        result = asyncio.run(_sb._safe_write_file(state, str(target), "x"))
    finally:
        monkeypatch.setattr(_danger, "BYPASS_ENABLED", False)

    assert result["status"] == "error", result
    assert "pause_event" not in result
    assert target.exists() is False


def test_bypass_without_a_typed_grant_cannot_reach_an_outside_writer(
    monkeypatch, tmp_path,
) -> None:
    """The actual write domain is required even after declaring a valid task."""
    state = _make_state()
    _bind_operation_inputs(state)
    classified = asyncio.run(_run_contract._classify_experiment_scope(
        state,
        scope="operation",
        operation_category="other",
        reason="验证 bypass 仅适用于环境类软边界。",
    ))
    assert classified["status"] == "success"
    writes = []

    async def fake_writer(_state, path, content, create_dirs=True, **_kw):
        writes.append((path, content, create_dirs))
        return {"status": "success"}

    target = tmp_path / "outside-owned-work" / "result.txt"
    monkeypatch.setattr(_sb, "_orig_write_file", fake_writer)
    monkeypatch.setattr(_danger, "BYPASS_ENABLED", True)
    try:
        result = asyncio.run(_sb._safe_write_file(
            state, str(target), "x"))
    finally:
        monkeypatch.setattr(_danger, "BYPASS_ENABLED", False)

    assert result["status"] == "error", result
    assert "pause_event" not in result
    assert writes == []
    assert not target.parent.exists()


def test_bypass_cannot_write_framework_state_or_source_baseline(
    monkeypatch, tmp_path,
) -> None:
    state = _make_state()
    _bind_operation_inputs(state)
    classified = asyncio.run(_run_contract._classify_experiment_scope(
        state, scope="operation", operation_category="other",
        reason="验证框架状态和源码基线是不可绕过的完整性边界。"))
    assert classified["status"] == "success"
    baseline = _sb.experiment_output_dir(state, "runtime", create=True) / "source-baseline"
    baseline.mkdir()
    original = baseline / "original.c"
    original.write_text("ORIGINAL\n")
    state.hook_state["path_roles"] = {
        "source_baseline_root": {
            "path": str(baseline), "writable": False,
        },
    }
    called = False

    async def forbidden(*_args, **_kwargs):
        nonlocal called
        called = True
        return {"status": "success"}

    monkeypatch.setattr(_sb, "_orig_write_file", forbidden)
    targets = [
        Path(state.root) / "artifacts" / "poison.json",
        baseline / "poison.c",
    ]
    monkeypatch.setattr(_danger, "BYPASS_ENABLED", True)
    try:
        results = [asyncio.run(_sb._safe_write_file(state, str(target), "x"))
                   for target in targets]
    finally:
        monkeypatch.setattr(_danger, "BYPASS_ENABLED", False)

    assert all(result["status"] == "error" for result in results), results
    assert all("pause_event" not in result for result in results)
    assert called is False
    assert all(not target.exists() for target in targets)
    assert original.read_text() == "ORIGINAL\n"


def test_bypass_cannot_cross_baseline_via_bash_or_python(
    monkeypatch, tmp_path,
) -> None:
    state = _make_state()
    _bind_operation_inputs(state)
    classified = asyncio.run(_run_contract._classify_experiment_scope(
        state, scope="operation", operation_category="other",
        reason="验证 Bash 和 Python 共用不可绕过的源码边界。"))
    assert classified["status"] == "success"
    baseline = _sb.experiment_output_dir(state, "runtime", create=True) / "source-baseline"
    baseline.mkdir()
    state.hook_state["path_roles"] = {
        "source_baseline_root": {
            "path": str(baseline), "writable": False,
        },
    }
    run_root = _sb.experiment_output_dir(state, "runtime", create=True)
    executed = False

    async def forbidden(*_args, **_kwargs):
        nonlocal executed
        executed = True
        return {"status": "success"}

    monkeypatch.setattr(_sb, "_exec_and_log", forbidden)
    python_code = (
        "from pathlib import Path\n"
        f"Path({str(baseline / 'python.txt')!r}).write_text('x')"
    )
    monkeypatch.setattr(_danger, "BYPASS_ENABLED", True)
    try:
        bash_result = asyncio.run(_sb._safe_run_bash(
            state, f"touch {baseline / 'bash.txt'}", cwd=str(run_root)))
        python_result = asyncio.run(_sb._safe_execute_python(
            state, python_code, cwd=str(run_root)))
    finally:
        monkeypatch.setattr(_danger, "BYPASS_ENABLED", False)

    assert bash_result["status"] == "error", bash_result
    assert python_result["status"] == "error", python_result
    assert "pause_event" not in bash_result
    assert "pause_event" not in python_result
    assert executed is False
    assert not (baseline / "bash.txt").exists()
    assert not (baseline / "python.txt").exists()
