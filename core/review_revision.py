"""Evidence-bound revision dialogue inside an ordinary native review.

These bindings say which issue, author response and files were assessed. They
do not establish the truth of the reviewer's scientific judgment.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

MEASUREMENT_FIELDS = ("group", "metric", "unit", "value")
COMPARISON_FIELDS = (*MEASUREMENT_FIELDS, "baseline", "calculation")
DISPOSITIONS = ("maintained", "resolved", "withdrawn", "unverified")
CLAIM_STATUSES = ("supported", "contradicted", "unverified", "out_of_scope")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _record(state: Any, artifact_id: str, version: int | None = None) -> dict:
    from core.ledger import sha256_text

    read = getattr(state, "read_deposited_artifact", state.read_artifact)
    record = read(artifact_id)
    if version is not None and (record or {}).get("version") != version:
        one_version = getattr(state, "artifact_version", None)
        record = (one_version(artifact_id, version) if callable(one_version)
                  else next((row for row in state.artifact_versions(artifact_id)
                             if row.get("version") == version), None))
    if not record or record.get("content_hash") != sha256_text(record.get("content") or ""):
        raise ValueError(f"Missing or changed artifact bytes: {artifact_id}")
    return {**record, "id": artifact_id}


def native_critique(state: Any, artifact_id: str, version: int | None = None, *,
                    allow_project_manuscript: bool = False) -> tuple[dict, dict]:
    from core.artifact_provenance import true_producer

    record = _record(state, artifact_id, version)
    if record.get("type") != "review_critique" or true_producer(record)[0] != "_reviewer":
        raise ValueError("Previous review must be an actual native reviewer critique")
    try:
        payload = json.loads(record["content"])
    except (TypeError, ValueError) as exc:
        raise ValueError("Previous native review has invalid content") from exc
    if not isinstance(payload, dict):
        raise ValueError("Previous native review must contain an object")
    metadata = record.get("metadata") or {}
    subject = payload.get("review_subject") or {}
    project_review = allow_project_manuscript and metadata.get("source_node_type") == "_project"
    if (not isinstance(subject, dict) or payload.get("_composed_by") != "compose_review_critique"
            or (metadata.get("source_node_type") != "writing" and not project_review)
            or metadata.get("review_subject") != subject
            or metadata.get("artifact_under_review") != subject.get("artifact_id")
            or metadata.get("manuscript_scope") != payload.get("manuscript_scope")):
        raise ValueError("Previous critique is not bound to a native Writing review subject")
    previous_subject = _record(state, subject.get("artifact_id") or "", subject.get("version"))
    if previous_subject.get("type") != "manuscript" or previous_subject["content_hash"] != subject.get("content_hash"):
        raise ValueError("Previous review subject does not match its immutable content binding")
    if project_review:
        scope = payload.get("manuscript_scope") or {}
        if (not isinstance(scope, dict) or type(subject.get("version")) is not int
                or true_producer(previous_subject)[0] != "writing" or not state.session_id
                or scope.get("session_id") != state.session_id or scope.get("project_id") != state.project_id
                or (previous_subject.get("metadata") or {}).get("manuscript_scope") != scope):
            raise ValueError("Project opinion does not address this session's native Writing manuscript")
    return record, payload


def concern_rows(payload: dict) -> list[dict]:
    """Old critiques without IDs retain a stable mapping within their own body."""
    rows = []
    used = set()
    for number, raw in enumerate(payload.get("concerns") or [], 1):
        if not isinstance(raw, dict):
            continue
        identifier = str(raw.get("concern_id") or f"C{number}")
        if identifier in used:
            identifier = f"C{number}"
        used.add(identifier)
        rows.append({**raw, "concern_id": identifier,
                     "severity": str(raw.get("severity") or "").lower(), "prior_index": number - 1,
                     "concern_hash": _digest(raw)})
    return rows


def carry_unassessed_concerns(context: dict, concerns: list[dict], assessments: list[dict]) -> list[dict]:
    """Preserve unresolved prior major issues without inventing a new opinion.

    IDs are local to a critique. A new C1 must not hide a different old C1;
    the complete prior stamp and concern hash retain that distinction.
    """
    rows = [dict(row) for row in concerns if isinstance(row, dict)]
    dispositions = {row.get("prior_concern_id"): row.get("disposition") for row in assessments}
    used = {row.get("concern_id") for row in rows}
    prior = context.get("prior_critique")
    required = set(context.get("required_concern_ids") or [])
    for old in context.get("prior_concerns") or []:
        identifier = old["concern_id"]
        disposition = dispositions.get(identifier)
        if identifier not in required and not old.get("contradicted_claim"):
            continue
        if disposition in {"resolved", "withdrawn"}:
            continue
        origin = {"prior_critique": prior, "prior_concern_id": identifier,
                  "prior_concern_hash": old["concern_hash"]}
        if any(row.get("revision_origin") == origin for row in rows):
            continue
        carried = {key: value for key, value in old.items()
                   if key not in {"concern_id", "concern_hash", "prior_index"}}
        new_id = identifier if identifier not in used else identifier + "_prior_" + _digest(origin)[:12]
        used.add(new_id)
        carried.update(concern_id=new_id, revision_origin=origin,
                       revision_disposition="unverified", unassessed_in_current_review=True)
        if context.get("schema_version") == 2 and disposition:
            carried.update(revision_disposition=disposition, unassessed_in_current_review=False)
        rows.append(carried)
    return rows


def _validated_context(state: Any, subject: dict, ancestry: tuple = ()) -> dict:
    context = (subject.get("metadata") or {}).get("revision_context") or {}
    stamp = context.get("prior_critique")
    if not stamp:
        return context
    identity = (stamp.get("artifact_id"), stamp.get("version"), stamp.get("content_hash"))
    if identity in ancestry or len(ancestry) >= 128:
        raise ValueError("Cyclic or excessively deep native review dialogue")
    record, payload = native_critique(state, stamp.get("artifact_id") or "", stamp.get("version"))
    rows = _effective_concern_rows(state, record, payload, ancestry + (identity,),
                                   include_contradictions=context.get("schema_version") == 2)
    required = [row["concern_id"] for row in rows if row.get("severity") in {"critical", "major"}]
    if (record["content_hash"] != stamp.get("content_hash") or rows != context.get("prior_concerns")
            or required != context.get("required_concern_ids")):
        raise ValueError("Revision context does not match the actual previous native critique")
    return context


def _effective_concern_rows(state: Any, record: dict, payload: dict, ancestry: tuple = (), *,
                            include_contradictions=False) -> list[dict]:
    # Old r2 critiques may record missing_required but no concerns at all.
    # Recover only from their actual immutable review subject and authenticated
    # ancestry, never from an editable convenience report or a model's IDs.
    subject_stamp = payload.get("review_subject") or {}
    subject = _record(state, subject_stamp.get("artifact_id") or "", subject_stamp.get("version"))
    context = _validated_context(state, subject, ancestry)
    rows = carry_unassessed_concerns(context, payload.get("concerns") or [],
                                    (payload.get("revision_review") or {}).get("assessments") or [])
    if include_contradictions:
        # Some reviews record a source-backed contradiction only under claim
        # checks. Give that exact observation an address in the existing rebuttal
        # dialogue. An unrelated subsequent review cannot silently retire it.
        rows = with_contradicted_claims(record, payload, rows)
    return concern_rows({"concerns": rows})



def with_contradicted_claims(record: dict, payload: dict, concerns: list[dict]) -> list[dict]:
    """Address the same native contradiction identically in review and Analysis."""
    rows = list(concerns)
    existing = {row.get("contradicted_claim", {}).get("finding_key") for row in rows
                if isinstance(row.get("contradicted_claim"), dict)}
    used = {row.get("concern_id") for row in rows}
    for check in payload.get("final_claim_checks") or []:
        if (not isinstance(check, dict) or check.get("status") != "contradicted"
                or not all(check.get(k) for k in ("references", "target_id", "target_sha256", "rationale"))):
            continue
        key = _digest([check["target_id"], check["target_sha256"], check["rationale"], check["references"]])
        if key in existing:
            continue
        identifier = "claim_" + key[:16]
        while identifier in used:
            identifier += "_finding"
        used.add(identifier)
        existing.add(key)
        rows.append({"concern_id": identifier, "title": check["rationale"],
                     "contradicted_claim": {"finding_key": key, "critique_id": record["id"],
                         "critique_version": record["version"], "critique_hash": record["content_hash"],
                         "target_id": check["target_id"], "target_sha256": check["target_sha256"],
                         "location": check.get("location")}})
    return rows


def _project_path(state: Any, raw: str, *, allow_library: bool = False) -> Path:
    from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
    from core.secrets import is_sensitive_path

    try:
        path = resolve_tool_path(state, raw).resolve()
    except ProjectWorkspaceError as exc:
        raise ValueError(str(exc)) from exc
    root = Path(getattr(state, "project_worktree", None) or state.root).resolve()
    if not path.is_relative_to(root):
        from core.paths import literature_papers_dir
        if not allow_library or not path.is_relative_to(literature_papers_dir().resolve()):
            raise ValueError("Review source must remain inside the project or its authorised shared paper library; responses stay project-local")
    denied = is_sensitive_path(path)
    if denied:
        raise ValueError(denied)
    if not path.is_file():
        raise ValueError(f"Review evidence/response file missing: {raw}")
    return path


def capture_references(state: Any, references: list[dict] | None) -> list[dict]:
    """Bind real source bytes, not an author's or reviewer's verification label."""
    from core.review_reuse import _file_hash

    checked = []
    for reference in references or []:
        if not isinstance(reference, dict) or bool(reference.get("path")) == bool(reference.get("artifact_id")):
            raise ValueError("Each review reference needs exactly one project path or artifact_id")
        location = str(reference.get("location") or "").strip()
        if reference.get("artifact_id"):
            record = _record(state, str(reference["artifact_id"]))
            bound = {"artifact_id": record["id"], "version": record["version"],
                     "content_hash": record["content_hash"], "location": location,
                     "artifact_type": record.get("type"),
                     "historical_review": record.get("type") == "review_critique"}
        else:
            path = _project_path(state, str(reference["path"]), allow_library=True)
            bound = {"path": str(path), "sha256": _file_hash(path), "location": location}
        # A supplied pin describes what the reviewer saw, even if the source
        # was replaced *before* submission. Never restamp it with new bytes.
        for field in ("version", "content_hash", "sha256"):
            if field in reference and (field not in bound or type(reference[field]) is not type(bound[field])
                                       or reference[field] != bound[field]):
                raise ValueError(f"Review reference {field} does not match the current source")
        if "comparison" in reference:
            comparison = reference["comparison"]
            if (not location or not isinstance(comparison, dict)
                    or not set(MEASUREMENT_FIELDS) <= comparison.keys()
                    or comparison.keys() - set(COMPARISON_FIELDS)
                    or any(not isinstance(v, str) or not v.strip() for v in comparison.values())):
                raise ValueError("A comparison needs its source location, group, metric, unit and reported value")
            # Observations stay with their source row. A derived value belongs
            # in calculation, never in the original measurement.
            bound["comparison"] = dict(comparison)
        checked.append(bound)
    return checked


def _write_once(state: Any, path: Path, content: bytes) -> None:
    from core.project_workspace import resolve_tool_path
    from nodes.experiment.tools.path_roles import matching_path_roles, IMMUTABLE_ROLES

    path = resolve_tool_path(state, str(path), write=True)
    if any(not role.writable or role.container_only or role.role in IMMUTABLE_ROLES
           for role in matching_path_roles(path, state)):
        raise PermissionError("Review snapshot is inside an explicitly protected path role")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as stream:
            stream.write(content)
    except FileExistsError:
        if path.read_bytes() != content:
            raise ValueError(f"Immutable review snapshot changed: {path}")


def _response_snapshot(state: Any, response_path: str, snapshot_dir: Path) -> dict | None:
    if not response_path:
        return None
    from core.review_reuse import _file_hash

    path = _project_path(state, response_path)
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("Author response exceeds 8 MiB; use a concise response with evidence paths")
    before = _file_hash(path)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != before or _file_hash(path) != before:
        raise ValueError("Author response changed while being snapshotted; retry")
    frozen = snapshot_dir / f"author-response-{before}{path.suffix or '.txt'}"
    _write_once(state, frozen, raw)
    return {"original_path": str(path), "snapshot_path": str(frozen),
            "sha256": before, "bytes": len(raw)}


def latest_native_critique_id(state: Any, scope: dict) -> str | None:
    """Same-session scope selection shared by new review and observation reuse."""
    candidates = []
    for row in state.list_artifacts("review_critique"):
        identifier = row.get("id") or row.get("artifact_id")
        current = state.read_artifact(identifier) if identifier else None
        if current is None and identifier:
            versions = state.artifact_versions(identifier)
            current = versions[-1] if versions else None
        metadata = (current or {}).get("metadata") or {}
        if metadata.get("source_node_type") == "writing" and metadata.get("manuscript_scope") == scope:
            candidates.append(identifier)
    return next((identifier for identifier in reversed(candidates) if identifier), None)


def prepare_revision_context(state: Any, *, scope: dict, snapshot_dir: Path,
                             previous_critique_id: str = "", response_path: str = "",
                             inherited_report: dict | None = None) -> dict | None:
    """Select the latest same-session review; inherit another session only explicitly.

    A recovered project's current report may point to its actual inherited
    native critique. Fresh sessions do not acquire unrelated project reviews.
    """
    latest = latest_native_critique_id(state, scope)
    inherited_id = (inherited_report or {}).get("critique_artifact_id")
    selected = previous_critique_id or latest or inherited_id
    if latest and selected != latest:
        raise ValueError("Use the latest native review of this manuscript; an older favourable review cannot replace it")
    if not selected:
        if response_path:
            raise ValueError("An author response requires a previous native critique")
        return None
    try:
        record, payload = native_critique(state, selected)
    except (OSError, ValueError) as exc:
        if latest or previous_critique_id:
            raise
        # Importing an ordinary manuscript folder does not import its former
        # runtime credentials. Preserve that uncertainty instead of requiring
        # the author to forge old runs before a complete new review can start.
        raw = json.dumps(inherited_report, ensure_ascii=False, sort_keys=True, indent=2).encode()
        path = snapshot_dir / f"unverified-inherited-report-{hashlib.sha256(raw).hexdigest()}.json"
        _write_once(state, path, raw)
        return {"schema_version": 1, "prior_critique": None, "prior_concerns": [],
                "required_concern_ids": [], "selection": "unverified_inherited_report",
                "unverified_previous_review": {"claimed_critique_id": selected,
                    "reason": str(exc), "note": "Navigation only; not a native review credential or proof that an old concern was resolved."},
                "unverified_inherited_report_snapshot": {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()},
                "author_response": _response_snapshot(state, response_path, snapshot_dir)}
    rows = _effective_concern_rows(state, record, payload, include_contradictions=True)
    prior = {"artifact_id": selected, "version": record["version"],
             "content_hash": record["content_hash"],
             "produced_by_run_id": record.get("produced_by_run_id"),
             "review_subject": payload["review_subject"]}
    prior_bytes = json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2).encode()
    prior_path = snapshot_dir / f"previous-critique-{hashlib.sha256(prior_bytes).hexdigest()}.json"
    _write_once(state, prior_path, prior_bytes)
    response = _response_snapshot(state, response_path, snapshot_dir)
    return {"schema_version": 2, "prior_critique": prior, "prior_concerns": rows,
            "required_concern_ids": [row["concern_id"] for row in rows
                                     if row.get("severity") in {"critical", "major"}],
            "prior_critique_snapshot": {"path": str(prior_path),
                                        "sha256": hashlib.sha256(prior_bytes).hexdigest()},
            "selection": "same_session_latest" if latest else "explicit" if previous_critique_id else "inherited_report",
            "author_response": response}


def subject_context(state: Any, artifact_id: str) -> tuple[dict, dict]:
    subject = _record(state, artifact_id)
    metadata = subject.get("metadata") or {}
    from core.ledger import indexed_ledger_reads
    with indexed_ledger_reads():
        context = _validated_context(state, subject)
    for item in [context.get("prior_critique_snapshot"), context.get("author_response"),
                 context.get("unverified_inherited_report_snapshot"),
                 ((metadata.get("review_request") or {}).get("revision_delta") or {}).get("source_diff")]:
        if item:
            path = _project_path(state, item.get("snapshot_path") or item.get("path") or "")
            if hashlib.sha256(path.read_bytes()).hexdigest() != item.get("sha256"):
                raise ValueError("Frozen review dialogue bytes have changed")
    return subject, context


def _printed_evidence(state, subject, observation):
    selection = observation.get("printed_evidence")
    if selection is None:
        return {}
    digest = str((subject.get("metadata") or {}).get("pdf_sha256") or "").removeprefix("sha256:")
    if not isinstance(selection, dict) or not digest:
        raise ValueError("Printed evidence requires an inspection of this manuscript PDF")
    page = selection.get("page")
    for inspection in state.hook_state.get("visual_source_inspections") or []:
        if (type(page) is not int or page < 1 or not selection.get("inspection_id")
                or inspection.get("inspection_id") != selection["inspection_id"]
                or not inspection.get("completed") or inspection.get("visual_status") != "observed"
                or not inspection.get("wire_request_sha256")
                or str(inspection.get("source_sha256") or "").removeprefix("sha256:") != digest):
            continue
        images = [dict(page=page, crop=image.get("crop"), pixel_sha256=image["pixel_sha256"])
                  for image in inspection.get("images") or [] if image.get("page") == page and image.get("pixel_sha256")]
        if images:
            return {"printed_evidence": {"inspection_id": selection["inspection_id"], "pdf_sha256": digest,
                    "wire_request_sha256": inspection["wire_request_sha256"], "images": images}}
    raise ValueError("No observed pixels for this page, inspection and exact manuscript PDF")


def _revision_quote(state: Any, subject: dict, context: dict, quote: str) -> list[dict]:
    """Locate a reviewer-supplied passage. Its scientific relevance remains the reviewer's judgment."""
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError("evidence_quote must be an exact passage from the frozen manuscript or reply")
    sources = [({"artifact_id": subject["id"]}, subject["content"].encode("utf-8"))]
    reply = context.get("author_response")
    if reply:
        path = _project_path(state, reply["snapshot_path"])
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != reply["sha256"]:
            raise ValueError("Frozen author response changed")
        sources.append(({"path": str(path)}, raw))
    needle = quote.encode("utf-8")
    # Authors often quote the revised manuscript verbatim in their reply.
    # A passage that is unique within each source has two valid locations.
    matches = []
    for source, data in sources:
        start = data.find(needle)
        if start != -1 and start == data.rfind(needle):
            matches.append({**source, "location": f"UTF-8 bytes [{start}, {start + len(needle)})"})
    if not matches:
        raise ValueError("Use a unique exact evidence_quote in the frozen manuscript or reply, or provide references")
    return matches


