"""Read actual Analysis answers to this caller; never infer scientific approval."""
from core.artifact_provenance import true_producer
from pathlib import Path
import json
import re


def actual_child(state, run_id, *, node_type, parent_id=None):
    # Completed exchanges intentionally leave the live dispatch checkpoint.
    # Consult the producer's existing Core birth fact, not model-authored metadata.
    if not isinstance(run_id, str) or Path(run_id).name != run_id or run_id in {".", ".."}:
        return False
    directory = (state.root.parent / run_id).resolve()
    if directory.parent != state.root.parent.resolve():
        return False
    try:
        with (directory / "transcript.jsonl").open() as stream:
            for _ in range(128):
                line = stream.readline(65536)
                if not line:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("event") == "run_start":
                    return (event.get("node_type") == node_type
                        and event.get("parent_run_id") == (parent_id or state.run_id)
                        and event.get("session_id") == state.session_id)
    except OSError:
        pass
    return False


def replan_source(state, reference):
    """Bind a coordinator's follow-up to the exact original Analysis opinion."""
    from core.review_revision import _record

    if not isinstance(reference, dict) or not isinstance(reference.get("artifact_id"), str) or type(reference.get("version")) is not int:
        raise ValueError("project_replan_source must reference the original assessment artifact_id, version and content_hash")
    record = _record(state, reference["artifact_id"], reference["version"])
    metadata = record.get("metadata") or {}
    if (record["content_hash"] != reference.get("content_hash") or true_producer(record)[0] != "analysis"
            or metadata.get("record") != "scientific_assessment" or not metadata.get("project_replan")
            or metadata.get("session_id") != state.session_id):
        raise ValueError("Project replan source is not the named version of a native Analysis proposal")
    return {key: reference[key] for key in ("artifact_id", "version", "content_hash")}


def _human_source_text(state, delta):
    if getattr(state, "node_type", None) != "writing" or not delta:
        return ""
    from core.research_intake import session_human_requests
    requests = session_human_requests(state)
    return requests[-1]["text"] if requests else ""


def _text_selections(state, identifier, delta, human_text, *, single=False):
    """Preserve the exact report versions explicitly selected for comparison."""
    from core.review_revision import _record

    task = str(delta.get("task") or delta.get("research_question") or "")
    name = r"(?<![\w-])" + re.escape(identifier) + r"(?![\w-])"
    named_by_user = re.search(name, human_text) is not None
    selected = delta.get("selected_input_ids") or []
    if not named_by_user and not re.search(name, task) and not (isinstance(selected, list) and identifier in selected):
        return []
    version_pattern = name + r"(?:\.md)?(?:\s*@\s*|\s+[vV]\s*)(\d+)\b"
    versions = dict.fromkeys(int(v) for v in (re.findall(version_pattern, human_text) or re.findall(version_pattern, task)))
    if single and len(versions) > 1:
        return []
    reports = []
    for version in versions or [None]:
        try:
            record = _record(state, identifier, version)
        except ValueError:
            continue
        reports.append({**record, "selection_source": "session_user_named" if named_by_user else "coordinator_selected"})
    return reports


def pinned_assessment(state, reference):
    """Read the exact native Analysis opinion identified by version and bytes."""
    from core.review_revision import _record

    if (not isinstance(reference, dict) or not isinstance(reference.get("artifact_id"), str)
            or type(reference.get("version")) is not int or reference["version"] < 1
            or not isinstance(reference.get("content_hash"), str)):
        return None
    try:
        record = _record(state, reference["artifact_id"], reference["version"])
    except ValueError:
        return None
    meta = record.get("metadata") or {}
    if (record["content_hash"] != reference["content_hash"] or record.get("type") != "analysis_report"
            or true_producer(record)[0] != "analysis" or meta.get("record") != "scientific_assessment"
            or meta.get("session_id") != state.session_id):
        return None
    return record


