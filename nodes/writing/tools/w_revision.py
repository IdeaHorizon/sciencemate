"""Author-owned observations, stored with the current work segment."""

from core.tool_registry import ToolDefinition, register_tool


async def _check(state, **args):
    from ..revision_evidence import record_check

    return await record_check(state, **args)


register_tool(
    ToolDefinition(
        name="record_revision_check",
        allowed_node_types=["writing"],
        workspace_access="read",
        description=(
            "Record one revision issue ID after checking the current editable manuscript or "
            "rebutting it with evidence. Cite exact source quotes with project-relative paths, "
            "or an exact printed page quotation for a layout check. For blocked, give the missing "
            "evidence. This records the author's reasoning only and does not submit or approve."
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "issue": {"type": "string"},
                "reason": {"type": "string"},
                "outcome": {"type": "string", "enum": ["verified", "rebutted", "blocked"]},
                "evidence": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "quote": {"type": "string"}},
                        "required": ["path", "quote"],
                    },
                },
                "page": {
                    "type": "object",
                    "properties": {
                        "number": {"type": "integer", "minimum": 1},
                        "quote": {"type": "string"},
                    },
                    "required": ["number", "quote"],
                },
            },
            "required": ["issue", "reason", "outcome"],
        },
    ),
    _check,
)
