"""Persist requested Data deliveries; direct read-only answers need no registration."""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from core.loop_hooks import LoopHook, register_loop_hook
from core.tool_registry import ToolDefinition, register_tool


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def deliver_data(state: Any, files: list[str] | None = None, summary: str = "",
                       findings: list[str] | None = None, outcome: str = "success",
                       delivery_kind: str | None = None, dispatch_feedback: str = "", **_: Any) -> dict:
    """Copy available files and write a manifest plus dataset/document record.

    This is persistent publication, including when files name unchanged originals.
    Read-only queries should answer directly instead of calling this writer.
    """
    from core.ledger import sha256_text
    from core.project_workspace import ProjectWorkspaceError, working_directory
    from core.secrets import is_sensitive_path
    from core.task_outcome import record_task_outcome
    from shared.tools.builtin import _resolve_path
    from nodes.data.workspace import require_writable_output

    from shared.lib.data_handoff_contract import (
        DELIVERY_KINDS,
        build_delivery_receipt,
        extract_request_envelope,
    )

    if outcome not in {"success", "partial", "failed"}:
        return {"status": "error", "error": "outcome must be success, partial or failed"}
    if delivery_kind is not None and delivery_kind not in DELIVERY_KINDS:
        return {"status": "error", "error": f"delivery_kind must be one of {sorted(DELIVERY_KINDS)}"}
    workspace = working_directory(state).resolve()
    project = getattr(state, "project_worktree", None)
    roots = [Path(state.root).resolve(), workspace]
    if project:
        roots.append(Path(project).resolve())
    destination = workspace / "deliveries" / hashlib.sha256(state.run_id.encode()).hexdigest()[:16]
    if not destination.resolve(strict=False).is_relative_to(workspace):
        return {"status": "error", "error": "Delivery directory escapes Data's workspace"}
    require_writable_output(state, destination)
    destination.mkdir(parents=True, exist_ok=True)
    materialized, missing = [], []
    for raw in dict.fromkeys(files or []):
        try:
            source = _resolve_path(state, raw).resolve()
        except ProjectWorkspaceError:
            missing.append(f"Not an accessible project/run output: {raw}")
            continue
        denied = is_sensitive_path(source)
        if denied or not any(source.is_relative_to(root) for root in roots):
            missing.append(f"Not an accessible project/run output: {raw}")
            continue
        if not source.is_file():
            missing.append(f"File not available: {raw}")
            continue
        digest = _sha(source)
        target = destination / f"{digest[:16]}_{source.name}"
        if not target.resolve().is_relative_to(destination.resolve()):
            missing.append(f"Delivery target escapes its directory: {raw}")
            continue
        require_writable_output(state, target)
        if target != source and (not target.is_file() or _sha(target) != digest):
            shutil.copyfile(source, target)
        if _sha(source) != digest or _sha(target) != digest:
            missing.append(f"File changed during delivery: {raw}")
            continue
        materialized.append({"path": str(target), "sha256": digest, "bytes": target.stat().st_size,
                             "source_path": str(source), "verification": "unverified"})
    prepared = state.hook_state.get("_data_initial_mesh_receipt") or {}
    reviews = {}
    solid = prepared.get("solid")
    if solid and prepared.get("dispatch_id") == state.parent_dispatch_id:
        delivered = {item["source_path"]: item["sha256"] for item in materialized}
        expected = prepared["source_sha256"]
        if expected.items() <= delivered.items():
            source = solid["measurement_source"]
            reviews[source["path"]] = {"status": "measured", "file_sha256": source["sha256"], **solid}
        elif expected.items() & delivered.items():
            missing.append("Deliver the matching mesh and measurement report together, or recheck the revised pair.")
    observations = [str(f) for f in findings or []] + missing
    dispatch_feedback = str(dispatch_feedback or "").strip()[:500]
    if dispatch_feedback:
        observations.append(dispatch_feedback)
    if missing:
        outcome = "partial" if materialized else "failed"
    node_inputs = state.hook_state.get("node_inputs") or {}
    envelope = extract_request_envelope(node_inputs)
    handoff_receipt = build_delivery_receipt(
        envelope=envelope,
        child_run_id=str(getattr(state, "run_id", "") or ""),
        outcome=outcome,
        files=materialized,
        missing_files=missing,
        requested_delivery_kind=delivery_kind,
        summary=summary,
    )
    effective_outcome = outcome
    if envelope is not None and not handoff_receipt["satisfies_formal_spec"] and effective_outcome == "success":
        # Non-materialized handoff (schema_only / acquisition_plan / partial) must not
        # masquerade as a satisfied formal dataset delivery (#1189, #1096).
        effective_outcome = "partial" if materialized else "failed"
    payload = {
        "schema_version": 1, "record": "data_file_delivery", "request": node_inputs,
        "summary": summary, "files": materialized, "findings": observations,
        "quality_status": "unverified", "task_outcome": effective_outcome,
        "delivery_kind": handoff_receipt["delivery_kind"],
        "satisfies_formal_spec": handoff_receipt["satisfies_formal_spec"],
        "data_handoff": handoff_receipt,
        "note": "Files and byte hashes are observed; scientific checks are not certified by publication.",
    }
    if reviews:
        payload["mesh_reviews"] = reviews
    manifest = destination / "manifest.json"
    if not manifest.resolve(strict=False).is_relative_to(destination.resolve()):
        return {"status": "error", "error": "Delivery manifest escapes its directory"}
    require_writable_output(state, manifest)
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    manifest.write_text(content + "\n", encoding="utf-8")
    artifact_type = "dataset" if materialized else "preprocessing_document"
    artifact = state.save_artifact(artifact_type, f"data_delivery_{state.run_id}",
        content, metadata={
            "format": "json", "record": "data_file_delivery", "schema_version": 1,
            "files": materialized, "manifest_path": str(manifest),
            "quality_status": "unverified",
            "delivery_complete": handoff_receipt["satisfies_formal_spec"],
            "delivery_kind": handoff_receipt["delivery_kind"],
            "satisfies_formal_spec": handoff_receipt["satisfies_formal_spec"],
            "data_handoff": handoff_receipt,
            "task_outcome": effective_outcome, "deliverable": True,
        })
    projection_error = artifact.get("deliverable_projection_error")
    if projection_error:
        observations.append(projection_error)
        if effective_outcome == "success":
            effective_outcome = "partial"
    state.hook_state["data_delivery"] = {
        "artifact_id": artifact["id"], "outcome": effective_outcome,
        "delivery_kind": handoff_receipt["delivery_kind"],
        "satisfies_formal_spec": handoff_receipt["satisfies_formal_spec"],
        "data_handoff": handoff_receipt,
        "files": materialized, "manifest_path": str(manifest),
    }
    record_task_outcome(
        state,
        effective_outcome,
        detail=summary or f"Data delivery ({handoff_receipt['delivery_kind']})",
        reported_by="deliver_data",
        findings={
            "counts": {"files": len(materialized), "missing_files": len(missing), "findings": len(observations)},
            "example": observations[0], "artifact_id": artifact["id"], "field": "/findings",
        } if observations else None,
    )
    if (dispatch_feedback and effective_outcome == "success" and handoff_receipt["satisfies_formal_spec"]
            and handoff_receipt["delivery_kind"] == "dataset_materialized"):
        report = manifest.relative_to(project) if project and manifest.is_relative_to(project) else manifest
        state.hook_state["node_task_outcome"].update(
            dispatch_action="review_scope", artifact_id=artifact["id"],
            dispatch_feedback={"reason": dispatch_feedback, "audit_ref": report.as_posix()})
        if reviews and not envelope:
            state.hook_state["node_task_outcome"]["redispatch_required"] = False
    state.append_transcript(
        "data_files_delivered",
        artifact_id=artifact["id"],
        version=artifact["version"], content_hash=sha256_text(content),
        files=len(materialized),
        outcome=effective_outcome,
        delivery_kind=handoff_receipt["delivery_kind"],
        satisfies_formal_spec=handoff_receipt["satisfies_formal_spec"],
        quality_status="unverified",
    )
    return {
        **({"status": "error", "error": projection_error}
           if projection_error else {"status": "success"}),
        "artifact": artifact, "files": materialized,
        "manifest_path": str(manifest), "findings": observations,
        "task_outcome": effective_outcome,
        "delivery_kind": handoff_receipt["delivery_kind"],
        "satisfies_formal_spec": handoff_receipt["satisfies_formal_spec"],
        "data_handoff": handoff_receipt,
        "quality_status": "unverified",
    }


