"""Submit one coherent scientific review through the existing native builder.

The host binds identities and actual reference bytes. Optional structure records
what was assessed; missing checks never become approval or a task-finish veto.
"""
from __future__ import annotations

import copy
import hashlib
import json

from core.tool_registry import ToolDefinition, get_tool, register_tool
from core import review_findings
from shared.lib.schema_check import schema_errors
from .critique_builder import _apply_bound_findings, _compose_review_critique, _review_subject_snapshot, _DRAFT_KEY


_LEGACY = get_tool("compose_review_critique").parameters_schema["properties"]


def _object(names):
    return {"type": "object", "properties": {key: copy.deepcopy(_LEGACY[key]) for key in names},
            "additionalProperties": False}


_REVIEW = _object(("summary", "verdict", "review_scope", "unverified_checks", "claim_checks", "revision_assessments"))
_REVIEW["required"] = ["summary"]
_REVIEW["properties"]["summary"]["minLength"] = 1
for key in ("claim_checks", "revision_assessments"):
    _REVIEW["properties"][key].pop("minItems", None)  # Empty optional lists do not require fabricated findings.
_REVIEW["properties"]["revision_assessments"]["items"]["properties"].update({
    "author_responded": {"type": "boolean", "description": (
        "JSON boolean. Did the manuscript, reply or rebuttal address the original question? True even for an "
        "unconvincing answer. False if unanswered. Omit if unknown.")},
    "evidence_quote": {"type": "string", "description": (
        "Optional unique verbatim passage from the frozen manuscript or author reply. "
        "The host locates the passage. Explain in rationale why the evidence matters.")},
})
_ANNOTATIONS = {key: copy.deepcopy(_REVIEW["properties"][key])
                for key in ("claim_checks", "revision_assessments")}


def _annotation_guidance(schema):
    """Describe the same recommended structure without making it a save veto."""
    result = {key: value for key, value in schema.items() if key == "description"}
    if schema.get("enum"):
        result["description"] = (result.get("description", "") +
                                 " Recommended values: " + ", ".join(schema["enum"]))
    if "properties" in schema:
        result["properties"] = {key: _annotation_guidance(value) for key, value in schema["properties"].items()}
    if "items" in schema:
        result["items"] = _annotation_guidance(schema["items"])
    return result


for key, schema in _ANNOTATIONS.items():
    _REVIEW["properties"][key] = _annotation_guidance(schema)
    _REVIEW["properties"][key]["description"] = (
        "Optional observations, preferably an array of the described records. "
        "Each item is independently bound; invalid items are retained as unverified data, not approval.")
_REVIEW["properties"]["claim_checks"]["description"] += (
    ' Copy each target_id from this subject via read_artifact(metadata_key="final_claim_targets") '
    'or read_claim_context. Use the exact target ID, never an invented topic label. '
    'Put observations without a matching target in the summary or concerns.')
_REVIEW["properties"]["revision_assessments"]["description"] += (
    " Judge each original objection separately from author_responded. Use maintained if still valid, "
    "resolved if addressed, withdrawn if mistaken, unverified if undecided. Resolution and withdrawal "
    "need references or evidence_quote. Record different new objections in concerns.")
_REVIEW["properties"].update({
    "concerns": {"type": "array", "description": (
        "For a demonstrated gap in the requested scientific contribution, even with correct results, "
        "give title, severity, issue_type=scientific, evidence with comparator and location, impact, "
        "affected_use and available source references."),
        "items": _object(("severity", "issue_type", "title", "description", "suggestion", "basis", "evidence", "impact", "affected_use", "references"))},
    "strengths": {"type": "array", "items": {"type": "string"}},
    "recommended_action": {"type": "object", "description": (
        "If the research brief warrants reconsidering the question, use action=redirect_upstream, "
        "target_node=analysis and give the competing predictions and a discriminating comparison "
        "in feedback_to_next_run. Keep local corrections with the author."), "properties": {
        "action": copy.deepcopy(_LEGACY["recommended_action"]),
        "target_node": copy.deepcopy(_LEGACY["target_node"]),
        "feedback_to_next_run": copy.deepcopy(_LEGACY["feedback_to_next_run"])}, "additionalProperties": False},
    "question_findings": {"type": "array", "items": _object(("question_id", "question_status", "question_finding", "question_dependencies", "dependency_completeness", "dependency_limitations", "intended_use", "question_reason", "previous_review_id", "previous_review_version"))},
    "project_synthesis": _object(("project_verdict", "mode", "user_requirement_summary", "current_state_summary")),
    "actionable_next_steps": {"type": "array", "items": _object(("step_action", "step_target_node", "step_target_artifact", "step_why", "step_how", "blocks_writing"))},
})