def pin_selected_assessments(state, selected, inputs):
    """An explicit artifact selection also selects the edition visible at dispatch."""
    delta = inputs.get("writing_revision_delta")
    assignment = delta if isinstance(delta, dict) else inputs
    existing = assignment.get("scientific_assessment_refs") or []
    if not isinstance(existing, list):
        return inputs
    seen = {row.get("artifact_id") for row in existing if isinstance(row, dict)}
    additions = []
    for identifier in selected:
        if identifier in seen or not identifier.startswith("analysis_report__"):
            continue
        record = state.read_artifact(identifier)
        if record:
            pin = {"artifact_id": identifier, "version": record.get("version"), "content_hash": record.get("content_hash")}
            if pinned_assessment(state, pin):
                additions.append(pin)
                seen.add(identifier)
    if not additions:
        return inputs
    assignment = {**assignment, "scientific_assessment_refs": [*existing, *additions]}
    return {**inputs, "writing_revision_delta": assignment} if isinstance(delta, dict) else assignment


def _analysis_reports(state, delta, human_text, *, include_unselected=False, consultations=()):
    """Yield all selected records, preserving separately versioned evidence."""
    delta = delta or {}
    refs = delta.get("scientific_assessment_refs")
    refs = refs if isinstance(refs, list) else []
    for row in state.list_artifacts("analysis_report"):
        identifier = row["id"]
        pins = [r for r in refs if isinstance(r, dict) and r.get("artifact_id") == identifier]
        # A genuinely pinned return is an additional source; the user's own
        # version remains authoritative for the request that selected it.
        chosen = _text_selections(state, identifier, {} if pins else delta, human_text) if delta else []
        records = {}
        for ref in pins:
            record = pinned_assessment(state, ref)
            if record:
                records[record["version"]] = {**record, "selection_source": "coordinator_versioned"}
        for record in chosen:
            records[record["version"]] = record
        phase_refs = [r for r in consultations if isinstance(r, dict) and r.get("artifact_id") == identifier]
        for ref in phase_refs:
            record = pinned_assessment(state, ref)
            if (record and true_producer(record)[1] == ref.get("analysis_run_id")
                    and (record.get("metadata") or {}).get("parent_run_id") == state.run_id):
                records.setdefault(record["version"], record)
        if records:
            for record in records.values():
                if row.get("version") == record["version"] and (path := state.find_artifact_path(identifier)):
                    record = {**record, "current_source_path": str(path)}
                yield record
        elif include_unselected and not pins and not phase_refs:
            record = state.read_artifact(identifier)
            if record:
                yield {**record, "id": identifier}


