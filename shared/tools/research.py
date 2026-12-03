"""One resumable research owner; optional reasoning records shared with its helpers."""
import json
from pathlib import Path
from core.tool_registry import ToolDefinition, register_tool
from core.research_workspace import read_workspace, remember
from core import review_findings


async def _run_research(state, task, **_):
    from shared.tools.run_node import _run_node_tool, run_has_live_executor
    work = read_workspace(state)
    owner = work.get("owner")
    if owner and run_has_live_executor(owner["run_id"]) and not getattr(state, "_recovering_child_call", None):
        return {"status": "error", "error": "Original research owner is still executing",
                "owner_run_id": owner["run_id"], "do_not_duplicate": True}
    controls = ({"resume_run_id": owner["run_id"],
                 "task_instance_uuid": owner.get("task_instance_uuid"),
                 "task_contract_digest": owner.get("task_contract_digest")} if owner else {})
    result = await _run_node_tool(state, node_type="research", node_inputs={"task": task}, **controls)
    return _with_observations(state, result)


def _with_observations(state, result):
    if result.get("status") == "pause" or not result.get("child_run_id"):
        return result
    path = Path(state.root).parent / result["child_run_id"] / "research_completion_observation.json"
    if path.exists():
        observation = json.loads(path.read_text())
        if observation.get("owner_run_id") != result["child_run_id"]:
            raise ValueError("Research delivery observation belongs to another owner")
        result = {**result, "research_work_observation": observation}
    return result


async def _recover_research(arguments, *, state, tool_call_id):
    from shared.tools.run_node import _recover_run_node
    recovered = await _recover_run_node({"node_type": "research"}, state=state, tool_call_id=tool_call_id)
    if isinstance(recovered, dict) and isinstance(recovered.get("result"), dict):
        recovered["result"] = _with_observations(state, recovered["result"])
    return recovered


async def _research_workspace(state, **_):
    from core.measurement_records import calculation_index
    return {"status": "success", **read_workspace(state), "project_calculations": calculation_index(state)}