_CANONICAL_REVIEW = copy.deepcopy(_REVIEW)
_BOUND_OBSERVATIONS = set(_ANNOTATIONS) | {"question_findings"}


def _allow_auxiliary_fields(schema):
    """Only this submission accepts extra data; known field types stay strict."""
    result = copy.deepcopy(schema)
    result.pop("additionalProperties", None)
    if "properties" in result:
        result["properties"] = {key: _allow_auxiliary_fields(value)
                                for key, value in result["properties"].items()}
    if isinstance(result.get("items"), dict):
        result["items"] = _allow_auxiliary_fields(result["items"])
    return result


_REVIEW = _allow_auxiliary_fields(_CANONICAL_REVIEW)
for _field in _REVIEW["properties"]:
    if _field != "summary":
        # Optional data must reach the independent canonical validators below;
        # a malformed enum/list must not discard the actual scientific opinion.
        _REVIEW["properties"][_field] = _annotation_guidance(_REVIEW["properties"][_field])

# Production calls sometimes serialize this structured argument a second time. Accept
# that transport representation without changing its raw operation identity or
# relaxing the canonical opinion/subject validators.
_REVIEW_INPUT = copy.deepcopy(_REVIEW)
_REVIEW_INPUT["type"] = ["object", "string"]
_REVIEW_INPUT["description"] = (
    "Prefer an object with summary and optional findings. A JSON-encoded object "
    "is also accepted; it is decoded once and undergoes the same validation.")


def _separate_auxiliary(schema, value, path="review"):
    """Keep unknown keys as untrusted data, never host identity/typed findings."""
    if isinstance(value, dict) and isinstance(schema.get("properties"), dict):
        known, observations = {}, []
        for key, item in value.items():
            if key not in schema["properties"]:
                observations.append({"field": "auxiliary_fields", "path": path + "." + key,
                    "status": "unverified",
                    "reason": "Auxiliary field is not a canonical finding or host credential; its value cannot override actual subject, rubric, producer or visual bindings.",
                    "requested_observation": {key: copy.deepcopy(item)}})
            elif path == "review" and key in _BOUND_OBSERVATIONS:
                # Their existing independent row validators retain invalid rows
                # intact, rather than turning a partly unknown row into proof.
                known[key] = copy.deepcopy(item)
            else:
                known[key], extra = _separate_auxiliary(schema["properties"][key], item, path + "." + key)
                observations.extend(extra)
        return known, observations
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        known, observations = [], []
        for index, item in enumerate(value):
            clean, extra = _separate_auxiliary(schema["items"], item, f"{path}[{index}]")
            known.append(clean)
            observations.extend(extra)
        return known, observations
    return copy.deepcopy(value), []


def _unknown_fields(schema, value, path="review"):
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        errors = ([f"{path}: unsupported fields {sorted(set(value) - set(properties))}"]
                  if schema.get("additionalProperties") is False and set(value) - set(properties) else [])
        for key in value.keys() & properties.keys():
            errors += _unknown_fields(properties[key], value[key], path + "." + key)
        return errors
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [error for i, row in enumerate(value) for error in _unknown_fields(schema["items"], row, f"{path}[{i}]")]
    return []


