"""Save an Analysis opinion and its actual evidence, without issuing approval."""
from __future__ import annotations

import hashlib

from core.artifact_provenance import true_producer
from core.project_workspace import resolve_tool_path
from core.secrets import is_sensitive_path
from core.tool_registry import ToolDefinition, register_tool


def _evidence(state, paths, artifact_ids):
    observations = []
    for value in paths or []:
        try:
            path = resolve_tool_path(state, value, write=False)
            if is_sensitive_path(path):
                raise ValueError("Sensitive evidence path")
            size = path.stat().st_size
            row = {"path": str(path), "bytes": size, "status": "available"}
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
            "content_hash": record.get("content_hash"), "producer": true_producer(record),
            "status": "available"})
    return observations


async def _report_scientific_assessment(state, assessment, disposition="unresolved",
        basis="insufficient_evidence", manuscript_implications=None,
        evidence_paths=None, artifact_ids=None, **_):
    if not isinstance(assessment, str) or not assessment.strip():
        return {"status": "error", "error": "Provide the actual scientific reasoning, including its limits."}
    inputs = state.hook_state.get("node_inputs") or {}
    question = inputs.get("task") or inputs.get("research_question") or inputs.get("scientific_issue")
    unverified = {}
    if disposition not in {"retain", "revise", "unresolved"}:
        unverified["disposition"] = disposition
        disposition = None
    if basis not in {"existing_evidence", "supplemented_evidence", "insufficient_evidence"}:
        unverified["basis"] = basis
        basis = None
    evidence = _evidence(state, evidence_paths, artifact_ids)
    metadata = {"record": "scientific_assessment", "parent_run_id": state.parent_run_id,
        "task_instance_uuid": state.task_instance_uuid, "task_contract_digest": state.task_contract_digest,
        "question": question, "disposition": disposition, "declared_basis": basis,
        "unverified_optional_observations": unverified,
        "manuscript_implications": manuscript_implications or [], "evidence_observations": evidence,
        "scientific_approval_implied": False,
        "note": "An Analysis opinion for its actual task. Existing evidence can suffice; new research is not required. Available bytes do not certify the scientific reasoning."}
    saved = state.save_artifact("analysis_report", "scientific_assessment_" + state.run_id,
        assessment, metadata=metadata)
    state.append_transcript("scientific_assessment_saved", artifact_id=saved["id"],
        parent_run_id=state.parent_run_id, disposition=disposition, declared_basis=basis,
        scientific_approval_implied=False)
    return {"status": "success", **saved, "disposition": disposition,
        "declared_basis": basis, "evidence_observations": evidence,
        "scientific_approval_implied": False}


register_tool(ToolDefinition(
    name="report_scientific_assessment",
    description="Save a reasoned scientific answer to the actual task, including whether a claim can be retained, revised or remains unresolved. Use existing evidence when sufficient. If supplemental work was necessary, first obtain and interpret its actual results through normal tools; do not report a plan as executed. This optional analysis_report is an opinion, not a permit for Writing or task completion.",
    parameters_schema={"type": "object", "properties": {
        "assessment": {"type": "string", "description": "For each disputed inference, distinguish the measurement from the rule used to interpret it. Identify the original location, population and direction of an explicit rule. If inferred, state what changes under the other plausible reading and which evidence could distinguish them."},
        "disposition": {"type": "string", "description": "retain, revise or unresolved; an unknown label remains unverified without discarding the reasoning."},
        "basis": {"type": "string", "description": "existing_evidence, supplemented_evidence or insufficient_evidence; a declared description, never proof that work executed."},
        "manuscript_implications": {"type": "array", "items": {"type": "string"}},
        "evidence_paths": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
        "artifact_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 32}},
        "required": ["assessment"]}, allowed_node_types=["analysis"]), _report_scientific_assessment)
