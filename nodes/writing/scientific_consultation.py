"""Adjudicate reported substantive science in the existing owner's Core phase.

An opinion selects a consultation, never an experiment or permission to finish.
Analysis decides what evidence/work is needed within the original user scope.
"""
import hashlib
import json

from core.review_revision import capture_references
from core.runtime_phase import dispatch_child, load


def _source_digests(references):
    return sorted({str(ref.get("sha256") or ref.get("content_hash")) for ref in references or []
                   if isinstance(ref, dict) and not ref.get("historical_review")
                   and (ref.get("sha256") or ref.get("content_hash"))})


def _scientific_challenge(row):
    """Exclude editorial requests, unassessed history and unsupported severity labels."""
    return (isinstance(row, dict) and row.get("issue_type") == "scientific"
            and not row.get("unassessed_in_current_review")
            and (row.get("severity") in ("major", "critical")
                 or (row.get("severity") == "minor" and bool(_source_digests(row.get("references")))))
            and row.get("revision_disposition") not in ("resolved", "withdrawn", "unverified")
            and all(isinstance(row.get(k), str) and row[k].strip() for k in ("impact", "affected_use"))
            and ((isinstance(row.get("evidence"), str) and row["evidence"].strip())
                 or _source_digests(row.get("references"))))


def disputed_evidence(opinion):
    """Identify new grounds for repair independently of a critic's phrasing."""
    # A further repair needs new source bytes. Rewording a finding does not
    # count as new evidence, even when the reviewer is still concerned.
    grounds = {digest for row in opinion.get("concerns") or [] if _scientific_challenge(row)
               for digest in _source_digests(row.get("references"))}
    for check in opinion.get("final_claim_checks") or []:
        if (not isinstance(check, dict) or check.get("status") != "contradicted"
                or not all(check.get(k) for k in ("target_id", "target_sha256", "references", "rationale"))):
            continue
        location = check.get("location") or {}
        # A table and a conclusion in one TeX source may make different claims
        # about the same data. Keep the host's target kind, never moving offsets.
        anchor = ({k: location[k] for k in ("path", "kind", "section", "label", "equation", "figure", "table") if k in location}
                  if isinstance(location, dict) else location)
        references = _source_digests(check["references"])
        if not references:
            continue
        raw = json.dumps([anchor or check.get("target_id"), references], sort_keys=True, ensure_ascii=False)
        grounds.add(hashlib.sha256(raw.encode()).hexdigest())
    return grounds


def local_revision_findings(opinion):
    """A signed request for revision may need only the author and the current data."""
    verdict = str(opinion.get("verdict") or "").lower()
    recommendation = opinion.get("recommended_action")
    action = recommendation.get("action") if isinstance(recommendation, dict) else recommendation
    if action in {"proceed", "redirect_upstream"} or (action != "revise" and verdict not in {
            "approve_with_revisions", "minor_revision", "major_revision", "revise"}):
        return []
    return [row for row in opinion.get("concerns") or []
            if isinstance(row, dict) and not row.get("unassessed_in_current_review")
            and row.get("severity") not in {"info", "suggestion"}
            and any(row.get(k) for k in ("description", "summary", "suggestion", "evidence"))]


def revision_questions(opinion, record=None, *, include_unassessed_previous=False, include_minor=False):
    """Issues for author repair, independent of whether Analysis is needed."""
    concerns = opinion.get("concerns")
    rows = list(concerns) if isinstance(concerns, list) else []
    if record:
        from core.review_revision import with_contradicted_claims
        rows = with_contradicted_claims(record, opinion, [r for r in rows if isinstance(r, dict)])
    observations = opinion.get("unbound_observations")
    for item in observations if isinstance(observations, list) else ():
        if isinstance(item, dict) and item.get("field") == "concerns":
            row = item.get("requested_observation")
            if isinstance(row, dict):
                rows.append({key: value for key, value in row.items() if key != "concern_id"})
    return [
        row for row in rows
        if isinstance(row, dict)
        and (include_unassessed_previous or row.get("unassessed_in_current_review") is not True)
        and any(isinstance(row.get(k), str) and row[k].strip()
                for k in ("description", "title", "summary", "evidence", "basis"))
        and str(row.get("severity") or "").lower() not in {"info", "suggestion"}
        and (str(row.get("severity") or "").lower() != "minor" or (include_minor and row.get("references")))
    ]


def scientific_questions(opinion, record=None, *, include_unassessed_previous=False):
    """Select findings that substantiate the reviewer's scoped scientific question."""
    action = opinion.get("recommended_action")
    directed_analysis = (isinstance(action, dict) and action.get("action") == "redirect_upstream"
                         and action.get("target_node") == "analysis")
    return [
        row for row in revision_questions(opinion, record, include_unassessed_previous=include_unassessed_previous,
                                         include_minor=True)
        if str(row.get("issue_type") or "").lower() not in {"exposition", "presentation", "metadata"}
        and (directed_analysis or row.get("severity") != "minor" or _scientific_challenge(row))
    ]