def _separate_invalid_optional(review, original):
    """Preserve bad optional units verbatim without assigning typed authority."""
    clean, observations = {}, []
    for field, value in review.items():
        schema = _CANONICAL_REVIEW["properties"][field]
        if field == "summary" or field in _BOUND_OBSERVATIONS:
            clean[field] = copy.deepcopy(value)
            continue
        units = list(enumerate(value)) if schema.get("type") == "array" and isinstance(value, list) else [(None, value)]
        if schema.get("type") == "array" and isinstance(value, list):
            clean[field] = []
        for index, unit in units:
            unit_schema = schema["items"] if index is not None else schema
            path = f"review.{field}" + (f"[{index}]" if index is not None else "")
            errors = schema_errors(unit_schema, unit) + _unknown_fields(unit_schema, unit, path)
            if field == "concerns" and isinstance(unit, dict) and not any(
                    isinstance(unit.get(key), str) and unit[key].strip() for key in ("title", "description")):
                errors.append("A concern needs its actual title or description")
            if field == "strengths" and isinstance(unit, str) and not unit.strip():
                errors.append("A strength needs its actual observation")
            if field == "recommended_action" and isinstance(unit, dict) and unit.get("action") == "redirect_upstream":
                from core.loader import node_is_runnable
                target = unit.get("target_node")
                if not isinstance(target, str) or not target.strip() or not node_is_runnable(target.strip()):
                    errors.append("The optional redirect recommendation has no actual runnable target; no target or replacement action is inferred")
            if errors:
                requested = original[field][index] if index is not None else original[field]
                observations.append({"field": field, "path": path, "status": "unverified",
                    "reason": "; ".join(errors), "requested_observation": copy.deepcopy(requested)})
            elif index is not None:
                clean[field].append(copy.deepcopy(unit))
            else:
                clean[field] = copy.deepcopy(unit)
    return clean, observations


def _invocation_identity(state, tool_call_id, review, artifact_under_review=""):
    from core.approvals import current_operation
    operation = current_operation(state) or {}
    if operation.get("tool") != "submit_scientific_review" or operation.get("tool_call_id") != tool_call_id:
        operation = {}
    anchor = operation.get("dispatch_anchor") or getattr(state, "_tool_dispatches", {}).get(tool_call_id)
    raw = json.dumps({"artifact_under_review": artifact_under_review, "review": review}, sort_keys=True,
                     ensure_ascii=False, separators=(",", ":")).encode()
    return {"tool_call_id": tool_call_id, "dispatch_anchor": anchor,
            "helper_turn": state.hook_state.get("_current_turn") if not anchor else None,
            "arguments_sha256": hashlib.sha256(raw).hexdigest()}


def _request_identity(state, invocation, subject_id):
    metadata = (state.read_artifact(subject_id) or {}).get("metadata") or {}
    return {**invocation, "subject": _review_subject_snapshot(state, subject_id),
            "source_revision": metadata.get("source_revision"),
            "manuscript_scope": metadata.get("manuscript_scope"), "review_request": metadata.get("review_request")}


def _saved_result(state, invocation):
    if not invocation.get("tool_call_id"):
        return None
    from core.ledger import sha256_text
    for item in reversed(state.list_artifacts("review_critique", own_only=True)):
        record = state.read_artifact(item["id"]) or {}
        metadata = record.get("metadata") or {}
        recorded = metadata.get("composition_request_identity") or {}
        if ({key: recorded.get(key) for key in invocation} == invocation
                and metadata.get("composition_mode") == "single_submission"
                and record.get("produced_by_run_id") == state.run_id
                and record.get("produced_by_node_type") == "_reviewer"
                and record.get("content_hash") == sha256_text(record.get("content") or "")):
            return {"status": "success", "artifact_id": item["id"],
                    "artifact_version": record.get("version"), "artifact_content_hash": record["content_hash"],
                    "recorded_review_subject": metadata.get("review_subject"),
                    "recovered_original_submission": True,
                    "current_subject_revalidated": False,
                    "note": "Recovered the already-saved opinion of its recorded subject/version. Later source/PDF/task changes are not revalidated, reviewed or approved by this original operation receipt."}
    inputs = state.hook_state.get("node_inputs") or {}
    if inputs.get("independent_read") and inputs.get("artifact_id"):
        from core.review_dialogue import initial_opinion
        from core.review_revision import subject_context
        from .dialogue import dialogue_receipt
        subject = state.read_artifact(inputs["artifact_id"])
        saved = subject and initial_opinion(state, {**subject, "id": inputs["artifact_id"]})
        if saved and state.hook_state["review_opening"].get("submission") == invocation:
            _, history = subject_context(state, inputs["artifact_id"])
            return dialogue_receipt(state, saved, history)
    return None