def manuscript_revision_handoff(state, *, returned_assessment=None, manuscript_id=None):
    """Locate author work from exact native evidence, without interpreting the user's prose.

    An assessment being present in a project isn't an assignment. Match an
    explicitly selected source and its actual author/subject, or an Analysis
    return which names the manuscript. The same evidence can be assigned again
    in a new user request, including when an earlier author failed to apply it.
    """
    from core.research_intake import session_human_requests
    from core.review_revision import _record

    if state.node_type != "_orchestrator":
        return None
    human = session_human_requests(state)
    text = human[-1]["text"] if human else ""
    if returned_assessment is not None:
        record = pinned_assessment(state, returned_assessment)
        selected_reports = [record] if record else []
    elif "analysis_report__" in text:
        selected_reports = []
        for row in state.list_artifacts("analysis_report"):
            selected_reports.extend(_text_selections(state, row["id"], {}, text, single=True))
    else:
        return None
    reports = []
    for selected in selected_reports:
        if not selected or selected.get("type") != "analysis_report":
            continue
        metadata = selected.get("metadata") or {}
        producer, run = true_producer(selected)
        if (producer != "analysis" or metadata.get("record") != "scientific_assessment"
                or metadata.get("session_id") != state.session_id or metadata.get("parent_run_id") != state.run_id
                or metadata.get("project_replan") or metadata.get("disposition") != "revise"
                or not metadata.get("manuscript_implications") or not actual_child(state, run, node_type="analysis")):
            continue
        reports.append(({"artifact_id": selected["id"], "version": selected["version"], "content_hash": selected["content_hash"]},
                        metadata.get("manuscript_artifact_id")))
    if not reports:
        return None
    candidates = []
    for row in state.list_artifacts("manuscript"):
        if manuscript_id is not None and row["id"] != manuscript_id:
            continue
        try:
            manuscript = _record(state, row["id"])
        except ValueError:
            continue
        producer, author = true_producer(manuscript)
        if ((manuscript.get("metadata") or {}).get("quality_status") == "review_snapshot"
                or producer != "writing" or not actual_child(state, author, node_type="writing")):
            continue
        named_author_or_paper = any(re.search(r"(?<![a-zA-Z0-9_-])" + re.escape(v) + r"(?![a-zA-Z0-9_-])", text)
                                    for v in (row["id"], author))
        refs = [r for r, target in reports if (target == row["id"] if target else named_author_or_paper)]
        if refs:
            candidates.append({"manuscript": {"artifact_id": row["id"], "version": manuscript["version"],
                                               "content_hash": manuscript["content_hash"]},
                               "assessment_sources": refs, "author_run_id": author})
    if len(candidates) != 1:
        return None
    handoff = candidates[0]
    request_id = (getattr(state, "unattended_submission_id", "") or getattr(state, "submission_id", "")
                  or (getattr(state, "research_deadline", None) or {}).get("origin_run_id")
                  or (human[-1]["at"] if human else None))
    handoff["assignment"] = {"request_id": request_id, "manuscript_id": handoff["manuscript"]["artifact_id"],
                             "author_run_id": handoff["author_run_id"], "sources": handoff["assessment_sources"]}
    prior = state.hook_state.get("dispatched_scientific_revision") or {}
    if (request_id and all(prior.get(k) == handoff["assignment"][k] for k in ("request_id", "author_run_id", "manuscript_id"))
            and all(r in (prior.get("sources") or []) for r in handoff["assessment_sources"])):
        return None
    handoff["author_dispatch"] = {"node_type": "writing", "resume_run_id": handoff["author_run_id"],
        "task": "Compare the current manuscript against " + ", ".join(
            f"{r['artifact_id']}@{r['version']}" for r in handoff["assessment_sources"]) +
        ". Compare with any separately named baseline. Trace the implications through the full paper; correct them or rebut them with evidence."}
    if returned_assessment is not None:
        handoff["author_dispatch"]["node_inputs"] = {"scientific_assessment_refs": handoff["assessment_sources"]}
    return handoff


def record_author_revision_dispatch(state, author_id, inputs, dispatch_id):
    """Account for the pinned inputs actually sent along with this request's named baseline."""
    pins = inputs.get("scientific_assessment_refs")
    refs = pins if isinstance(pins, list) else []
    choices = [manuscript_revision_handoff(state, returned_assessment=ref) for ref in refs]
    bound_papers = {c["manuscript"]["artifact_id"] for c in choices if c and c["author_run_id"] == author_id}
    subject = next(iter(bound_papers)) if len(bound_papers) == 1 else None
    choices.append(manuscript_revision_handoff(state, manuscript_id=subject))
    choices = [c["assignment"] for c in choices if c and c["author_run_id"] == author_id]
    if not choices or len({c["manuscript_id"] for c in choices}) != 1:
        return
    assignment = {**choices[0], "sources": []}
    previous = state.hook_state.get("dispatched_scientific_revision") or {}
    if all(previous.get(k) == assignment[k] for k in ("request_id", "author_run_id", "manuscript_id")):
        choices.append(previous)
    for choice in choices:
        for ref in choice["sources"]:
            if ref not in assignment["sources"]:
                assignment["sources"].append(ref)
    state.hook_state["dispatched_scientific_revision"] = assignment
    state.append_transcript("scientific_revision_dispatched", assignment=assignment, dispatch_id=dispatch_id)