def analysis_question(opinion):
    """A referral and a documented challenge to the inference are independent signals."""
    action = opinion.get("recommended_action")
    if (isinstance(action, dict) and action.get("action") == "redirect_upstream"
            and action.get("target_node") == "analysis"):
        question = action.get("feedback_to_next_run")
        if isinstance(question, str) and question.strip():
            return question.strip()
    if isinstance(action, dict) and action.get("action") in ("abort", "escalate_to_human"):
        return None
    if not (any(_scientific_challenge(row) for row in opinion.get("concerns") or []) or disputed_evidence(opinion)):
        return None
    return ("Which challenged claims survive the original evidence, controls and counterevidence? "
            "If the requested contribution is at stake, what remains beyond the closest explanation "
            "even if the claims hold? Weigh any stronger question suggested by the records against "
            "keeping the current result. Identify what observation would change the choice. "
            "Check the cited passage first. If an authorized comparison on existing records can "
            "settle the choice, carry it out. A review does not authorize new experiments or a change of scope.")


def _returned_assessment(state, result, *, requested):
    response = {**result, "scientific_approval_implied": False}
    if result.get("status") != "success":
        return response
    from core.artifact_provenance import true_producer
    from shared.lib.scientific_assessments import actual_child, pinned_assessment
    child = result.get("child_run_id")
    # Legacy phase results can also carry a versioned proposal/assessment.
    # The live head for this child may now answer a completely different task.
    ref = result.get("returned_assessment") or result.get("assessment_record") or result.get("scientific_replan_proposal")
    record = pinned_assessment(state, ref)
    meta = (record or {}).get("metadata") or {}
    if (record and true_producer(record) == ("analysis", child) and meta.get("parent_run_id") == state.run_id
            and actual_child(state, child, node_type="analysis")):
        response["assessment_record"] = {"artifact_id": record["id"], "version": record["version"],
            "content_hash": record["content_hash"], "analysis_run_id": child,
            "reported_disposition": meta.get("disposition"), "declared_basis": meta.get("declared_basis")}
        if meta.get("project_replan"):
            response["project_replan"] = meta["project_replan"]
        if meta.get("direction_choice"):
            response["direction_choice"] = meta["direction_choice"]
        response["assessment_status"] = "recorded"
        if meta.get("author_declared_provisional") is True:
            response["author_declared_provisional"] = True
        else:
            response.pop("author_declared_provisional", None)
    else:
        for key in ("assessment_record", "direction_choice", "project_replan", "author_declared_provisional",
                    "project_decision_needed", "scientific_replan_proposal"):
            response.pop(key, None)
        response["assessment_status"] = "no_recorded_assessment"
        if requested:
            response.update(status="unavailable", child_execution_status=result["status"],
                            reason="This phase has no verifiable version of the requested Analysis assessment. Its text and files "
                                   "remain available; independently verify any inference still used in the manuscript.")
    return response


def _request_key(state, question, artifact_id, path):
    """Reuse within one author assignment and one immutable evidence selection."""
    from core.review_revision import _record, native_critique, validate_review_references
    from .tools.w_deliver import review_evidence_manifest

    if not state.parent_dispatch_id:
        return None
    sources = ([{"artifact_id": artifact_id}] if artifact_id else []) + ([{"path": str(path)}] if path else [])
    try:
        pins = capture_references(state, sources)
        if artifact_id and pins[0]["artifact_type"] == "review_critique":
            _, native = native_critique(state, artifact_id)
            subject = native["review_subject"]
            record = _record(state, subject["artifact_id"])
            if (any(record.get(k) != subject.get(k) for k in ("version", "content_hash"))
                    or validate_review_references(state, native)):
                return None
            baseline = (record.get("metadata") or {}).get("evidence_manifest")
            if baseline and review_evidence_manifest(state, baseline=baseline)["revision"] != baseline["revision"]:
                return None
    except (KeyError, ValueError, TypeError, OSError):
        return None
    return hashlib.sha256(json.dumps([state.parent_dispatch_id, question, pins], sort_keys=True).encode()).hexdigest()


def _evidence_current(state, meta):
    """Analysis may have consulted additional files and artifacts."""
    refs = meta.get("evidence_observations") or []
    try:
        if any(ref.get("status") != "available" or not (ref.get("sha256") or ref.get("content_hash")) for ref in refs):
            return False
        return all(all(pin.get(k) == ref.get(k) for k in ("sha256", "version", "content_hash"))
                   for pin, ref in zip(capture_references(state, refs), refs, strict=True))
    except (ValueError, OSError, TypeError, KeyError):
        return False


def consultation_request(question, *, artifact_id="", evidence_path=None):
    inputs = {"task": question.strip(), "return_artifact": "scientific_assessment"}
    if evidence_path:
        inputs["evidence_path"] = str(evidence_path)
    return {"node_inputs": inputs, "forward_artifact_ids": [artifact_id] if artifact_id else []}


