"""Scientific scope and chronology from the existing versioned artifact ledger."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from core.artifact_provenance import is_imported, true_producer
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
    observed = {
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
    if record.get("type") == "prospective_test" and matches:
        try:
            test = json.loads(body)
        except ValueError:
            test = None
        if isinstance(test, dict):
            observed["test_for_protocol"] = {key: test[key] for key in
                ("prereg", "test_id", "test_scope", "analysis_rule", "prior_result_access",
                 "prior_data_access", "prior_results", "registration_reference",
                 "goal_sources", "goal_digest") if key in test}
    if record.get("type") == "research_plan":
        observed["plan_revision"] = meta.get("plan_revision") or {"kind": "unclassified"}
    return observed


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


def _review_has_observations(opinion: dict) -> bool:
    """Evidence of reported review coverage; a verdict or a summary alone has no scope."""
    if not isinstance(opinion.get("summary"), str) or not opinion["summary"].strip():
        return False
    if isinstance(opinion.get("review_scope"), str) and opinion["review_scope"].strip():
        return True
    fields = {"concerns": ("description", "basis", "impact"),
              "final_claim_checks": ("rationale",), "question_findings": ("finding", "reason")}
    return any(isinstance(row, dict) and any(isinstance(row.get(key), str) and row[key].strip() for key in keys)
               for group, keys in fields.items() if isinstance(opinion.get(group), list) for row in opinion[group])


def _change_kind(row: dict, previous: dict) -> str:
    if row.get("sha256") and row["sha256"] == previous.get("sha256"):
        return "same_body"
    change = (row.get("metadata") or {}).get("plan_revision") or {}
    if (isinstance(change, dict) and change.get("kind") in ("design", "editorial") and previous.get("sha256")
            and change.get("previous_sha256") == previous["sha256"]
            and change.get("previous_version") == previous.get("version")
            and isinstance(change.get("declared_reason"), str) and change["declared_reason"].strip()
            and not is_imported(row) and true_producer(row)[0] == "analysis"):
        return change["kind"]
    return "unclassified"


def _direct_plan_reviews(visible, artifact_id, versions):
    reports = {}
    for store, report in visible.values():
        if report.artifact_type != "review_critique":
            continue
        for row in reversed(report.saves):
            meta = row.get("metadata") or {}
            subject = meta.get("review_subject")
            node, run = true_producer(row)
            if (node != "_reviewer" or not run or is_imported(row) or reports.get(run, {}).get("covered")
                    or not isinstance(subject, dict) or subject.get("artifact_type") != "research_plan"
                    or subject.get("artifact_id") != artifact_id or meta.get("artifact_under_review") != artifact_id
                    or type(subject.get("version")) is not int):
                continue
            reviewed = versions.get(subject["version"])
            if not reviewed or not reviewed.get("sha256") or reviewed["sha256"] != subject.get("content_hash"):
                continue
            # Only inspect bytes for reports on these exact plan revisions. Rematerializing
            # unrelated historical reviews can involve Git and entire scientific artifacts.
            try:
                opinion = json.loads(store.body_for_save(report, row) or "")
            except ValueError:
                continue
            if (not isinstance(opinion, dict) or opinion.get("_composed_by") != "compose_review_critique"
                    or opinion.get("review_subject") != subject):
                continue
            covered = not meta.get("review_incomplete") and _review_has_observations(opinion)
            reports[run] = {"run_id": run, "artifact_id": report.artifact_id, "version": int(row.get("version") or 1),
                            "plan_version": subject["version"], "covered": covered}
    return reports


def plan_iteration_history(state: Any, artifact_id: str, version: int) -> dict:
    """Observed registrations and independent reports on this exact plan through this version."""
    from collections import Counter

    visible = {}
    for store in state._stores():
        for aid, head in store.heads().items():
            if head.artifact_type in {"research_plan", "review_critique"}:
                visible.setdefault(aid, (store, head))
    if artifact_id not in visible:
        artifact_id = state.resolve_artifact_id(artifact_id)
    if artifact_id not in visible:
        return {"status": "unavailable", "reason": "The selected plan is no longer visible in the ledger."}
    plan = visible[artifact_id][1]
    versions = {index: row for row in plan.saves if (index := int(row.get("version") or 1)) <= version}
    changes = Counter(_change_kind(row, versions.get(index - 1, {}))
                      for index, row in versions.items() if index != 1)
    reports = _direct_plan_reviews(visible, artifact_id, versions)
    covered = sum(report["covered"] for report in reports.values())
    return {
        "scope": {"artifact_id": artifact_id, "through_plan_version": version,
                  "reviews": "Currently visible authentic reports directly bound to these plan versions."},
        "registered_versions": len(versions),
        "author_declared_design_changes": changes["design"],
        "author_declared_editorial_changes": changes["editorial"],
        "same_body_registrations": changes["same_body"],
        "unclassified_revisions": changes["unclassified"],
        "native_review_runs": len(reports),
        "completed_review_runs_with_reported_coverage": covered,
        "review_runs_with_unverified_coverage": len(reports) - covered,
        "review_examples": list(reports.values())[:3],
        "draft_saves": {"count": None, "event": "plan_draft_saved",
                        "scope": "Run-scoped draft events carry no registered plan ID."},
    }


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