def revision_assessment(state: Any, subject_id: str, assessment: dict) -> dict:
    if not isinstance(assessment, dict):
        raise ValueError("Each revision assessment must be an object")
    subject, context = subject_context(state, subject_id)
    from core.review_dialogue import initial_opinion
    if (state.hook_state.get("node_inputs") or {}).get("independent_read") and not initial_opinion(state, subject):
        raise ValueError("Read the original objection via open_review_dialogue before deciding its disposition")
    identifier = str(assessment.get("prior_concern_id") or "")
    prior = next((row for row in context.get("prior_concerns") or []
                  if row["concern_id"] == identifier), None)
    if prior is None:
        raise ValueError(f"Unknown previous concern for this review subject: {identifier}")
    disposition = assessment.get("disposition")
    rationale = str(assessment.get("rationale") or "").strip()
    if disposition not in DISPOSITIONS or not rationale:
        raise ValueError("Revision assessment needs an explicit disposition and scientific rationale")
    # A substantive response can leave the objection intact. The reviewer can
    # also retract a mistaken objection without any action by the author.
    observations = {}
    if "author_responded" in assessment:
        if type(assessment["author_responded"]) is not bool:
            raise ValueError("author_responded must be true or false; omit it if not assessed")
        observations["author_responded"] = assessment["author_responded"]
    references = list(assessment.get("references") or [])
    if "evidence_quote" in assessment:
        quote = assessment["evidence_quote"]
        references.extend(_revision_quote(state, subject, context, quote))
        observations["evidence_quote"] = quote
    references = capture_references(state, references)
    printed = _printed_evidence(state, subject, assessment)
    if disposition in {"resolved", "withdrawn"} and not references:
        raise ValueError("Resolution or withdrawal needs actual references or an exact evidence_quote from the frozen manuscript or reply")
    return {"prior_concern_id": identifier, "prior_concern_hash": prior["concern_hash"],
            "prior_severity": prior.get("severity"), "disposition": disposition,
            "rationale": rationale, "references": references, **observations, **printed}


