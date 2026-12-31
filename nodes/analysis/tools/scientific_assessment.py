"""Save an Analysis opinion and its actual evidence, without issuing approval."""
from __future__ import annotations

import hashlib
from pathlib import Path

from core.artifact_provenance import true_producer
from core import issue_review, research_claims, research_issues
from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
from core.secrets import is_sensitive_path
from core.tool_registry import HandoffView, ToolDefinition, register_tool
from .paired_measurement import PAIRED_MEASUREMENT, compare_measurements


_COURSES = ("continue", "pivot", "investigate", "stop")
_CHOICE_FIELDS = {
    "selected_course": "What research question or course should we pursue, retain or drop?",
    "alternative": "What materially different question, strategy or stopping option competes for the same resources?",
    "rationale": (
        "What would each course teach, and why does the evidence favor one within scope? "
        "If calibration decides this, explain how actual observations are generated together and whether "
        "the assumed model permits the competing explanation."
    ),
    "distinguishing_evidence": (
        "For investigate, identify the smallest feasible check and which outcomes would justify pursuing or "
        "dropping the lead. A reproducible boundary or counterexample can suffice before a mechanism is known. "
        "Separate what was already observed or logically derived from new simulated or empirical results."
    ),
}


_OPTIONAL_DIRECTION = {
    "prediction": "What do you expect to observe in the proposed check? Omit if unknown.",
    "stop_if": "When would further investment cease to be justified?",
    "reopen_if": "What new observation or resource would justify reopening?",
}


def _decision_premise(state, premise):
    """Keep the author's inference and its source independently inspectable."""
    fields = ("interpretation", "if_wrong")
    if not isinstance(premise, dict) or not all(isinstance(premise.get(k), str) and premise[k].strip() for k in fields):
        raise ValueError("Describe the premise and how the decision changes if it fails.")
    result = {k: premise[k].strip() for k in fields}
    if "paired_measurement" in premise:
        result["paired_measurement"] = compare_measurements(state, premise["paired_measurement"])
    ref = premise.get("source")
    if not ref:
        return {**result, "source": {"status": "not_located"}}
    try:
        if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
            raise ValueError("Expected a text file and a one-based line range.")
        start, end = ref.get("start_line"), ref.get("end_line")
        if type(start) is not int or type(end) is not int or not 1 <= start <= end < start + 20:
            raise ValueError("Choose between one and twenty contiguous source lines.")
        path = resolve_tool_path(state, ref["path"], write=False)
        if is_sensitive_path(path) or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("Source unavailable for a bounded text observation.")
        raw = path.read_bytes()
        lines = raw.decode("utf-8-sig").splitlines(keepends=True)
        if end > len(lines):
            raise ValueError("The requested lines fall outside this source.")
        text = "".join(lines[start - 1:end])
        if not text.strip() or len(text) > 4000:
            raise ValueError("Choose a shorter, nonempty source passage.")
        result["source"] = {"status": "located", "path": state._artifact_display_path(path), "start_line": start, "end_line": end,
                            "sha256": hashlib.sha256(raw).hexdigest(), "text": text}
    except (OSError, TypeError, ValueError, ProjectWorkspaceError) as exc:
        result["source"] = {"status": "unverified", "reason": str(exc)[:350]}
    return result


def _direction_choice(state, proposal):
    if not isinstance(proposal, dict) or proposal.get("action") not in _COURSES:
        raise ValueError(f"Select one direction action from {_COURSES}.")
    choice = {"action": proposal["action"]}
    for key, meaning in _CHOICE_FIELDS.items():
        value = proposal.get(key)
        if key == "distinguishing_evidence" and value is None and choice["action"] != "investigate":
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key}: {meaning}")
        choice[key] = value.strip()
    for key in _OPTIONAL_DIRECTION:
        if key in proposal:
            value = proposal[key]
            if not isinstance(value, str) or not value.strip() or len(value) > 800:
                raise ValueError(f"Provide a non-empty {key} of at most 800 characters, or omit it.")
            choice[key] = value.strip()
    if choice["selected_course"].casefold() == choice["alternative"].casefold():
        raise ValueError("The alternative must be a distinct research course or stopping option.")
    if proposal.get("history_use") is not None:
        from core.research_decisions import use_read
        choice["history_use"] = use_read(state, proposal["history_use"])
    if proposal.get("decisive_premise") is not None:
        choice["decisive_premise"] = _decision_premise(state, proposal["decisive_premise"])
    return choice