def _subject_id(state, explicit=""):
    inputs = state.hook_state.get("node_inputs") or {}
    assignment = inputs.get("project_review_assignment") or {}
    aid = assignment.get("artifact_id") or ""
    if explicit and aid and explicit == inputs.get("review_target"):
        record = state.read_artifact(aid) or {}
        if (record.get("metadata") or {}).get("reviewed_working_path") == explicit:
            return aid
    if explicit and inputs.get("source_node_type") == "_project" and aid.startswith("project_material_scope__"):
        from core.project_review_scope import material_locator_in_scope
        return aid if material_locator_in_scope(state, aid, explicit) else None
    reference = explicit or inputs.get("artifact_id") or inputs.get("review_target") or ""
    selected = inputs.get('selected_input_ids') or state.hook_state.get('selected_input_ids')
    manuscript_review = inputs.get("source_node_type") == "writing"
    if not reference and isinstance(selected, list) and len(selected) == 1 and isinstance(selected[0], str):
        if not manuscript_review or (state.read_artifact(selected[0]) or {}).get("type") == "manuscript":
            reference = selected[0]
    if not reference and inputs.get('producer_run_id'):
        from core.artifact_provenance import true_producer
        rows = state.list_artifacts("manuscript") if manuscript_review else state.list_artifacts()
        candidates = [row['id'] for row in rows
                      if true_producer(state.read_artifact(row['id']))[1] == inputs['producer_run_id']]
        if len(candidates) == 1:
            reference = candidates[0]
    resolver = getattr(state, "resolve_artifact_id", None)
    resolved = (resolver(reference) or reference) if resolver and reference else reference
    assigned = inputs.get("artifact_id") or inputs.get("review_target")
    if explicit and assigned and inputs.get("source_node_type") == "writing":
        expected = (resolver(assigned) or assigned) if resolver else assigned
        if expected != resolved:
            return None
    return resolved


def _bound_annotations(state, subject_id, review):
    from core.review_revision import claim_check, revision_assessment, subject_context

    checked, unbound = {}, []
    for field, validator in (("claim_checks", claim_check), ("revision_assessments", revision_assessment)):
        value = review.get(field, [])
        rows = value if isinstance(value, list) else [value]
        checked[field] = []
        for index, original in enumerate(rows):
            # The optional wire schema is advisory. Decode only literal JSON
            # booleans declared by the canonical schema, never truthy text.
            row = original
            if isinstance(original, dict):
                properties = _ANNOTATIONS[field]["items"]["properties"]
                row = {key: json.loads(item) if (properties.get(key, {}).get("type") == "boolean"
                       and item in ("true", "false")) else item for key, item in original.items()}
            errors = ([f"{field} must be an array"] if not isinstance(value, list) else
                      schema_errors(_ANNOTATIONS[field]["items"], row) +
                      _unknown_fields(_ANNOTATIONS[field]["items"], row, f"{field}[{index}]"))
            if not errors:
                try:
                    checked[field].append(validator(state, subject_id, row))
                    continue
                except ValueError as exc:
                    # A broken immutable dialogue is not an optional-row error.
                    # Revalidate that authority outside the row-error handler.
                    subject_context(state, subject_id)
                    errors = [str(exc)]
            unbound.append({"field": field, "index": index, "status": "unverified",
                            "reason": "; ".join(errors), "requested_observation": copy.deepcopy(original)})
    return checked, unbound