def offer_revision_before_review(state, inputs):
    """Offer one dispatch choice on the exact unaddressed subject; never require a new permission."""
    pin = inputs.get("review_subject")
    subject = inputs.get("artifact_id") or inputs.get("review_target") or (pin.get("artifact_id") if isinstance(pin, dict) else None)
    if not isinstance(subject, str):
        return None
    handoff = manuscript_revision_handoff(state)
    if not handoff or subject != handoff["manuscript"]["artifact_id"]:
        return None
    if pin is not None and (not isinstance(pin, dict) or any(
            pin.get(k) != v for k, v in handoff["manuscript"].items())):
        return None
    # Repeating the same version selection cannot change the user’s task order.
    offer = {"manuscript": handoff["manuscript"], "assignment": handoff["assignment"]}
    if state.hook_state.get("last_pending_manuscript_revision_offer") != offer:
        state.hook_state["last_pending_manuscript_revision_offer"] = offer
        state.append_transcript("manuscript_revision_route_offered", **offer, author_run_id=handoff["author_run_id"])
    return {"status": "available", "manuscript_revision_handoff": handoff,
            "new_child_dispatched": False, "review_started": False,
            "next_action": "For a revision followed by review, dispatch the original author now and review its changed output. "
                           "Use review_sequence=before_revision if the author is waiting for an independent opinion first, "
                           "or review_sequence=review_only when the independent review itself is the deliverable."}


def review_before_author(state, inputs):
    """Resolve the original author of the actual pre-revision review subject."""
    from core.review_revision import _record
    pin = inputs.get("review_subject") or {}
    if not isinstance(pin, dict):
        return None
    subject = inputs.get("artifact_id") or inputs.get("review_target") or pin.get("artifact_id")
    if not isinstance(subject, str) or not subject:
        return None
    try:
        rec = _record(state, subject)
    except ValueError:
        return None
    if rec.get("type") != "manuscript" or (pin and any(pin.get(k) != v for k, v in
            (("artifact_id", subject), ("version", rec["version"]), ("content_hash", rec["content_hash"])))):
        return None
    node, author = true_producer(rec)
    if node != "writing" or not actual_child(state, author, node_type="writing"):
        return None
    return {"author": author, "subject": {"artifact_id": subject, "version": rec["version"], "content_hash": rec["content_hash"]}}


def review_assessment_request(state, review_ref, reviewer_run_id):
    """Rebuild an Analysis handoff only from this coordinator's current native opinion."""
    from core.project_review_scope import verify_review_subject
    from core.review_revision import _record, native_critique, validate_review_references
    from core.study_feedback import goal_digest
    from nodes.writing.scientific_consultation import review_request

    if (state.node_type != "_orchestrator" or not isinstance(review_ref, dict)
            or not isinstance(review_ref.get("artifact_id"), str) or type(review_ref.get("version")) is not int
            or not actual_child(state, reviewer_run_id, node_type="_reviewer")):
        return None
    try:
        record, native = native_critique(state, review_ref["artifact_id"], allow_project_manuscript=True)
        pin = {"artifact_id": record["id"], "version": record["version"], "content_hash": record["content_hash"]}
        if (true_producer(record) != ("_reviewer", reviewer_run_id)
                or any(review_ref.get(k) != v for k, v in pin.items())):
            return None
        request = review_request(record, native)
        if not request:
            return None
        author = review_before_author(state, {"review_subject": native["review_subject"]})
        if not author or validate_review_references(state, native):
            return None
        subject = author["subject"]
        aid = subject["artifact_id"]
        verify_review_subject(state, aid, _record(state, aid), subject)
        request["node_inputs"]["task_constraints"] = {
            "new_experiment_execution": False, "external_retrieval": False, "external_download": False}
        return {**request, "reviewer_run_id": reviewer_run_id, "review_critique": pin,
                "manuscript": subject, "goal_digest": goal_digest(state)}
    except (ValueError, OSError, TypeError, KeyError):
        return None