def assessment_question(inputs):
    return inputs.get("task") or inputs.get("research_question") or inputs.get("scientific_issue")


def assignment(state):
    """Direction and proposal pins belong to this dispatch, not a prior merged configuration."""
    native = state.hook_state.get("_analysis_dispatch_assignment")
    if native is not None:
        return native if native.get("parent_dispatch_id") == state.parent_dispatch_id else {}
    if (state.hook_state.get("_resume_outcome") or {}).get("resumed"):
        return {}
    return state.hook_state.get("node_inputs") or {}


def current_assessment_record(state):
    """Read the native assessment for this assignment, including its verified id and bytes."""
    from core.review_revision import _record

    if state.node_type != "analysis":
        return None
    try:
        record = _record(state, "analysis_report__scientific_assessment_" + state.run_id)
    except ValueError:
        return None
    meta = record.get("metadata") or {}
    if (not isinstance(meta, dict) or record.get("type") != "analysis_report"
            or true_producer(record) != ("analysis", state.run_id)
            or meta.get("record") != "scientific_assessment"
            or meta.get("session_id") != state.session_id or meta.get("parent_run_id") != state.parent_run_id
            or meta.get("task_instance_uuid") != state.task_instance_uuid
            or meta.get("task_contract_digest") != state.task_contract_digest):
        return None
    inputs = state.hook_state.get("node_inputs") or {}
    question = assessment_question(inputs)
    source = assignment(state).get("project_replan_source")
    if isinstance(source, dict):
        source = {key: source.get(key) for key in ("artifact_id", "version", "content_hash")}
    if meta.get("question") != question or meta.get("reassesses_project_replan") != source:
        return None
    # A new dispatch can reuse the same question and contract but add evidence.
    # Mechanical recovery of the accepted child preserves its dispatch ID.
    if meta.get("parent_dispatch_id"):
        return record if meta["parent_dispatch_id"] == state.parent_dispatch_id else None
    if state.task_instance_uuid or state.task_contract_digest:
        return record
    if (question.strip() if isinstance(question, str) else question):
        return record
    # With no stable assignment identity whatsoever, trust only a report
    # deposited in this execution. A reopened State starts without this marker.
    return record if getattr(state, "_reported_assessment_version", None) == record["version"] else None


def _evidence(state, paths, artifact_ids):
    observations = []
    for value in paths or []:
        try:
            path = resolve_tool_path(state, value, write=False)
            if is_sensitive_path(path):
                raise ValueError("Sensitive evidence path")
            size = path.stat().st_size
            row = {"path": str(path), "bytes": size, "status": "available"}
            if state.project_worktree and path.is_relative_to(root := Path(state.project_worktree).resolve()):
                row["project_path"] = path.relative_to(root).as_posix()
            if size <= 16 * 1024 * 1024:
                row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                row["hash_observation"] = "Not hashed: file exceeds the bounded reference observation."
            observations.append(row)
        except (OSError, ValueError, TypeError) as exc:
            observations.append({"path": str(value), "status": "unverified", "error": str(exc)[:300]})
    for identifier in artifact_ids or []:
        record = state.read_artifact(identifier)
        if not record:
            observations.append({"artifact_id": identifier, "status": "unverified", "error": "Artifact unavailable"})
            continue
        observations.append({"artifact_id": identifier, "version": record.get("version"),
            "content_hash": record.get("content_hash"), "producer": list(true_producer(record)),
            "status": "available"})
    return observations