def _bound_questions(state, subject_id, review, identity):
    from core.review_reuse import record_question
    from core.review_revision import subject_context

    value = review.get("question_findings", [])
    rows = value if isinstance(value, list) else [value]
    checked, unbound = [], []
    schema = _CANONICAL_REVIEW["properties"]["question_findings"]["items"]
    defaults = {"question_id": "", "question_status": "", "question_finding": "",
                "question_dependencies": [], "dependency_completeness": "",
                "dependency_limitations": "", "intended_use": "", "question_reason": "",
                "previous_review_id": "", "previous_review_version": None}
    for index, row in enumerate(rows):
        path = "review.question_findings" + (f"[{index}]" if isinstance(value, list) else "")
        errors = (["question_findings must be an array"] if not isinstance(value, list) else
                  schema_errors(schema, row) + _unknown_fields(schema, row, path))
        if not errors:
            try:
                finding = record_question(state, artifact_under_review=subject_id,
                    **{key: copy.deepcopy(row.get(key, default)) for key, default in defaults.items()},
                    propagate_io_errors=True)
                if not finding.get("binding_error"):
                    checked.append(finding)
                    continue
                errors = [finding["binding_error"]]
            except ValueError as exc:
                # A row's missing registry/dependency is optional. The actual
                # main subject and immutable dialogue are never optional.
                subject_context(state, subject_id)
                if _review_subject_snapshot(state, subject_id) != identity["subject"]:
                    raise ValueError("The actual review subject changed during question binding") from exc
                errors = [str(exc)]
        unbound.append({"field": "question_findings", "path": path, "status": "unverified",
                        "reason": "; ".join(errors), "requested_observation": copy.deepcopy(row)})
    return checked, unbound


async def _recover_submission(arguments, *, state, tool_call_id):
    invocation = _invocation_identity(state, tool_call_id, arguments.get("review"),
                                      arguments.get("artifact_under_review", ""))
    result = _saved_result(state, invocation)
    return {"result": result} if result else None