def returned_review_stage(state, inputs, child, dispatch_id):
    """Give the author an explicitly released, version-bound public finding."""
    from core.review_findings import receive
    author = inputs.get("review_waiting_author")
    if (not dispatch_id or dispatch_id != inputs.get("review_waiting_dispatch_id") or not author
            or not child or Path(child).name != child or inputs.get("review_sequence") != "before_revision"
            or (review_before_author(state, inputs) or {}).get("author") != author):
        return None
    subject = inputs.get("artifact_id") or inputs.get("review_target") or (inputs.get("review_subject") or {}).get("artifact_id")
    findings = receive(state, child, subject)
    if not findings:
        return None
    with (state.root.parent / child / "transcript.jsonl").open(encoding="utf-8") as log:
        for line in log:
            if '"review_stage_handed_to_author"' not in line:
                continue
            event = json.loads(line)
            if (event.get("event") != "review_stage_handed_to_author" or event.get("dispatch_id") != dispatch_id
                    or event.get("author_run_id") != author or event.get("reviewer_run_id") != child
                    or event.get("complete_review") is not False):
                continue
            for finding in findings:
                native_subject = {k: finding["subject"][k] for k in ("artifact_id", "version", "content_hash")}
                if (native_subject == event.get("subject") and event.get("finding") ==
                        {k: v for k, v in finding.items() if k != "complete_review"}):
                    scope = event.get("unchecked_scope")
                    return {"subject": finding["subject"], "finding": finding, "unchecked_scope": scope,
                        "reviewer_run_id": child, "dispatch_id": dispatch_id, "complete_review": False,
                        "author_dispatch": {"node_type": "writing", "resume_run_id": author,
                            "node_inputs": {"review_stage_finding": {"finding": finding, "unchecked_scope": scope,
                                                                    "complete_review": False}},
                            "task": f"Continue the requested revision. Reviewer {child} released this scoped finding on "
                                    f"{subject}@{finding['subject']['version']}: {finding['text']} "
                                    f"Unchecked scope: {scope}. Compare against the actual materials; a justified rebuttal is valid."}}
    return None

def named_analysis_reports(state, delta):
    """Resolve the coordinator's named reports of its own Analysis child for a revision."""
    if not state.parent_run_id or not isinstance(delta, dict):
        return []
    reports = []
    human_text = _human_source_text(state, delta)
    for record in _analysis_reports(state, delta, human_text):
        identifier = record["id"]
        producer = true_producer(record)
        if producer[0] == "analysis" and actual_child(state, producer[1], node_type="analysis", parent_id=state.parent_run_id):
            reports.append({"artifact_id": identifier, "version": record["version"], "content_hash": record["content_hash"],
                            "analysis_run_id": producer[1], "selection_source": record["selection_source"],
                            **({"path": record["current_source_path"]} if record.get("current_source_path") else {}),
                            "read": {"artifact_id": identifier, "version": record["version"]}})
    return reports


def for_author_revision(state):
    """Use the same attributed scientific inputs in author context and delivery."""
    inputs = state.hook_state.get("node_inputs") or {}
    delta = inputs.get("writing_revision_delta") or (inputs if inputs.get("revision_action") or inputs.get("scientific_assessment_refs") else None)
    return for_caller(state, revision_delta=delta, use_author_phases=True)


def directions_for_materials(state, paths):
    """Link this coordinator's reported study choices to the exact inputs selected for a new paper."""
    import hashlib
    root = getattr(state, "project_worktree", None)
    if not root or not isinstance(paths, list) or not paths:
        return []
    root = Path(root).resolve()
    selected = {}
    for raw in paths:
        if isinstance(raw, str):
            path = (root / raw).resolve()
            if path.is_relative_to(root) and path.is_file():
                selected[path] = path.relative_to(root).as_posix()
    if not selected:
        return []
    hashes, sources = {}, []
    for answer in for_caller(state):
        choice = answer.get("direction_choice") or {}
        if not choice.get("decisive_premise"):
            continue
        # A single unchanged input identifies the source relationship. Prefer
        # a short report or table over re-reading every large dataset at dispatch.
        observations = [row for row in answer.get("evidence_observations") or [] if isinstance(row, dict)]
        for observation in sorted(observations, key=lambda row: row["bytes"] if type(row.get("bytes")) is int else float("inf")):
            raw = observation.get("path")
            if observation.get("status") != "available" or not isinstance(raw, str):
                continue
            path = (root / raw).resolve()
            if path not in selected:
                continue
            if path not in hashes:
                try:
                    with path.open("rb") as stream:
                        hashes[path] = hashlib.file_digest(stream, "sha256").hexdigest()
                except OSError:
                    continue
            if hashes[path] == str(observation.get("sha256", "")).removeprefix("sha256:"):
                sources.append({**{k: answer[k] for k in ("artifact_id", "version", "content_hash", "analysis_run_id")},
                                "matched_materials": [selected[path]],
                                "decisive_premise": choice["decisive_premise"]})
                break
    return sources


