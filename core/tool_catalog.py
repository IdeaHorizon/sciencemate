"""Per-request schema projection over an already authorized tool set."""

from __future__ import annotations

import hashlib
import json

from .summarizer import estimate_text_tokens


def project(harness, state, schemas):
    groups = harness.tool_groups
    if not groups:
        return schemas
    granted = {schema["function"]["name"] for schema in schemas}
    if "load_tool_group" not in granted:
        state.hook_state.pop("_tool_catalog", None)
        return schemas
    stage = str((state.hook_state.get("_node_work_segment") or {}).get("stage", "")).split(":")[0]
    available = {}
    hidden, shown = set(), set()
    for key, definition in groups.items():
        names = granted.intersection(definition["tools"])
        if not names:
            continue
        available[key] = sorted(names)
        hidden.update(names)
        if stage in definition.get("stages", []) or key == state.hook_state.get("_tool_group"):
            shown.update(names)
    state.hook_state["_tool_catalog"] = available
    result = []
    for schema in schemas:
        function = schema["function"]
        name = function["name"]
        if name == "load_tool_group":
            if not available:
                continue
            description = (
                function["description"]
                + "\n"
                + "\n".join(f"{key}: {', '.join(names)}" for key, names in available.items())
            )
            schema = {**schema, "function": {**function, "description": description}}
        elif name in hidden and name not in shown:
            continue
        result.append(schema)
    return result


async def load_group(state, group, **_):
    catalog = state.hook_state.get("_tool_catalog", {})
    if group not in catalog:
        return {"status": "error", "available_groups": list(catalog)}
    state.hook_state["_tool_group"] = group
    return {"status": "success", "tools": catalog[group]}


def measure(state, schemas):
    # Budget exactly the final set before eviction, paging or compaction.
    encoded = json.dumps(schemas, ensure_ascii=False)
    state.hook_state["_tool_schema_tokens"] = estimate_text_tokens(encoded) if schemas else 0
    return hashlib.sha256(encoded.encode()).hexdigest()