async def _submit_scientific_review(state, review: dict | str, artifact_under_review: str = "", **_):
    call_id = state.hook_state.get("_current_tool_call_id_being_executed")
    # Identity belongs to original raw arguments, before auxiliary data are
    # separated. Lost-result recovery must match the original checkpoint call.
    invocation = _invocation_identity(state, call_id, review, artifact_under_review)
    existing = _saved_result(state, invocation)
    if existing:
        return existing
    if isinstance(review, str):
        try:
            review = json.loads(review)
        except (ValueError, RecursionError):
            return {"status": "error", "error": "review must be an object containing the actual summary, or a JSON-encoded object."}
        if not isinstance(review, dict):
            return {"status": "error", "error": "review JSON must decode to an object containing the actual summary."}
    original_review = review
    review, auxiliary = _separate_auxiliary(_CANONICAL_REVIEW, review)
    if isinstance(review, dict):
        review, invalid_optional = _separate_invalid_optional(review, original_review)
        auxiliary.extend(invalid_optional)
    schema_input = {key: value for key, value in review.items() if key != "question_findings"} if isinstance(review, dict) else review
    errors = schema_errors(_CANONICAL_REVIEW, schema_input) + _unknown_fields(_CANONICAL_REVIEW, schema_input)
    if isinstance(review, dict) and isinstance(review.get("summary"), str) and not review["summary"].strip():
        errors.append("review.summary must contain the actual scientific opinion")
    if errors:
        return {"status": "error", "error": "; ".join(errors)}
    subject_id = _subject_id(state, artifact_under_review)
    subject = state.read_artifact(subject_id) if subject_id else None
    if not subject:
        assignment = (state.hook_state.get("node_inputs") or {}).get("project_review_assignment") or {}
        if assignment.get("artifact_id"):
            return {"status": "error", "assigned_subject": assignment,
                    "error": "This locator does not identify the assigned project review. Omit artifact_under_review to submit the opinion on its registered scope, or request a new assignment for a different subject."}
        return {"status": "error", "error": "No actual review subject; provide artifact_under_review or use the review task's artifact_id."}
    try:
        identity = _request_identity(state, invocation, subject_id)
        from core.review_revision import subject_context

        subject_record, revision_context = subject_context(state, subject_id)
        # A first opinion on a full revision starts the dialogue regardless
        # of whether the reviewer wrote prose or used the submission form.
        from core.review_dialogue import initial_opinion, open_dialogue, independent_first
        inputs = state.hook_state.get("node_inputs") or {}
        if (inputs.get("independent_read") and independent_first(subject_record["metadata"])
                and not initial_opinion(state, subject_record)):
            from .dialogue import dialogue_receipt
            public = json.dumps(original_review, ensure_ascii=False, indent=2)
            saved, history = open_dialogue(state, public, submission=invocation)
            return dialogue_receipt(state, saved, history)
    except (OSError, ValueError, TypeError) as exc:
        return {"status": "error", "error": str(exc)}
    # The receipt binds raw arguments before any independent annotation work.
    # OSError and other host failures are not converted into row observations.
    try:
        checked, unbound = _bound_annotations(state, subject_id, review)
        questions, unbound_questions = _bound_questions(state, subject_id, review, identity)
        unbound = auxiliary + unbound + unbound_questions
        subject_context(state, subject_id)
        if _review_subject_snapshot(state, subject_id) != identity["subject"]:
            raise ValueError("The actual review subject changed during submission")
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}
    inputs = state.hook_state.get("node_inputs") or {}
    owner = inputs.get("source_node_type") or subject.get("produced_by_node_type") or ""
    before = copy.deepcopy(state.hook_state.get(_DRAFT_KEY))
    draft = copy.deepcopy(before) if isinstance(before, dict) else {"concerns": [], "strengths": [], "actionable_next_steps": []}
    # A new single opinion does not inherit an earlier approve/proceed merely
    # because its current optional decision is omitted or malformed. Preserve
    # those real staged words as history, never current scientific authority.
    decision_fields = ("summary", "verdict", "recommended_action", "review_scope", "unverified_checks",
                       "scope", "project_verdict", "project_mode", "user_requirement_summary", "current_state_summary")
    prior_decisions = {key: copy.deepcopy(draft[key]) for key in decision_fields
                       if key in draft}
    if prior_decisions:
        draft.setdefault("_prior_staged_decisions", []).append({
            "status": "prior_staged_only", "values": prior_decisions,
            "composition_request_identity": copy.deepcopy(draft.get("_composition_request_identity")),
            "note": "Earlier staged words are retained for traceability; the current submission must state its own verdict/action if known."})
    for key in decision_fields:
        draft.pop(key, None)
    draft.update(_composition_mode="single_submission", _composition_tool_call_id=call_id,
                 _composition_request_identity=identity,
                 _unbound_observations=unbound)
    state.hook_state[_DRAFT_KEY] = draft
    actions = [{"action": "set_verdict", **{key: review[key] for key in
        ("verdict", "summary", "review_scope", "unverified_checks") if key in review}}]
    actions += [{"action": "add_concern", **row} for row in review.get("concerns", [])]
    actions += [{"action": "add_strength", "text": text} for text in review.get("strengths", [])]
    if review.get("project_synthesis"):
        actions.append({"action": "set_project_synthesis", **review["project_synthesis"]})
    actions += [{"action": "add_actionable_next_step", **row} for row in review.get("actionable_next_steps", [])]
    if review.get("recommended_action"):
        recommended = dict(review["recommended_action"])
        recommended["recommended_action"] = recommended.pop("action", None)
        actions.append({"action": "set_recommended_action", **recommended})
    try:
        for action in actions:
            result = await _compose_review_critique(state, artifact_under_review=subject_id, **action)
            if result.get("status") != "success":
                state.hook_state[_DRAFT_KEY] = before
                return result
        for finding in questions:
            # The real validator already produced this bound record; do not
            # stage it through legacy compose and validate the same row twice.
            findings = draft.setdefault("question_findings", [])
            findings[:] = [old for old in findings if old["question_id"] != finding["question_id"]]
            findings.append(finding)
        for field in ("claim_checks", "revision_assessments"):
            if checked[field]:
                draft["_revision_subject_id"] = subject_id
                _apply_bound_findings(draft, checked[field], revision_context,
                                      is_revision=field == "revision_assessments")
        name = "review_" + state.run_id + "_" + hashlib.sha256(subject_id.encode()).hexdigest()[:8]
        if call_id:
            name += "_" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:12]
        result = await _compose_review_critique(state, action="finalize", name=name,
                    artifact_under_review=subject_id, source_node_type=owner)
        if result.get("status") != "success":
            state.hook_state[_DRAFT_KEY] = before
            return result
    except Exception:
        # A completed typed write may precede a recording failure. Return only
        # that original write if found; never mint another review to recover it.
        existing = _saved_result(state, invocation)
        if existing:
            return existing
        state.hook_state[_DRAFT_KEY] = before
        raise
    return {**result, "composition_mode": "single_submission",
            "hint": "完整科学意见已保存。可选附加数据和未绑定批注已原样保留为未核实；不需要为补字段、去除advisory或得到更好标签重投。仅在实际科学问题需要时继续审读。",
            "note": "Saved one scientific opinion with host-bound identities. Optional auxiliary data remain explicitly unverified and require no formatting resubmission. Missing scientific checks/old concerns remain visible; optional scores were not required or manufactured."}


