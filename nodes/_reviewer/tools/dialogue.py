"""Expose the existing frozen dialogue after recording the current independent assessment."""
from core.review_dialogue import open_dialogue
from core.tool_registry import register_tool, ToolDefinition


async def _open_review_dialogue(state, initial_assessment, **_):
    try:
        saved, context = open_dialogue(state, initial_assessment)
    except (OSError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    return dialogue_receipt(state, saved, context)


def dialogue_receipt(state, saved, context):
    rows = context.get("prior_concerns") or []
    return {"status": "success", "phase": "independent_assessment_saved",
            "next": "The initial assessment is saved. The final review remains open. "
                    "Read the original issues via read_artifact(metadata_key='revision_context') and any author_response. "
                    "Check what each reply establishes using the current evidence. For unverified archives discuss "
                    "the objections in prose. Submit the whole final opinion including revision_assessments with "
                    "submit_scientific_review. Retain your own supported findings.",
            "prior_issues": [{"prior_concern_id": row["concern_id"], "title": row.get("title")} for row in rows],
            "prior_concern_count": len(rows),
            "revision_context": {"artifact_id": state.hook_state["node_inputs"]["artifact_id"],
                                 "metadata_key": "revision_context"},
            "author_response": context.get("author_response"),
            "unverified_archive": context.get("unverified_inherited_report_snapshot"),
            "initial_assessment": saved}


async def _recover_dialogue(arguments, *, state, tool_call_id):
    return {"result": await _open_review_dialogue(state, **arguments)}


register_tool(ToolDefinition(
    name="open_review_dialogue",
    description="On a full manuscript re-review, record your provisional public assessment before reading past critiques and replies. Returns their frozen locations. The first assessment is retained. Submit one final opinion after checking the objections.",
    parameters_schema={"type": "object", "properties": {
        "initial_assessment": {"type": "string", "minLength": 1,
            "description": "What survived your independent checks, what did not, the decisive observations and what could change your assessment. Include all material discoveries so far. This is public."}},
        "required": ["initial_assessment"], "additionalProperties": False},
    allowed_node_types=["_reviewer"], interrupted_recovery=_recover_dialogue), _open_review_dialogue)