def claim_check(state: Any, subject_id: str, check: dict) -> dict:
    if not isinstance(check, dict):
        raise ValueError("Each final-claim check must be an object")
    subject, _ = subject_context(state, subject_id)
    identifier = str(check.get("target_id") or "")
    target = next((row for row in (subject.get("metadata") or {}).get("final_claim_targets") or []
                   if (row.get("target_id") or row.get("id")) == identifier), None)
    if target is None:
        raise ValueError(f"Unknown final-claim target for this review subject: {identifier}")
    target_hash = target.get("sha256") or _digest(target)
    if "target_sha256" in check and check["target_sha256"] != target_hash:
        raise ValueError("target_sha256 does not match the current manuscript claim")
    status = check.get("status")
    rationale = str(check.get("rationale") or "").strip()
    if status not in CLAIM_STATUSES or not rationale:
        raise ValueError("Final-claim check needs an explicit finding status and rationale")
    references = capture_references(state, check.get("references"))
    printed = _printed_evidence(state, subject, check)
    if status in {"supported", "contradicted"} and not references:
        raise ValueError("A factual final-claim finding needs actual source or calculation references")
    from core.research_target import review_stamp
    return {**review_stamp(state), "target_id": identifier,
            "target_sha256": target_hash,
            "location": target.get("location"), "status": status,
            "rationale": rationale, "references": references, **printed}


