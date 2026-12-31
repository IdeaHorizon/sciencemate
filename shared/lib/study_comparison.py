"""Pin the question and design limits of one diagnostic or formal comparison."""
from core.review_revision import _record


def is_comparison(state, node_type, inputs):
    return (node_type in {"experiment", "observation", "derivation"}
            and (state.node_type in {"analysis", "_orchestrator"}
                 or (node_type == "experiment" and inputs.get("formal_test")))
            and "study_comparison" in inputs)


def _bind_issues(state, comparison, record, bound):
    """Freeze the scientific dependencies at launch, even if several share a hypothesis."""
    from core.planned_task_proposal import _strings
    from core.research_issues import current, enabled, fingerprint
    from core.research_state_reader import metadata_of

    if not enabled(state):
        return  # Preserve ordinary comparisons outside continuous research.

    if comparison.get("inferred_after_return"):
        raise ValueError("Only prospective comparisons may bind research issues.")
    ids = _strings(comparison["issue_ids"], "issue_ids")
    issues = {row["id"]: row for row in current(state)["issues"]}
    if not set(ids) <= issues.keys():
        raise ValueError("Select issue_ids from this study's current research state.")
    pins = {key: fingerprint(issues[key]) for key in ids}
    meta = metadata_of(record)
    if meta.get("session_id") and meta["session_id"] != state.session_id:
        raise ValueError("The selected comparison source belongs to another session.")
    if record["type"] == "research_state":
        source_issues = {row["id"]: row for row in meta.get("research_issues") or []
                         if isinstance(row, dict) and isinstance(row.get("id"), str)}
        if any(key not in source_issues or fingerprint(source_issues[key]) != pins[key]
               for key in ids):
            raise ValueError("Select a research_state version containing those exact issues.")
    if record["type"] == "pre_registration":
        protocol = {"artifact_id": record["id"], "version": record["version"],
                    "sha256": record["content_hash"]}
        if any(issues[key].get("protocol_version") not in (None, protocol) for key in ids):
            raise ValueError("The selected issues belong to a different protocol version.")
    questions = list(dict.fromkeys(issues[key]["question_id"] for key in ids
                                   if issues[key].get("question_id")))
    if questions:
        if "question_ids" in bound and not set(questions).issubset(bound["question_ids"]):
            raise ValueError("Select question_ids matching the selected issue_ids.")
        bound.setdefault("question_ids", questions)
    bound.update(issue_ids=list(ids), issue_pins=pins)
    return questions


def bind_comparison(state, comparison):
    if not isinstance(comparison, dict):
        raise ValueError("Provide the source, decision_rule and scope_limit of this comparison.")
    source = comparison.get("source")
    rule = comparison.get("decision_rule")
    limit = comparison.get("scope_limit")
    if not all(isinstance(text, str) and text.strip() for text in (rule, limit)):
        raise ValueError("Describe what result would change the interpretation and what "
                         "the design cannot distinguish.")
    if not isinstance(source, dict) or not isinstance(source.get("artifact_id"), str):
        raise ValueError("Identify the actual plan, research state or opinion for this comparison.")
    version = source.get("version")
    if ("version" in source or "content_hash" in source) and (
            type(version) is not int or version < 1
            or not isinstance(source.get("content_hash"), str)):
        raise ValueError("An explicit source version and content_hash must be supplied together.")
    artifact_id = state.resolve_artifact_id(source["artifact_id"])
    if not artifact_id:
        raise ValueError("The selected comparison source is not available in this project.")
    record = _record(state, artifact_id, version)
    if record["type"] not in {
        "research_plan", "research_state", "pre_registration", "analysis_report", "review_critique"
    }:
        raise ValueError("Select the original plan, research state or scientific opinion.")
    if version is not None and record["content_hash"] != source["content_hash"]:
        raise ValueError("The selected comparison source does not match its supplied content_hash.")
    bound = {"source": {"artifact_id": record["id"], "version": record["version"],
                        "content_hash": record["content_hash"]},
             "decision_rule": rule.strip(), "scope_limit": limit.strip()}
    if "direction_refs" in comparison:
        from core.research_decisions import selected

        bound["direction_refs"] = selected(state, comparison["direction_refs"])
    if "question_ids" in comparison:
        from core.planned_task_proposal import _strings

        bound["question_ids"] = list(_strings(comparison["question_ids"], "question_ids"))
    linked = _bind_issues(state, comparison, record, bound) if "issue_ids" in comparison else None
    if "question_ids" in bound:
        from core.prereg_commitments import parse_questions
        from core.research_state_reader import metadata_of

        if record["type"] == "pre_registration":
            known = set(parse_questions(record["content"]))
        else:
            known = {row.get("id") for row in metadata_of(record).get("hypotheses") or []
                     if isinstance(row, dict) and isinstance(row.get("id"), str)}
        # Analysis opinions need not list hypotheses. In that case only the
        # pre-existing issue links can establish which questions were selected.
        allowed = known or linked
        if allowed is not None and not set(bound["question_ids"]).issubset(allowed):
            raise ValueError("Select question_ids from the exact comparison source.")
    return bound


def record_return(state, node_type, node_inputs, summary, dispatch_id, output_types, *,
                  dispatch_scope=None):
    """Summary references are frozen in the child, before its return to Analysis."""
    if not dispatch_id:
        return None
    inputs = node_inputs or {}
    comparison = inputs.get("study_comparison")
    formal = node_type == "experiment" and bool(inputs.get("formal_test"))
    if (not comparison and not formal and node_type == "experiment"
            and state.node_type == "_orchestrator" and state.project_root):
        from core.result_review import infer_diagnostic

        inferred = infer_diagnostic(summary)
        if not inferred:
            return None
        # Never assign a retrospective output to a prospective decision rule.
        comparison = {**inferred, "inferred_after_return": True}
    elif not comparison or not is_comparison(state, node_type, inputs):
        return None
    outputs = []
    unversioned = []
    for item in summary.get("artifacts") or []:
        if not isinstance(item, dict) or not item.get("id") or item.get("type") not in output_types:
            continue
        if type(item.get("version")) is int and item.get("content_hash"):
            outputs.append({"artifact_id": item["id"], "artifact_type": item.get("type"),
                            "version": item["version"], "content_hash": item["content_hash"]})
        else:
            unversioned.append(item["id"])
    receipt = {"dispatch_id": dispatch_id,
               "analysis_run_id": state.run_id if state.node_type == "analysis" else None,
               "child_node_type": node_type, "child_run_id": summary.get("run_id"),
               "child_status": summary.get("status") or "unknown", "comparison": comparison,
               "returned_artifacts": outputs, "unversioned_artifact_ids": unversioned,
               "note": "These are registered scientific outputs in the child catalog; "
                       "other files remain in the child delivery. Inspect the evidence "
                       "before interpreting this rule."}
    from core.study_feedback import record_return as persist
    receipt = persist(state, receipt, diagnostic=not formal, dispatch_scope=dispatch_scope)
    if state.node_type == "analysis":
        state.hook_state.setdefault("returned_study_comparisons", {})[dispatch_id] = receipt
    elif state.node_type == "_orchestrator":
        state.hook_state["_study_returned"] = True
    return receipt
