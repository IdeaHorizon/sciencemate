"""Adjudicate reported substantive science in the existing owner's Core phase.

An opinion selects a consultation, never an experiment or permission to finish.
Analysis decides what evidence/work is needed within the original user scope.
"""
from core.runtime_phase import dispatch_child, load


def disputed_evidence(opinion):
    """Identify new grounds for repair independently of a critic's phrasing."""
    import hashlib
    import json
    grounds = set()
    for check in opinion.get("final_claim_checks") or []:
        if not isinstance(check, dict) or check.get("status") != "contradicted" or not check.get("references"):
            continue
        location = check.get("location") or {}
        # Line numbers move as an author edits. A changed number alone cannot
        # create another assignment on the same manuscript and evidence.
        anchor = ({k: location[k] for k in ("path", "section", "label", "equation", "figure", "table") if k in location}
                  if isinstance(location, dict) else location)
        references = sorted({str(ref.get("sha256") or ref.get("content_hash")) for ref in check["references"]
                             if isinstance(ref, dict) and not ref.get("historical_review")
                             and (ref.get("sha256") or ref.get("content_hash"))})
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
    """Issues the author should address; neither severity nor a contradiction assigns a child."""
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
                                         include_minor=directed_analysis)
        if str(row.get("issue_type") or "").lower() not in {"exposition", "presentation", "metadata"}
    ]


def analysis_question(opinion):
    """Only the current native recommendation may request automatic Analysis work."""
    action = opinion.get("recommended_action")
    if (isinstance(action, dict) and action.get("action") == "redirect_upstream"
            and action.get("target_node") == "analysis"):
        question = action.get("feedback_to_next_run")
        if isinstance(question, str) and question.strip():
            return question.strip()
    return None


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
        for key in ("assessment_record", "direction_choice", "project_replan", "author_declared_provisional"):
            response.pop(key, None)
        response["assessment_status"] = "no_recorded_assessment"
        if requested:
            response.update(status="unavailable", child_execution_status=result["status"],
                            reason="This phase has no verifiable version of the requested Analysis assessment. Its text and files "
                                   "remain available; independently verify any inference still used in the manuscript.")
    return response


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
    question = analysis_question(native)
    if not question:
        return {"status": "not_requested",
                "reason": "No scoped question for Analysis; the author retains the full opinion.",
                "scientific_approval_implied": False}
    subject = state.read_artifact(subject_id)
    metadata = subject.get("metadata") or {}
    identity = {"artifact_id": subject_id, "version": subject.get("version"),
                "content_hash": subject.get("content_hash"), "evidence_revision": metadata.get("evidence_revision")}
    concern_ids = [issue["concern_id"] for issue in scientific_questions(native, observed["artifact"])
                   if issue.get("concern_id")]
    result = await dispatch_child(state, phase_key=phase_key,
        request_identity=owner_digest, subject_identity=identity, node_type="analysis",
        forward_artifact_ids=[subject_id, critique_id], read_only=False,
        node_inputs={"task": question, "return_artifact": "scientific_assessment",
                     "manuscript_artifact_id": subject_id, "review_critique_id": critique_id,
                     "reported_concern_ids": concern_ids})
    return _returned_assessment(state, result, requested=True)