def assessment_summary(state: Any, subject_id: str, assessments: list[dict], checks: list[dict]) -> tuple[dict, dict]:
    subject, context = subject_context(state, subject_id)
    by_id = {row["prior_concern_id"]: row for row in assessments}
    required = context.get("required_concern_ids") or []
    missing = [identifier for identifier in required if identifier not in by_id]
    revision = {"prior_critique": context.get("prior_critique"), "author_response": context.get("author_response"),
                "unverified_previous_review": context.get("unverified_previous_review"),
                "assessments": assessments, "missing_required": missing,
                "unaddressed_minor": [row["concern_id"] for row in context.get("prior_concerns") or []
                                      if row.get("severity") == "minor" and row["concern_id"] not in by_id],
                "incomplete": bool(missing)}
    checked = {row["target_id"] for row in checks}
    targets = (subject.get("metadata") or {}).get("final_claim_targets") or []
    coverage = {"checked": sorted(checked),
                "unverified": [row["target_id"] for row in checks if row["status"] == "unverified"],
                "unchecked": [row.get("target_id") or row.get("id") for row in targets
                              if (row.get("target_id") or row.get("id")) not in checked],
                "note": "Recorded reviewer judgments and source bindings are not an automatic proof of scientific truth."}
    coverage["incomplete"] = bool(coverage["unchecked"])
    return revision, coverage


