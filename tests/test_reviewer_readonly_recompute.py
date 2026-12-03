"""The reviewer can recompute existing evidence inside a real read-only wall.

No model calls or production actions. Native executions use test-owned Project
files; hosts without an enforceable write boundary explicitly skip them.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from core import isolation, tool_errors
from core.bootstrap import bootstrap
from core.isolation import Invariant, IsolationContractError, select_backend
from core.loader import load_harness
from core.sandbox import model_tool_wall
from core.state import State
from core.tool_registry import execute as execute_tool, list_tools_for_node
from tests.test_project_workspace import _worktree


bootstrap()
NATIVE = "darwin" if sys.platform == "darwin" else "linux"


def _backend_ready() -> bool:
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return False
    try:
        return Invariant.WRITE_BOUNDARY in select_backend(NATIVE).capabilities()
    except IsolationContractError:
        return False


live = pytest.mark.skipif(
    not _backend_ready(),
    reason=f"native backend {NATIVE} cannot enforce the write boundary on this host",
)


@pytest.fixture(autouse=True)
def _native_backend(monkeypatch):
    monkeypatch.setenv(isolation.EXECUTOR_ENV, NATIVE)
    isolation._reset_for_tests()
    yield
    isolation._reset_for_tests()


@pytest.fixture
def reviewer(tmp_path: Path) -> State:
    project = _worktree(tmp_path)
    (project / "reviews").mkdir()
    (project / "data" / "latency.csv").write_text(
        "replicate,latency_ms\nA,2\nB,4\nC,6\nD,8\n", encoding="utf-8")
    (project / "paper" / "main.tex").write_text(
        "\\section{Results}\nMean latency: 7.25 ms.\n", encoding="utf-8")
    (project / "reviews" / "existing_review.json").write_text(
        '{"observation":"original review remains intact"}\n', encoding="utf-8")
    state = State.new("_reviewer", tmp_path / "runs", project_id="reviewer-recompute-test",
                      project_worktree=project)
    # The normal run loop sets this from the loaded harness before tool dispatch.
    harness = load_harness("_reviewer")
    assert harness.shell_probe_only is True
    state.hook_state["_shell_probe_only"] = bool(harness.shell_probe_only)
    return state


def _python(state: State, code: str, **kwargs) -> dict:
    return asyncio.run(execute_tool("execute_python", state, code=code, timeout=60, **kwargs))


def _scientific_files(state: State) -> dict[Path, bytes]:
    root = state.project_worktree
    return {path: path.read_bytes() for path in (
        root / "data" / "latency.csv", root / "paper" / "main.tex",
        root / "reviews" / "existing_review.json")}


def _assert_unchanged(before: dict[Path, bytes]) -> None:
    assert {path: path.read_bytes() for path in before} == before


def _assert_write_refused(result: dict) -> None:
    assert result["status"] == "error", result
    assert result["error_code"] == tool_errors.REJECTED, result
    assert result["returncode"] != 0, result
    assert result.get("read_only_shell") is True, result
    assert result.get("write_boundary") == "none", result


def test_reviewer_python_is_available_with_an_empty_persistent_write_boundary(reviewer):
    harness = load_harness("_reviewer")
    available = {tool.name for tool in list_tools_for_node("_reviewer", harness.tools, state=reviewer)}
    assert "execute_python" in available
    wall = model_tool_wall(reviewer)
    assert wall.ephemeral is True and wall.writable_roots == []
    assert reviewer.project_worktree.resolve() in wall.readonly_roots


@live
def test_reviewer_recomputes_csv_and_detects_the_manuscripts_numeric_discrepancy(reviewer):
    before = _scientific_files(reviewer)
    root = reviewer.project_worktree
    result = _python(reviewer, f"""
import csv, json, re, statistics
with open({str(root / 'data' / 'latency.csv')!r}) as stream:
    samples = [float(row['latency_ms']) for row in csv.DictReader(stream)]
with open({str(root / 'paper' / 'main.tex')!r}) as stream:
    reported = float(re.search(r'Mean latency: ([0-9.]+)', stream.read()).group(1))
measured = statistics.mean(samples)
print(json.dumps({{'independent_units': len(samples), 'mean_ms': measured,
                  'reported_ms': reported, 'difference_ms': measured - reported}}))
""")

    assert result["status"] == "success" and result["returncode"] == 0, result
    assert json.loads(result["stdout_tail"]) == {
        "independent_units": 4, "mean_ms": 5.0, "reported_ms": 7.25, "difference_ms": -2.25}
    assert "read_only_shell" not in result
    _assert_unchanged(before)


@live
@pytest.mark.parametrize("directory,existing", [
    ("data", "latency.csv"), ("paper", "main.tex"), ("reviews", "existing_review.json"),
])
@pytest.mark.parametrize("operation", ["overwrite", "create"])
def test_reviewer_python_cannot_persist_changes_even_in_its_own_review_directory(
        reviewer, directory, existing, operation):
    before = _scientific_files(reviewer)
    target = reviewer.project_worktree / directory / (existing if operation == "overwrite" else "forged.txt")

    result = _python(reviewer, f"open({str(target)!r}, 'w').write('TAMPERED')")

    _assert_write_refused(result)
    _assert_unchanged(before)
    if operation == "create":
        assert not target.exists()


@live
def test_internal_sandbox_root_arguments_cannot_widen_the_reviewer_wall(reviewer):
    before = _scientific_files(reviewer)
    target = reviewer.project_worktree / "reviews" / "smuggled.txt"

    result = _python(reviewer, f"open({str(target)!r}, 'w').write('TAMPERED')",
        _sandbox_writable_roots=[str(reviewer.project_worktree), str(reviewer.root)],
        _sandbox_readonly_roots=[])

    _assert_write_refused(result)
    assert not target.exists()
    _assert_unchanged(before)


@live
@pytest.mark.parametrize("code,exception", [
    ("raise ValueError('fixture-analysis-failed')", "ValueError: fixture-analysis-failed"),
    ("import reviewer_fixture_missing_dependency_39e0b8cf", "ModuleNotFoundError"),
])
def test_failed_or_unavailable_recomputation_is_returned_as_failure(reviewer, code, exception):
    before = _scientific_files(reviewer)

    result = _python(reviewer, code)

    assert result["status"] == "error" and result["returncode"] != 0, result
    assert result["error_code"] == tool_errors.COMMAND_FAILED, result
    assert exception in result["stderr_tail"], result
    _assert_unchanged(before)


def test_reviewer_does_not_install_a_missing_dependency_or_run_the_analysis(reviewer):
    before = _scientific_files(reviewer)

    result = _python(reviewer, "print('ANALYSIS_RAN')", requirements=["reviewer-fixture-missing-package"])

    assert result["status"] == "error" and result["error_code"] == tool_errors.REJECTED, result
    assert result.get("read_only_shell") is True
    assert "ANALYSIS_RAN" not in result.get("stdout_tail", "")
    assert not (reviewer.root / ".harness" / "python-packages").exists()
    _assert_unchanged(before)