async def _report_missing_delivery(ctx, loop_result=None):
    if ctx.state.hook_state.get("data_delivery"):
        return
    inputs = ctx.state.hook_state.get("node_inputs") or {}
    if inputs.get("operation") == "freeze_artifact" and inputs.get("artifact_id"):
        head = ctx.state.artifact_head(str(inputs["artifact_id"]))
        if head is not None and head.frozen and head.frozen_version == head.version:
            from core.task_outcome import record_task_outcome
            # This is a record operation, not generation or scientific approval.
            ctx.state.hook_state["data_delivery"] = {"artifact_id": inputs["artifact_id"],
                "outcome": "success", "operation": "freeze_artifact", "files": []}
            record_task_outcome(ctx.state, "success", detail="The requested existing record is frozen.",
                                reported_by="data_delivery_observation")
            return
    # Absence of a registration is an observation, not evidence that the actual
    # task failed. In particular, an inspection may need only the final answer.
    ctx.state.hook_state["data_delivery_observation"] = {"registered": False,
        "quality_status": "unverified", "files": [],
        "note": "No explicit delivery was registered; existing outputs remain available."}
    ctx.state.append_transcript("data_delivery_not_registered", quality_status="unverified")


register_tool(ToolDefinition(
    name="deliver_data",
    description="Persist a requested file or report delivery: copies supplied files into Data's delivery directory and writes manifest.json plus a dataset record (or preprocessing_document with no materialized files). This creates files even when inputs already exist; it is not a link-only return. For read-only queries or checks requesting no new files/dataset records, answer directly and do not call this tool. Hashes verify bytes, not science; quality remains unverified and missing files stay partial/failed.",
    parameters_schema={"type": "object", "properties": {
        "files": {"type": "array", "items": {"type": "string"},
                  "description": "Available files to copy into this requested persistent delivery; passing original inputs creates copies, not just source links."},
        "summary": {"type": "string", "description": "Summary saved in the persistent delivery manifest and record; ordinary read-only answers do not need this tool."},
        "findings": {"type": "array", "items": {"type": "string"},
                     "description": "Lead with the most consequential observation and its source location, including on a successful delivery."},
        "outcome": {"type": "string", "enum": ["success", "partial", "failed"]},
        "dispatch_feedback": {"type": "string",
            "description": "Optional objection to a caller-added requirement. Cite the user scope and file evidence. Real defects and mandatory checks still require repair."},
        "delivery_kind": {
            "type": "string",
            "enum": [
                "dataset_materialized",
                "partial_dataset",
                "schema_only",
                "acquisition_plan",
                "needs_input",
                "externally_blocked",
                "fatal",
            ],
            "description": "Typed delivery classification (mechanically verified against actual files; dataset_materialized requires materialized files with zero missing items).",
        }},
        "required": ["summary"]}, allowed_node_types=["data"]), deliver_data)

register_loop_hook(LoopHook(name="data_delivery_observation",
    description="Record real delivery absence honestly, without a finish veto or a model retry.",
    on_end=_report_missing_delivery))
