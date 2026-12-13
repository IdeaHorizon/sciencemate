"""Permanent CI guard for #1383 Item G: every registered tool's schema matches its executor."""
from __future__ import annotations

import inspect

from core import bootstrap
from core.tool_registry import _REGISTRY


def test_all_tool_schemas_cover_required_executor_parameters():
    bootstrap.bootstrap()
    violations: list[str] = []

    for name, definition in sorted(_REGISTRY.tools.items()):
        executor = _REGISTRY.executors.get(name)
        if executor is None:
            continue
        # Only audit real production framework tools; ignore temporary fixture tools
        # registered by other test modules running in the same pytest-xdist worker.
        mod = str(getattr(executor, "__module__", "") or "")
        if not mod.startswith(("core.", "shared.", "nodes.")):
            continue
        # Skip lazy wrapper functions that only take (state, **kwargs).
        sig = inspect.signature(executor)
        params = list(sig.parameters.values())
        if not params:
            continue
        # First positional parameter is typically `state`.
        schema = definition.parameters_schema or {}
        schema_required = set(schema.get("required") or [])
        schema_props = set((schema.get("properties") or {}).keys())
        one_of_required: set[str] = set()
        for branch in schema.get("oneOf") or []:
            if isinstance(branch, dict):
                one_of_required.update(branch.get("required") or [])

        for idx, param in enumerate(params):
            if idx == 0 and param.name in {"state", "self", "_state"}:
                continue
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if param.name.startswith("_"):
                continue
            if param.default is inspect.Parameter.empty:
                if param.name not in schema_required and param.name not in one_of_required:
                    violations.append(
                        f"tool {name!r}: executor requires {param.name!r} (no default) "
                        f"but parameters_schema.required={sorted(schema_required)}"
                    )
                if schema_props and param.name not in schema_props:
                    violations.append(
                        f"tool {name!r}: required executor param {param.name!r} missing from schema properties"
                    )

    assert violations == [], "Tool schema/executor mismatches:\n" + "\n".join(violations)