async def _remember_research(state, **kwargs):
    try:
        if state.node_type == "_reviewer":
            return review_findings.publish(state, **kwargs)
        return {"status": "success", "record": remember(state, **kwargs)}
    except (ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def _work_key(state, arguments, call_id=None):
    return arguments.get("key") or "work:" + str(call_id or
        state.hook_state.get("_current_tool_call_id_being_executed"))


async def _research_work(state, node_type, question, why="", issue_key="", key="", **_):
    from shared.tools.run_node import _run_node_tool
    from core.research_workspace import plan_research_action, record_execution
    actual_key = _work_key(state, {"key": key})
    text = question + ("\nScientific purpose: " + why if why else "")
    try:
        sources = plan_research_action(state, key=actual_key, text=text, issue_key=issue_key)
    except (ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}
    if issue_key:
        text += "\nLinked research issue (use read_claim_context with this issue_key): " + issue_key
    if sources:
        from shared.lib.external_content import frame_payload
        packet = frame_payload({"cited_files": sources}, via="resources", source="cited scientific evidence")
        text += ("\nProject files cited in the objection, with the cited and current revisions. "
                 "Locations describe the reviewer's observations. Trace disputed meanings to the "
                 "original data or implementation and decide separately whether the proposed change follows.\n"
                 + json.dumps(packet, ensure_ascii=False))
    result = await _run_node_tool(state, node_type=node_type, node_inputs={"task": text})
    record_execution(state, actual_key, result)
    return {**result, "research_work_key": actual_key,
            "interpretation_required": True, "scientific_approval_implied": False}


async def _recover_work(arguments, *, state, tool_call_id):
    from shared.tools.run_node import _recover_run_node
    from core.research_workspace import record_execution
    recovered = await _recover_run_node({"node_type": arguments["node_type"]},
        state=state, tool_call_id=tool_call_id)
    if isinstance(recovered, dict) and isinstance(recovered.get("result"), dict):
        result = recovered["result"]
        key = _work_key(state, arguments, tool_call_id)
        if result.get("child_run_id"):
            record_execution(state, key, result)
        result.update(research_work_key=key, interpretation_required=True, scientific_approval_implied=False)
    return recovered


async def _address_issue(state, measurement_groups=None, quantity_keys=None, printed_phrases=None, **kwargs):
    from core.research_workspace import address_issue
    try:
        from nodes.writing.tools.w_measurements import adjudicated_quantities, measurement_status
        keys = quantity_keys or []
        if not isinstance(keys, list) or not all(isinstance(key, str) and "." in key for key in keys):
            raise ValueError("Select measured keys in GROUP.key form")
        measurement_groups = list(dict.fromkeys([*(measurement_groups or []), *(key.partition(".")[0] for key in keys)]))
        trace = measurement_status(state, targets=bool(keys)) if measurement_groups else {"groups": {}}
        groups = trace["groups"]
        quantities = adjudicated_quantities(state, keys, trace)
        receipts = []
        for name in measurement_groups or []:
            if name not in groups or groups[name]["changed_or_missing"]:
                raise ValueError(f"Missing or stale measured build: {name}")
            receipts.append(groups[name]["receipt"])
        from nodes.writing.source_context import cited_source_reads
        readings = cited_source_reads(state, kwargs.get("evidence_paths") or [])
        response = address_issue(state, measurement_groups=measurement_groups, quantity_keys=keys,
                                 cited_readings=readings, **kwargs)
        result = {"status": "success", "measurement_receipts": receipts, "quantities": quantities,
                  "missing_manuscript_uses": [key for key, fact in quantities.items()
                                              if not fact["manuscript_uses"] and not fact.get("dependent_manuscript_uses")],
                  "response": response, "scientific_approval_implied": False,
                  "evidence_reading": "The cited_readings are actual earlier reads of explicitly cited files. "
                      "A file hash or a quoted passage alone cannot establish that it supports the claim. "
                      "For a disputed method, check which configuration or implementation the study actually used."}
        if kwargs.get("disposition") == "corrected":
            import re
            from nodes.writing.tools.w_render import _read_pages
            phrases = printed_phrases
            if phrases is None:
                phrases = list(dict.fromkeys(re.findall(r'["“]([^"”\n]{4,120})["”]', response["text"])))[:6]
            if phrases:
                try:
                    result["printed_wording"] = await _read_pages(state, phrases=phrases)
                except (OSError, ValueError, TypeError) as exc:
                    result["printed_wording"] = {"status": "unavailable", "error": str(exc)}
        return result
    except (ValueError, OSError, KeyError) as exc:
        return {"status": "error", "error": str(exc)}


register_tool(ToolDefinition(name="run_research",
    description="Start or resume this session's exact persistent research owner. It owns scientific analysis and the requested manuscript; specialists are optional. Never creates a second owner for a follow-up.",
    parameters_schema={"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
    allowed_node_types=["_orchestrator"], interrupted_recovery=_recover_research), _run_research)
register_tool(ToolDefinition(name="research_workspace", description="Read original research reasoning, evidence hashes, open questions and dependent manuscript locations. needs_reassessment observes stale dependencies, not scientific invalidity.",
    parameters_schema={"type": "object", "properties": {}}), _research_workspace)
register_tool(ToolDefinition(name="remember_research", description="Optionally preserve a consequential question, claim, issue, alternative, decision or next action. Write actual reasoning and evidence, not approval. Updating a record or its source invalidates dependent reasoning. No record bundle is required to work or deliver.",
    parameters_schema={"type": "object", "properties": {
        "key": {"type": "string"}, "kind": {"type": "string"}, "text": {"type": "string"},
        "measurement_groups": {"type": "array", "items": {"type": "string"},
            "description": "Bind this claim to actual inputs, program and results. Mark its manuscript passage with a standard LaTeX label claim:KEY."},
        "evidence_paths": {"type": "array", "items": {"type": "string"}},
        "depends_on": {"type": "array", "items": {"type": "string"}},
        "disposition": {"type": "string"},
        "manuscript_paths": {"type": "array", "items": {"type": "string"}}},
        "required": ["key", "kind", "text"]}, interrupted_recovery=review_findings.recover), _remember_research)

register_tool(ToolDefinition(name="perform_research_work", description="Do a useful bounded specialist action for a concrete research question. Optionally link an existing issue. Core owns the actual child and recovery; its returned evidence must still be interpreted by you. No new work is required when existing evidence suffices. Do simple computations directly instead of delegating them merely to use this tool.",
    parameters_schema={"type": "object", "properties": {
        "node_type": {"type": "string"}, "question": {"type": "string"},
        "why": {"type": "string"}, "issue_key": {"type": "string"}, "key": {"type": "string"}},
        "required": ["node_type", "question"]}, allowed_node_types=["research"],
    interrupted_recovery=_recover_work), _research_work)
register_tool(ToolDefinition(name="address_research_issue", description="Preserve your evidence-backed correction, rebuttal or unresolved judgment for an actual issue, after interpreting any real supplemental work. Link actual work keys and affected manuscript files. Host binds the current bytes; it does not certify the answer. Later evidence/source changes mark this answer and dependent claims for reassessment.",
    parameters_schema={"type": "object", "properties": {
        "issue_key": {"type": "string"}, "reasoning": {"type": "string"},
        "disposition": {"type": "string", "enum": ["corrected", "rebutted", "unresolved"]},
        "evidence_paths": {"type": "array", "items": {"type": "string"},
            "description": "Original data, calculation or other files you used to decide the issue."},
        "measurement_groups": {"type": "array", "items": {"type": "string"},
            "description": "Actual run_measurements builds used to adjudicate this objection from primary evidence."},
        "quantity_keys": {"type": "array", "items": {"type": "string"},
            "description": "For disputed numerical results name individual GROUP.key estimands. The host returns their executed values, definitions, populations and current manuscript uses. Compare each to what the final paper actually says."},
        "printed_phrases": {"type": "array", "items": {"type": "string"}, "maxItems": 12,
            "description": "Old and revised reader-facing expressions to locate in the actual current PDF, including vector plot legends. Quoted wording in a correction is searched by default."},
        "work_keys": {"type": "array", "items": {"type": "string"}},
        "manuscript_paths": {"type": "array", "items": {"type": "string"},
            "description": "Affected manuscript text, figures or tables to revisit on later edits."}},
        "required": ["issue_key", "reasoning", "disposition"]}, allowed_node_types=["research", "writing"]), _address_issue)