def _current_concerns(context: dict, native: dict, assessments: list[dict]) -> list[dict]:
    """Check fresh references; bind carried references to the frozen dialogue that supplied them."""
    carried = carry_unassessed_concerns(context, [], assessments)
    previous = {row["revision_origin"]["prior_concern_id"]: row for row in carried}
    judgments = {row.get("prior_concern_id"): row for row in assessments}
    current = []
    for row in native.get("concerns") or []:
        if not isinstance(row, dict):
            continue
        origin = row.get("revision_origin") or {}
        key = origin.get("prior_concern_id") if isinstance(origin, dict) else None
        old = previous.get(key)
        if old and old["revision_origin"] == origin:
            expected = {**old, "concern_id": row.get("concern_id")}
            if expected == row:
                continue
            # Older builders copied the prior citations and its flag into a
            # maintained concern. The signed reassessment has its own references.
            judgment = judgments.get(key) or {}
            if judgment.get("disposition") in {"maintained", "unverified"} and judgment.get("rationale"):
                expected["description"] = judgment["rationale"]
                expected.pop("unassessed_in_current_review", None)
                if expected == {k: v for k, v in row.items() if k != "unassessed_in_current_review"}:
                    continue
        current.append(row)
    return current


def validate_review_references(state: Any, native: dict) -> list[str]:
    """Recheck declared current evidence at delivery; historical critique is not approval."""
    from core.review_reuse import _file_hash

    errors = []
    dialogue = {}
    try:
        # Finalizing a critique must not end the immutable dialogue's lifetime.
        # The author's editable response may change for a later round, while
        # the exact response/prior snapshots actually reviewed remain bound
        # through submission and completion by this shared admission path.
        _, dialogue = subject_context(state, (native.get("review_subject") or {}).get("artifact_id") or "")
    except (ValueError, OSError, TypeError) as exc:
        errors.append(f"Review subject or frozen revision dialogue is no longer valid: {exc}")
    assessments = (native.get("revision_review") or {}).get("assessments") or []
    rows = assessments + (native.get("final_claim_checks") or []) + _current_concerns(dialogue, native, assessments)
    for row in rows:
        for reference in row.get("references") or []:
            if not isinstance(reference, dict):
                errors.append("Evidence referenced by the native reviewer is malformed")
                continue
            try:
                if reference.get("artifact_id"):
                    current = _record(state, reference["artifact_id"],
                                      reference.get("version") if reference.get("historical_review") else None)
                    same = (current["version"] == reference.get("version")
                            and current["content_hash"] == reference.get("content_hash"))
                else:
                    same = _file_hash(_project_path(state, reference.get("path") or "", allow_library=True)) == reference.get("sha256")
                if not same:
                    errors.append("Evidence referenced by the native reviewer has changed; reassess its affected findings")
            except (ValueError, OSError):
                errors.append("Evidence referenced by the native reviewer is no longer readable")
    for inspection in native.get("visual_inspections") or []:
        if not inspection.get("completed"):
            continue
        try:
            source = _project_path(state, inspection.get("source_path") or "", allow_library=True)
            if _file_hash(source) != inspection.get("source_sha256"):
                errors.append("An actually inspected visual source has changed; reassess its affected findings")
        except (ValueError, OSError):
            errors.append("An actually inspected visual source is no longer readable")
    return list(dict.fromkeys(errors))
