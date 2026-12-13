"""Export a portable source index for the exact bytes of a reader's document."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
from core.secrets import is_sensitive_path
from core.tool_registry import ToolDefinition, register_tool


def assessment_source_refs(metadata):
    references = list(metadata.get("evidence_observations") or [])
    premise = (metadata.get("direction_choice") or {}).get("decisive_premise") or {}
    for key in ("source", "paired_measurement"):
        ref = premise.get(key)
        if isinstance(ref, dict) and ref.get("path"):
            references.append(ref)
    return references


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _export(state, document_path, evidence_paths):
    root = Path(state.project_worktree).resolve()
    document = resolve_tool_path(state, document_path, write=False)
    if not document.is_relative_to(root) or is_sensitive_path(document) or not document.is_file():
        raise ValueError("Select a project document")
    artifact_id = state.resolve_artifact_id(str(document))
    record = state.read_artifact(artifact_id) if artifact_id else None
    pending = state.hook_state.get("reader_edit_target") or {}
    references = []
    document_ref = {"path": document.relative_to(root).as_posix(), "sha256": _digest(document)}
    if record and record.get("metadata", {}).get("record") == "scientific_assessment":
        if record["content_hash"].removeprefix("sha256:") != document_ref["sha256"]:
            raise ValueError("The working document differs from the recorded report version")
        document_ref.update(artifact_id=artifact_id, version=record["version"])
        if record["metadata"].get("author_declared_provisional"):
            document_ref["provisional"] = True
        references.extend(assessment_source_refs(record["metadata"]))
    if (pending.get("started") and pending["path"] == document_ref["path"]
            and not pending.get("artifact_id")):
        references.extend({**row, "project_path": row["path"]} for row in pending["source_refs"])
    references.extend({"path": name} for name in evidence_paths or [])
    sources = []
    for ref in references:
        if not ref.get("path"):
            if ref.get("artifact_id"):
                sources.append({key: ref[key] for key in ("artifact_id", "version", "content_hash", "status") if key in ref})
            continue
        location = str(root / ref["project_path"]) if ref.get("project_path") else ref["path"]
        source = resolve_tool_path(state, location, write=False)
        if not source.is_relative_to(root) or is_sensitive_path(source):
            raise ValueError("Source index can only reference shareable files in this project")
        if source == document:
            continue
        row = {"path": source.relative_to(root).as_posix()}
        for key in ("start_line", "end_line"):
            if key in ref:
                row[key] = ref[key]
        if expected := ref.get("sha256"):
            row["recorded_sha256"] = expected
        if source.is_file():
            row["sha256"] = _digest(source)
            row["status"] = "changed" if expected and expected != row["sha256"] else "available"
        else:
            row["status"] = "unavailable"
        if ref.get("status") and ref["status"] != row["status"]:
            row["recorded_status"] = ref["status"]
        if row not in sources:
            sources.append(row)
    if not sources:
        raise ValueError("Provide the project files used for this document")
    inputs = state.hook_state.get("node_inputs") or {}
    work = inputs.get("writing_work") or {}
    if (state.node_type == "writing" and inputs.get("mode") == "reader_edition"
            and isinstance(work, dict) and work.get("scope") in {"standalone_document", "focused_edit"}
            and document.suffix.lower() in {".md", ".markdown", ".txt"} and not pending):
        state.hook_state["reader_edit_target"] = {**document_ref, "source_refs": sources,
                                                 "sources": [row["path"] for row in sources if row.get("path")]}
        return {"status": "success", "document_path": document_ref["path"], "reader_edit": "pending"}
    data = json.dumps({"document": document_ref, "sources": sources}, ensure_ascii=False, indent=2).encode() + b"\n"
    name = document.name + ".sources-" + hashlib.sha256(data).hexdigest()[:16] + ".json"
    output = document.with_name(name)
    if resolve_tool_path(state, str(output), write=True) != output:
        raise ValueError("Source index destination was redirected")
    # Publish complete bytes without replacing a pre-existing user file.
    with tempfile.NamedTemporaryFile(dir=output.parent) as staged:
        staged.write(data)
        staged.flush()
        try:
            os.link(staged.name, output)
        except FileExistsError:
            if output.is_symlink() or output.read_bytes() != data:
                raise ValueError("Source index destination is occupied")
    return {"status": "success", "document_path": document_ref["path"], "sources_path": output.relative_to(root).as_posix()}


async def export_document_sources(state, document_path, evidence_paths=None, **_):
    if not state.project_worktree:
        return {"status": "error", "error": "A portable source index needs a project workspace"}
    try:
        return _export(state, document_path, evidence_paths)
    except (ProjectWorkspaceError, ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


register_tool(ToolDefinition(
    name="export_document_sources",
    description="After writing the final reader document, export its separate, downloadable source index. "
                "Return both file paths. A native Analysis report already carries its observed sources. "
                "For a standalone brief supply the project files actually used. File identity does not certify a claim.",
    parameters_schema={"type": "object", "properties": {
        "document_path": {"type": "string"},
        "evidence_paths": {"type": "array", "items": {"type": "string"}, "maxItems": 32}},
        "required": ["document_path"]},
    allowed_node_types=["writing", "analysis"]), export_document_sources)


def current_reader_document(state):
    receipt = state.hook_state.get("reader_document")
    if not receipt or not state.project_worktree:
        return None
    try:
        root = Path(state.project_worktree).resolve()
        path = resolve_tool_path(state, str(root / receipt["document_path"]), write=False)
        if path.is_relative_to(root) and path.is_file() and _digest(path) == receipt["sha256"]:
            return receipt
    except (KeyError, ValueError, OSError, ProjectWorkspaceError):
        return None
    return None


async def publish_reader_copy(state, content, finding=None, **_):
    """Publish the author's clean-context turn at its original file identity."""
    target = state.hook_state.get("reader_edit_target") or {}
    if not target.get("started") or not isinstance(content, str) or not content.strip():
        return {"status": "error", "error": "This tool publishes a nonempty document from the active reader edit."}
    limit = target.get("character_limit")
    size = sum(not c.isspace() for c in content)
    if limit and size > limit:
        return {"status": "revise", "error": f"The whole brief contains {size} non-whitespace characters. "
                f"Write the reader's answer within {limit}. The source index is already a separate deliverable."}
    root = Path(state.project_worktree).resolve()
    document = resolve_tool_path(state, str(root / target["path"]), write=False)
    if not document.is_file() or _digest(document) != target["sha256"]:
        state.hook_state.pop("reader_edit_target", None)
        return {"status": "error", "error": "The draft changed during editing. Reopen the current document."}
    for name, digest in target.get("source_versions", {}).items():
        source = resolve_tool_path(state, str(root / name), write=False)
        if not source.is_file() or _digest(source) != digest:
            state.hook_state.pop("reader_edit_target", None)
            return {"status": "error", "error": f"Evidence changed during editing: {name}. Reopen the current sources."}
    if target.get("artifact_id"):
        record = state.read_artifact(target["artifact_id"])
        if not record or record["version"] != target["version"] or record["content_hash"] != target["sha256"]:
            state.hook_state.pop("reader_edit_target", None)
            return {"status": "error", "error": "The source report version changed during editing."}
        metadata = dict(record["metadata"])
        if isinstance(finding, str) and finding.strip():
            metadata["finding"] = finding.strip()
        if record["content"] != content or metadata != record["metadata"]:
            saved = state.save_artifact("analysis_report", record["name"], content, metadata=metadata)
            state._reported_assessment_version = saved["version"]
    else:
        from shared.tools.builtin import _write_file
        written = await _write_file(state, str(document), content)
        if written.get("status") != "success":
            return written
    result = await export_document_sources(state, str(document))
    response = {"status": "success", "document_path": target["path"]}
    if target.get("artifact_id"):
        current = state.read_artifact(target["artifact_id"])
        response["assessment_ref"] = {"artifact_id": target["artifact_id"], "version": current["version"],
                                      "content_hash": current["content_hash"]}
    if result.get("sources_path"):
        response["sources_path"] = result["sources_path"]
    else:
        response["sources_unavailable"] = result.get("error")
    state.hook_state.pop("reader_edit_target", None)
    state.hook_state["reader_document"] = {**response, "sha256": _digest(document)}
    return response

async def _publish_checked_copy(state, content, **_):
    target = state.hook_state.get("reader_edit_target") or {}
    if not target.get("checking_sources"):
        return {"status": "error", "error": "No source-checked document is awaiting publication"}
    return await publish_reader_copy(state, content)


register_tool(ToolDefinition(
    name="publish_reader_copy",
    description="Save the complete reader-facing text after checking the assigned evidence. Only content is delivered.",
    parameters_schema={"type": "object", "properties": {"content": {"type": "string", "minLength": 1}},
                       "required": ["content"]},
    allowed_node_types=["writing", "analysis"]), _publish_checked_copy)
