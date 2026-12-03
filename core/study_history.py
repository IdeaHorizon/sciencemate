"""Scientific scope and chronology from the existing versioned artifact ledger."""
from __future__ import annotations

import hashlib
from typing import Any

from core.artifact_provenance import is_imported
from core.task_contract import ASSIGNMENT_EXACT, assignment_for_state

from shared.lib.artifact_policy import POLICY

PLAN_TYPES = frozenset(kind for kind, policy in POLICY.items() if policy.get("study_plan"))


def study_version(artifact_id: str, record: dict) -> dict:
    """Separate a platform observation from the authors' statements about prior events."""
    meta = record.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    body = record.get("content")
    digest = record.get("content_hash")
    matches = isinstance(body, str) and hashlib.sha256(body.encode()).hexdigest() == digest
    return {
        "artifact_id": artifact_id, "version": record.get("version"), "sha256": digest,
        "body_matches_version": matches,
        "platform_recorded_at": record.get("created_at"),
        "local_version_pinned_at": meta.get("frozen_at") if meta.get("frozen") else None,
        "origin": "imported" if is_imported(record) else (record.get("provenance") or {}).get("kind", "unknown"),
        "amends_version": (record.get("amendment") or {}).get("from_version"),
        "test_recorded_at_pin": meta.get("selected_test") if meta.get("frozen") else None,
        "source_declarations": {key: meta[key] for key in
                                ("test_scope", "prior_data_access", "registration_reference", "analysis_rule",
                                 "protocol_source_path", "source_sha256")
                                if meta.get(key)},
    }


def pinned_protocol(state: Any, selector: dict) -> tuple[str, dict] | None:
    aid = str(selector.get("artifact_id") or "")
    if not aid or not selector.get("version") or not selector.get("sha256"):
        return None
    for record in state.artifact_versions(aid):
        if (record.get("type") == "pre_registration"
                and str(record.get("version")) == str(selector["version"])
                and record.get("content_hash") == selector["sha256"]
                and (record.get("metadata") or {}).get("frozen")
                and study_version(aid, record)["body_matches_version"]):
            return aid, record
    return None


def assigned_protocol(state: Any) -> tuple[str, dict] | None:
    """Resolve this task's exact selection, including historical amendments."""
    revision, kind = assignment_for_state(state)
    if kind != ASSIGNMENT_EXACT or revision is None:
        return None
    assignment = revision.assignment
    return pinned_protocol(state, {"artifact_id": assignment.artifact_id, "version": assignment.version,
                                   "sha256": assignment.content_hash})


def history_index(state: Any) -> list[dict]:
    """Metadata for review snapshots. Imported raw files remain in their own evidence manifest."""
    result = []
    for kind in sorted(PLAN_TYPES):
        for item in state.list_artifacts(kind):
            aid = item["id"]
            result.extend(study_version(aid, record) for record in state.artifact_versions(aid))
    return result


def protocol_for_analysis(state: Any) -> dict | None:
    """Use the assigned version, or this author's own draft for feedback on work in progress."""
    bound = assigned_protocol(state)
    if bound:
        return bound[1]
    own = [r for entry in state.list_artifacts("pre_registration")
           if (r := state.read_artifact(entry["id"])) and
           r.get("produced_by_run_id") == getattr(state, "run_id", None)]
    return own[0] if len(own) == 1 else None


def working_study_scope(state: Any) -> str:
    project = getattr(state, "project_id", None)
    session = getattr(state, "session_id", None)
    return f"{project}/{session}" if project and session else str(project or session or state.run_id)