async def _report_scientific_assessment(state, assessment=None, disposition="unresolved",
        basis="insufficient_evidence", manuscript_implications=None,
        evidence_paths=None, artifact_ids=None, project_replan=None, study_dispatch_id=None,
        study_dispatch_ids=None, study_action=None, direction_choice=None, provisional=False, finding=None,
        responds_to_message_id=None, manuscript_case=None, issue_reviews=None, direction_reviews=None, **_):
    if assessment is None:
        assessment = finding
    if not isinstance(assessment, str) or not assessment.strip():
        return {"status": "error", "error": "Provide a finding or an assessment with the scientific reasoning and its limits."}
    if study_dispatch_ids is not None and not isinstance(study_dispatch_ids, list):
        return {"status": "error", "error": "Provide study_dispatch_ids as a list of returned dispatch IDs."}
    dispatches = ([study_dispatch_id] if study_dispatch_id is not None else []) + (study_dispatch_ids or [])
    if provisional is not True:
        from core.result_review import assigned_studies
        assigned = assigned_studies(state)
        if assigned and not any(isinstance(d, str) and d in assigned for d in dispatches):
            return {"status": "error", "error": (
                "Select at least one pending assignment in study_dispatch_id or study_dispatch_ids. "
                "A mention in prose cannot bind the decision. Separate different judgments or save a "
                "working opinion with provisional=true. Pending IDs: " + ", ".join(assigned))}
    inputs = state.hook_state.get("node_inputs") or {}
    question = assessment_question(inputs)
    unverified = {}
    if disposition not in {"retain", "revise", "unresolved"}:
        unverified["disposition"] = disposition
        disposition = None
    if basis not in {"existing_evidence", "supplemented_evidence", "insufficient_evidence"}:
        unverified["basis"] = basis
        basis = None
    escalation = None
    if project_replan is not None:
        if not isinstance(project_replan, dict) or not all(
                isinstance(project_replan.get(key), str) and project_replan[key].strip()
                for key in ("reason", "acceptance")):
            return {"status": "error", "error": "Describe the project design defect and the evidence or decision that could resolve it."}
        escalation = {key: project_replan[key].strip() for key in ("reason", "acceptance")}
    source = assignment(state).get("project_replan_source")
    if source is not None:
        from shared.lib.scientific_assessments import replan_source
        try:
            source = replan_source(state, source)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        if escalation:
            return {"status": "error", "error": "Return your reassessment and any remaining limitations for this existing proposal."}
    evidence = _evidence(state, evidence_paths, artifact_ids)
    metadata = {"record": "scientific_assessment", "parent_run_id": state.parent_run_id, "session_id": state.session_id,
        "task_instance_uuid": state.task_instance_uuid, "task_contract_digest": state.task_contract_digest,
        "question": question, "disposition": disposition, "declared_basis": basis,
        "unverified_optional_observations": unverified,
        "manuscript_implications": manuscript_implications or [], "evidence_observations": evidence,
        "scientific_approval_implied": False,
        "note": "An Analysis opinion for its actual task. Existing evidence can suffice; new research is not required. Available bytes do not certify the scientific reasoning."}
    if isinstance(manuscript_case, dict):
        metadata["manuscript_case"] = manuscript_case
        if research_issues.enabled(state):
            binding, hold = research_claims.check(state, metadata)
            metadata["question_binding"] = binding
            if hold:
                # Preserve even a negative opinion, but do not make it a writing credential.
                metadata["article_hold"] = hold
    if isinstance(finding, str) and finding.strip():
        metadata["finding"] = finding.strip()
    delivered = state.hook_state.get("delivered_research_messages", {})
    if isinstance(responds_to_message_id, str) and responds_to_message_id in delivered:
        notice = delivered[responds_to_message_id]
        dispatch = notice.get("dispatch_id") if isinstance(notice, dict) else notice
        if dispatch == state.parent_dispatch_id:
            metadata["responds_to_message_id"] = responds_to_message_id
            if isinstance(notice, dict) and notice.get("text"):
                metadata["user_question"] = notice["text"]
    elif isinstance(responds_to_message_id, str) and responds_to_message_id:
        from core.research_intake import forwarded_questions_for
        notice = next((row for row in forwarded_questions_for(state) if row["id"] == responds_to_message_id), None)
        if notice:
            metadata.update(responds_to_message_id=notice["id"], user_question=notice["text"])
    if provisional is True:
        metadata["author_declared_provisional"] = True
    if inputs.get("manuscript_artifact_id"):
        metadata["manuscript_artifact_id"] = inputs["manuscript_artifact_id"]
    if state.parent_dispatch_id:
        metadata["parent_dispatch_id"] = state.parent_dispatch_id
    if direction_choice is not None:
        try:
            choice = _direction_choice(state, direction_choice)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        metadata["direction_choice"] = choice
    comparisons = state.hook_state.get("returned_study_comparisons") or {}
    from core.study_feedback import commit_action, resolve_return, validate_action
    receipts, persisted = [], []
    for dispatch in dispatches:
        receipt = resolve_return(state, dispatch)
        if receipt:
            if receipt not in persisted:
                persisted.append(receipt)
        else:
            receipt = comparisons.get(dispatch) if isinstance(dispatch, str) else None
            if receipt and (receipt.get("analysis_run_id") != state.run_id or receipt.get("task_contract_digest")):
                receipt = None
        if not receipt:
            return {"status": "error",
                    "error": "Select a comparison dispatch returned to this study session."}
        if receipt not in receipts:
            receipts.append(receipt)
    if persisted or study_action:
        try:
            if not persisted or len(persisted) != len(receipts):
                raise ValueError("Use study_action only with recorded comparison dispatches.")
            study_action = validate_action(state, persisted, study_action, provisional=provisional,
                                           disposition=disposition, basis=basis)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        if study_action:
            metadata["study_action"] = study_action
    if len(receipts) == 1:
        metadata["study_comparison_result"] = receipts[0]
    if len(receipts) > 1:
        metadata["study_comparison_results"] = receipts
    if direction_reviews is not None:
        from core.research_decisions import reviewed_outcomes

        try:
            if provisional:
                raise ValueError("Only a final opinion can review a direction.")
            metadata["direction_reviews"] = reviewed_outcomes(state, persisted, direction_reviews)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            return {"status": "error", "error": str(exc)}
    if issue_reviews and research_issues.enabled(state):
        try:
            metadata["issue_reviews"] = issue_review.bind_reviews(
                state, issue_reviews, metadata, receipts, evidence_paths)
        except (ValueError, TypeError, OSError, KeyError) as exc:
            return {"status": "error", "error": str(exc)}
    if escalation:
        metadata["project_replan"] = escalation
        metadata["review_critique_id"] = inputs.get("review_critique_id")
    if source:
        metadata["reassesses_project_replan"] = source
    name = "scientific_assessment_" + state.run_id
    previous_id = "analysis_report__" + name

    def save_report(existing=None):
        previous = state.read_artifact(previous_id)
        if (previous and true_producer(previous) == ("analysis", state.run_id)
                and previous.get("content") == assessment and (previous.get("metadata") or {}) == metadata):
            return {"id": previous_id, "path": state._artifact_display_path(state.find_artifact_path(previous_id)),
                    "version": previous["version"], "reused": True}
        if existing:
            raise ValueError("An Analysis report already adjudicated this result. Use a new revision.")
        return state.save_artifact("analysis_report", name, assessment, metadata=metadata)

    if persisted and study_action:
        try:
            saved = commit_action(state, persisted, study_action, save_report)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
    else:
        saved = save_report()
    state._reported_assessment_version = saved["version"]
    if (inputs.get("mode") == "reader_edition" and not provisional and state.project_worktree
            and inputs.get("return_artifact") == "scientific_assessment"):
        state.hook_state["reader_edit_target"] = {"path": saved["path"], "artifact_id": saved["id"],
            "version": saved["version"], "sha256": hashlib.sha256(assessment.encode()).hexdigest(),
            "finding": metadata.get("finding"), "sources": [r.get("project_path") or r.get("path")
                for r in evidence if r.get("path")]}
    if receipts and not provisional:
        adjudicated = state.hook_state.setdefault("assessed_study_dispatches", {})
        for receipt in receipts:
            adjudicated[receipt["dispatch_id"]] = {"artifact_id": saved["id"], "version": saved["version"]}
    if escalation:
        record = state.read_artifact(saved["id"])
        state.hook_state["scientific_replan_proposal"] = {
            "artifact_id": saved["id"], "version": record["version"], "content_hash": record["content_hash"]}
    else:
        state.hook_state.pop("scientific_replan_proposal", None)
    state.append_transcript("scientific_assessment_reused" if saved.get("reused") else "scientific_assessment_saved",
        artifact_id=saved["id"],
        parent_run_id=state.parent_run_id, disposition=disposition, declared_basis=basis,
        scientific_approval_implied=False)
    return {"status": "success", **saved, "assessment_available": True, "task_completion_implied": False,
        **({"article_hold": metadata["article_hold"]} if metadata.get("article_hold") else {}),
        **({"author_declared_provisional": True} if provisional is True else {}), "disposition": disposition,
        "declared_basis": basis, "evidence_observations": evidence,
        **({"direction_choice": metadata["direction_choice"]} if direction_choice is not None else {}),
        "scientific_approval_implied": False}