def review_request(record, opinion):
    """Build the same scoped question for an author or coordinator's authenticated review."""
    question = analysis_question(opinion)
    if not question:
        return None
    subject_id = opinion["review_subject"]["artifact_id"]
    request = consultation_request(question, artifact_id=record["id"])
    request["forward_artifact_ids"].insert(0, subject_id)
    rows = scientific_questions(opinion, record)
    request["node_inputs"].update(manuscript_artifact_id=subject_id, review_critique_id=record["id"],
        reported_concern_ids=[row["concern_id"] for row in rows if row.get("concern_id")])
    # Preserve the actual referral as the question. The independent objections
    # are evidence to examine, even under a favourable recommendation.
    challenges = [row for row in opinion.get("concerns") or [] if _scientific_challenge(row)]
    if challenges:
        from shared.lib.external_content import render_frame
        fields = ("concern_id", "title", "description", "evidence", "impact", "affected_use")
        excerpts = [{k: row[k][:360] for k in fields if isinstance(row.get(k), str)}
                    for row in challenges[:3]]
        request["node_inputs"]["reviewer_feedback"] = render_frame(
            json.dumps(excerpts, ensure_ascii=False), via="review", source=record["id"])
    return request


async def consult(state, request, *, phase=None):
    """One question and one verified answer. Core owns each caller's distinct recovery handle."""
    from shared.tools.run_node import _run_node_tool
    from shared.lib.scientific_assessments import pinned_assessment

    inputs, ids = request["node_inputs"], request["forward_artifact_ids"]
    question = inputs["task"]
    key = _request_key(state, question, ids[-1] if ids else None, inputs.get("evidence_path"))
    prior = key and (state.hook_state.get("writing_assessment_refs") or {}).get(key)
    if prior:
        record = pinned_assessment(state, prior)
        meta = (record or {}).get("metadata") or {}
        if meta.get("question") == question and _evidence_current(state, meta):
            answer = _returned_assessment(state, {"status": "success", "child_run_id": prior["analysis_run_id"],
                "returned_assessment": prior, "reused_assessment": True}, requested=True)
            if answer.get("assessment_status") == "recorded":
                return answer

    if phase:
        result = await dispatch_child(state, node_type="analysis", read_only=False, **phase, **request)
    else:
        result = await _run_node_tool(state, node_type="analysis", **request)
    answer = _returned_assessment(state, result, requested=True)
    if key and answer.get("assessment_status") == "recorded" and not (
            answer.get("author_declared_provisional") or answer.get("project_replan")):
        state.hook_state.setdefault("writing_assessment_refs", {})[key] = answer["assessment_record"]
    return answer


async def assess_reported_science(state, *, review, owner_digest, phase_key="scientific_consultation"):
    from nodes.writing.tools.w_deliver import read_native_critique
    subject_id = review.get("subject_artifact_id")
    critique_id = review.get("critique_artifact_id")
    child_id = review.get("reviewer_run_id")
    # A phase accepted by a previous version still owns its original child.
    # Recover its frozen inputs before making any new routing decision.
    existing = load(state)["phases"].get(phase_key)
    if existing is not None:
        intent = existing["intent"]
        if (intent["request_identity"] != owner_digest or intent["node_type"] != "analysis"
                or intent["subject_identity"]["artifact_id"] != subject_id
                or intent["forward_artifact_ids"] != [subject_id, critique_id]):
            raise ValueError("Stored consultation belongs to a different request or review")
        result = await dispatch_child(state, phase_key=phase_key, **intent)
        return _returned_assessment(state, result, requested=intent["node_inputs"].get("return_artifact") == "scientific_assessment")
    if not all((subject_id, critique_id, child_id)):
        return {"status": "unavailable", "reason": "No actual native scientific opinion to adjudicate",
                "scientific_approval_implied": False}
    observed = await read_native_critique(state, child_id, critique_id, subject_id)
    if observed.get("status") != "success":
        return {"status": "unavailable", "reason": "Native scientific opinion could not be authenticated",
                "observation": observed, "scientific_approval_implied": False}
    native = observed["native"]
    request = review_request({**observed["artifact"], "id": critique_id}, native)
    if not request:
        return {"status": "not_requested",
                "reason": "No scoped question for Analysis; the author retains the full opinion.",
                "scientific_approval_implied": False}
    subject = state.read_artifact(subject_id) or {}
    binding = native["review_subject"]
    if any(not binding.get(k) or binding[k] != subject.get(k) for k in ("version", "content_hash")):
        return {"status": "unavailable", "reason": "Review describes a different manuscript revision.",
                "scientific_approval_implied": False}
    metadata = subject.get("metadata") or {}
    identity = {"artifact_id": subject_id, "version": subject.get("version"),
                "content_hash": subject.get("content_hash"), "evidence_revision": metadata.get("evidence_revision")}
    return await consult(state, request, phase={
        "phase_key": phase_key, "request_identity": owner_digest, "subject_identity": identity})