async def _record_manuscript_finding(state, artifact_under_review="", ready_for_author=False, unchecked_scope="", **kwargs):
    from ..before_revision import with_handoff
    subject_id = _subject_id(state, artifact_under_review)
    if not subject_id:
        return {"status": "error", "error": "Select the actual assigned manuscript using artifact_under_review."}
    finding = review_findings.publish(state, subject_id, **kwargs)
    return with_handoff(state, finding, ready_for_author, unchecked_scope)


def _recover_finding(arguments, *, state, tool_call_id):
    from ..before_revision import finding_in_current_dispatch, with_handoff
    recovered = review_findings.recover(arguments, state=state, tool_call_id=tool_call_id)
    if recovered and arguments.get("ready_for_author") is True and finding_in_current_dispatch(state, tool_call_id):
        return {"result": with_handoff(state, recovered["result"], True, arguments.get("unchecked_scope"))}
    return recovered


register_tool(ToolDefinition(
    name="record_manuscript_finding",
    description="Save a concrete manuscript objection for the author as soon as its location and evidence are known. The same key updates that finding. A saved finding is independent of the final review.",
    parameters_schema={"type": "object", "properties": {
        "artifact_under_review": {"type": "string", "description": "Registered manuscript ID or path when the assignment did not supply one."},
        "key": {"type": "string"}, "text": {"type": "string", "description": "State the passage, observation, and consequence."},
        "ready_for_author": {"type": "boolean", "description": "In a pre-revision review with a waiting author, return this scoped finding now."},
        "unchecked_scope": {"type": "string", "description": "Remaining checks or limits of this early finding."},
        "evidence_paths": {"type": "array", "items": {"type": "string"}},
        "manuscript_paths": {"type": "array", "items": {"type": "string"}}},
        "required": ["key", "text"], "additionalProperties": False},
    allowed_node_types=["_reviewer"], interrupted_recovery=_recover_finding),
    _record_manuscript_finding)


register_tool(ToolDefinition(
    name="submit_scientific_review",
    description="提交一份连贯、基于实际来源的科学审读。全文复审若尚未读旧意见，首次提交保存初判并返回历史入口，复核后再提交完整终评。review.summary写完整科学意见；concerns/strengths/实际论断核查/旧异议重审/未核查范围可一并提交。无需逐字段调用、评分或填满检查。可选字段坏值原样保留为未核实，不抹去完整意见，也不需要格式重投。主对象默认取真实审读任务；host绑定实际版本、来源hash、PDF、producer和专业说明。未检查不变成通过，原异议不被新好评抹去。",
    parameters_schema={"type": "object", "properties": {"review": _REVIEW_INPUT,
        "artifact_under_review": {"type": "string", "description": "Optional actual artifact ID or registered project record path; by default use the review task's subject."}},
        "required": ["review"], "additionalProperties": False},
    allowed_node_types=["_reviewer"], interrupted_recovery=_recover_submission), _submit_scientific_review)