register_tool(ToolDefinition(
    name="report_scientific_assessment",
    result_view=HandoffView(
        fields=("status", "error", "article_hold", "id", "version", "path", "assessment_available",
                "task_completion_implied", "scientific_approval_implied", "author_declared_provisional",
                "disposition", "declared_basis", "direction_choice", "evidence_observations"),
        priority_paths=("/direction_choice/action", "/direction_choice/selected_course",
                        "/direction_choice/distinguishing_evidence",
                        "/direction_choice/decisive_premise"),
    ),
    description="Save a reasoned scientific answer to the actual task, including whether a claim can be retained, revised or remains unresolved. Use existing evidence when sufficient. If supplemental work was necessary, first obtain and interpret its actual results through normal tools; do not report a plan as executed. This optional analysis_report is an opinion, not a permit for Writing or task completion.",
    parameters_schema={"type": "object", "properties": {
        "finding": {"type": "string", "description": "Optional reader-facing finding in the user's language. Lead with the answer in one or two sentences, including the measured change and its scope. An unresolved counterexample can be the finding. Link an existing report or result with evidence_paths. Use assessment for additional reasoning when useful."},
        "responds_to_message_id": {"type": "string", "description": "Only when this analysis specifically addresses a delivered user correction, cite the message ID printed with the user's words."},
        "provisional": {"type": "boolean", "description": "Mark a current, source-based working opinion that may be updated as the assignment continues. Recording an opinion does not complete the task."},
        "assessment": {"type": "string", "description": (
            "Answer the research question and explain the decisive comparison and its limits. For measured "
            "comparisons, verify which interventions actually occurred and recompute valid counts and denominators "
            "from primary records. Distinguish an unusable comparison from evidence of a small effect. "
            "Explain how a competing interpretation changes the result. Use separate fields for sources and IDs.")},
        "disposition": {"type": "string", "description": "retain, revise or unresolved; an unknown label remains unverified without discarding the reasoning."},
        "basis": {"type": "string", "description": "existing_evidence, supplemented_evidence or insufficient_evidence. Reading archived results or deriving their implications uses existing evidence. Disclose any newly generated synthetic observations as such, even for seeded code; separate them from new empirical measurements. A label alone does not verify execution."},
        "issue_reviews": issue_review.SCHEMA,
        "manuscript_case": {
            "type": "object",
            "description": "Only for a proposed research article backed by inspected evidence. If the "
                "contribution is weak or a material gap remains, omit this and recommend investigation or a pivot.",
            "properties": {
                **research_claims.PROPERTIES,
                "claim": {"type": "string", "description": "Precise claim the evidence supports."},
                "contribution": {"type": "string", "description": "What changes relative to the closest work?"},
                "critical_tests": {"type": "string", "description": "Decisive tests, controls, failed alternatives and actual outcomes."},
                "remaining_limits": {"type": "string", "description": "Why do remaining boundaries leave the claim and contribution intact?"},
                "resolved_runs": {"type": "array", "items": {"type": "object", "properties": {
                    "run_id": {"type": "string"}, "resolution": {"type": "string", "enum": ["replaced", "irrelevant"]},
                    "basis": {"type": "string", "description": "Cite replacement evidence or show why the changed claim is independent."}},
                    "required": ["run_id", "resolution", "basis"]}},
            }, "required": ["claim", "contribution", "critical_tests", "remaining_limits"]},
        "manuscript_implications": {"type": "array", "items": {"type": "string"}},
        "evidence_paths": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
        "study_action": {"type": "string", "enum": ["continue", "retry", "revise", "exploratory", "stop"],
            "description": (
                "Decide a formal comparison. Continue requires a currently verified measurement, "
                "including a valid negative finding. Omit this field for diagnostic comparisons. "
                "These remain exploratory and cannot release or retry a test.")},
        "study_dispatch_id": {"type": "string", "description": (
            "When assigned returned comparisons, select the dispatch_id you are judging here, or use "
            "study_dispatch_ids for a joint judgment. A result identified only after return is exploratory.")},
        "study_dispatch_ids": {"type": "array", "items": {"type": "string"}, "description": "Related returned comparisons interpreted together in this opinion; cite exact dispatch IDs from this study session."},
        "direction_reviews": {"type": "array", "minItems": 1, "maxItems": 12,
            "description": "Optional interpretation of a direction prediction for each cited study dispatch. "
                           "Use only decision_id values bound before dispatch. This opinion cannot certify a forecast.",
            "items": {"type": "object", "properties": {
                "dispatch_id": {"type": "string"}, "decision_id": {"type": "string"},
                "outcome": {"type": "string", "enum": ["consistent", "contradicted", "unresolved"]},
                "reason": {"type": "string", "maxLength": 800}},
                "required": ["dispatch_id", "decision_id", "outcome", "reason"], "additionalProperties": False}},
        "direction_choice": {"type": "object", "description": "For a consequential choice of what to study next, separate from study_action on the original test. A valid negative result can motivate investigating a new lead. The caller decides whether to act.",
                             "properties": {"action": {"type": "string", "enum": list(_COURSES)},
                                            **{key: {"type": "string", "description": value} for key, value in _CHOICE_FIELDS.items()},
                                            **{k: {"type": "string", "description": v, "maxLength": 800}
                                               for k, v in _OPTIONAL_DIRECTION.items()},
                                            "history_use": {"type": "object",
                                                "description": "Optional. How did a previously inspected research_learning source affect this choice? Report even a rejection. This does not establish benefit.",
                                                "properties": {"science_id": {"type": "string"},
                                                    "response": {"type": "string", "enum": ["adopted", "modified", "rejected", "deferred"]},
                                                    "reason": {"type": "string", "maxLength": 500}},
                                                "required": ["science_id", "response", "reason"], "additionalProperties": False},
                                            "decisive_premise": {"type": "object",
                                                "description": "For a choice resting on a consequential empirical or theoretical premise, identify what the source actually identifies. Cite a short passage of the underlying calculation, observation or derivation if available; an unavailable premise can remain conditional.",
                                                "properties": {"interpretation": {"type": "string"},
                                                    "paired_measurement": PAIRED_MEASUREMENT,
                                                    "if_wrong": {"type": "string", "description": "Which choice would change, or why would it survive?"},
                                                    "source": {"type": "object", "properties": {"path": {"type": "string"},
                                                        "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
                                                        "required": ["path", "start_line", "end_line"]}},
                                                "required": ["interpretation", "if_wrong"]}},
                             "required": ["action", "selected_course", "alternative", "rationale"], "additionalProperties": False},
        "project_replan": {"type": "object", "description": "For coordinator decisions on substantive design or direction changes. In a manuscript consultation, include alongside direction_choice when correct but limited results support a more informative question requiring a new design. A reassessment of an assigned proposal returns evidence and limits directly.",
                           "properties": {"reason": {"type": "string"}, "acceptance": {"type": "string", "description": "What evidence or comparison would let Analysis adjudicate the question, or what scope decision would settle the deliverable?"}},
                           "required": ["reason", "acceptance"], "additionalProperties": False},
        "artifact_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 32}},
        }, allowed_node_types=["analysis"]), _report_scientific_assessment)