def for_caller(state, *, revision_delta=None, use_author_phases=False):
    """A coordinator can assign a sibling's deposited assessment to the original author.

    Only a named/forwarded input in that revision joins the author's own answers.
    It remains attributed to its actual Analysis task.
    """
    answers = []
    try:
        author = json.loads((state.root / "writing_execution.json").read_text())
    except (OSError, ValueError):
        author = {}
    accepted = {r["reassessment_id"]: r for r in author.get("project_replan_decisions", [])
                if isinstance(r, dict) and r.get("reassessment_id")}
    human_text = _human_source_text(state, revision_delta)
    phase_refs = []
    active_phase = {"author_revision": "scientific_assessment", "final_repair": "final_assessment"}.get(author.get("stage"))
    active_ref = None
    if use_author_phases:
        for key in ("scientific_assessment", "final_assessment"):
            phase = author.get(key)
            if isinstance(phase, dict) and phase.get("assessment_status") == "recorded":
                phase_refs.append(phase.get("assessment_record"))
                if key == active_phase:
                    active_ref = phase.get("assessment_record")
    for record in _analysis_reports(state, revision_delta, human_text, include_unselected=True, consultations=phase_refs):
        metadata = record.get("metadata") or {}
        producer = true_producer(record)
        if producer[0] != "analysis" or metadata.get("record") != "scientific_assessment":
            continue
        decision = accepted.get(record["id"])
        linked = (decision and decision.get("version") == record.get("version")
                  and decision.get("content_hash") == record.get("content_hash")
                  and decision.get("source") == metadata.get("reassesses_project_replan")
                  and metadata.get("session_id") == state.session_id)
        own = metadata.get("parent_run_id") == state.run_id and actual_child(state, producer[1], node_type="analysis")
        assigned = False
        if (not own and not linked and record.get("selection_source") and state.parent_run_id
                and metadata.get("parent_run_id") == state.parent_run_id and metadata.get("session_id") == state.session_id):
            assigned = actual_child(state, producer[1], node_type="analysis", parent_id=state.parent_run_id)
        if not (linked or own or assigned):
            continue
        assignment = None
        if record.get("selection_source"):
            relation = "sibling_assessment" if assigned else "author_assessment"
            assignment = f"{record['selection_source']}_{relation}"
        elif (own and active_ref and active_ref.get("artifact_id") == record["id"]
              and active_ref.get("version") == record.get("version")
              and active_ref.get("content_hash") == record.get("content_hash")
              and active_ref.get("analysis_run_id") == producer[1]):
            assignment = "current_author_consultation"
        excerpt_limit = 8192 if assignment else 6000
        answers.append({"artifact_id": record["id"], "version": record.get("version"),
            "content_hash": record.get("content_hash"), "analysis_run_id": producer[1],
            **({"assignment": assignment} if assignment else {}),
            "question": metadata.get("question"), "reported_disposition": metadata.get("disposition"),
            "declared_basis": metadata.get("declared_basis"),
            **({"author_declared_provisional": True} if metadata.get("author_declared_provisional") is True else {}),
            **{key: metadata[key] for key in ("finding", "responds_to_message_id", "user_question") if metadata.get(key)},
            "reasoning_excerpt": str(record.get("content") or "")[:excerpt_limit],
            "reasoning_truncated": len(str(record.get("content") or "")) > excerpt_limit,
            "manuscript_implications": metadata.get("manuscript_implications") or [],
            "evidence_observations": metadata.get("evidence_observations") or [],
            **({"direction_choice": metadata["direction_choice"]} if metadata.get("direction_choice") else {}),
            **({"study_comparison_results": metadata["study_comparison_results"]} if metadata.get("study_comparison_results") else {}),
            **({"study_comparison_result": metadata["study_comparison_result"]} if metadata.get("study_comparison_result") else {}),
            **({"project_replan": metadata["project_replan"]} if metadata.get("project_replan") else {}),
            "scientific_approval_implied": False,
            "note": "Read the actual Analysis reasoning and evidence. This answer does not certify the whole manuscript or a later source revision."})
    return answers
