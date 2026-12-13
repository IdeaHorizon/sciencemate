"""AST CI gate for RFC §3.8 & D10 (#1181):
1. Zero scheduler vocabulary inside core/resource_budget.py.
2. Every job-identity creation path calls resource_budget.reserve(...).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_FORBIDDEN_SCHEDULER_TERMS = re.compile(
    r"\b(slurm|sbatch|squeue|sacct|scancel|pbs|qsub|qstat|qdel|kubectl)\b",
    re.IGNORECASE,
)

_JOB_CREATION_PATHS = (
    ("core/sandbox.py", "prepare_launch"),
    ("nodes/experiment/tools/resource_manager.py", "_submit_job"),
    ("nodes/experiment/tools/managed_ssh.py", "_submit_intent"),
    ("shared/tools/library/remote_resources.py", "remote_job"),
)


def _find_function(tree: ast.AST, func_name: str) -> ast.AST | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return node
    return None


def _calls_reserve(func_node: ast.AST) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "reserve":
                target = node.func.value
                if isinstance(target, ast.Name) and "budget" in target.id.lower():
                    return True
    return False


def test_core_resource_budget_contains_no_scheduler_vocabulary():
    source = (ROOT / "core" / "resource_budget.py").read_text(encoding="utf-8")
    matches = _FORBIDDEN_SCHEDULER_TERMS.findall(source)
    assert not matches, f"core/resource_budget.py must stay scheduler-agnostic, found: {matches}"


def test_every_job_creation_path_calls_resource_budget_reserve():
    missing = []
    for rel_path, func_name in _JOB_CREATION_PATHS:
        tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
        fn = _find_function(tree, func_name)
        assert fn is not None, f"Expected function {func_name} in {rel_path}"
        if not _calls_reserve(fn):
            missing.append(f"{rel_path}:{func_name}")
    assert not missing, f"Job-creation paths missing resource_budget.reserve(): {missing}"
