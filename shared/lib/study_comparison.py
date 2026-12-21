"""Pin the question and design limits of one diagnostic or formal comparison."""
from core.review_revision import _record


def is_comparison(state, node_type, inputs):
    return (node_type in {"experiment", "observation", "derivation"}
            and (state.node_type in {"analysis", "_orchestrator"}
                 or (node_type == "experiment" and inputs.get("formal_test")))
            and "study_comparison" in inputs)


def bind_comparison(state, comparison):
    if not isinstance(comparison, dict):
        raise ValueError("Provide the source, decision_rule and scope_limit of this comparison.")
    source = comparison.get("source")
    rule = comparison.get("decision_rule")
    limit = comparison.get("scope_limit")
    if not all(isinstance(text, str) and text.strip() for text in (rule, limit)):
        raise ValueError("Describe what result would change the interpretation and what the design cannot distinguish.")
    if not isinstance(source, dict) or not isinstance(source.get("artifact_id"), str):
        raise ValueError("Identify the actual plan, research state or opinion for this comparison.")
    version = source.get("version")
    if ("version" in source or "content_hash" in source) and (
            type(version) is not int or version < 1 or not isinstance(source.get("content_hash"), str)):
        raise ValueError("An explicit source version and content_hash must be supplied together.")
    artifact_id = state.resolve_artifact_id(source["artifact_id"])
    if not artifact_id:
        raise ValueError("The selected comparison source is not available in this project.")
    record = _record(state, artifact_id, version)
    if record["type"] not in {"research_plan", "research_state", "pre_registration", "analysis_report", "review_critique"}:
        raise ValueError("Select the original plan, research state or scientific opinion.")
    if version is not None and record["content_hash"] != source["content_hash"]:
        raise ValueError("The selected comparison source does not match its supplied content_hash.")
    bound = {"source": {"artifact_id": record["id"], "version": record["version"],
                        "content_hash": record["content_hash"]},
             "decision_rule": rule.strip(), "scope_limit": limit.strip()}
    if "question_ids" in comparison:
        from core.planned_task_proposal import _strings
        from core.prereg_commitments import parse_questions

        ids = _strings(comparison["question_ids"], "question_ids")
        if record["type"] == "pre_registration":
            known = set(parse_questions(record["content"]))
        else:
            known = {row.get("id") for row in (record.get("metadata") or {}).get("hypotheses") or []
                     if isinstance(row, dict) and isinstance(row.get("id"), str)}
        if known and set(ids) - known:
            raise ValueError("Select question_ids from the exact comparison source.")
        bound["question_ids"] = list(ids)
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
    receipt = {"dispatch_id": dispatch_id, "analysis_run_id": state.run_id if state.node_type == "analysis" else None,
               "child_node_type": node_type, "child_run_id": summary.get("run_id"),
               "child_status": summary.get("status") or "unknown", "comparison": comparison,
               "returned_artifacts": outputs, "unversioned_artifact_ids": unversioned,
               "note": "These are registered scientific outputs in the child catalog; other files remain in the child delivery. Inspect the evidence before interpreting this rule."}
    from core.study_feedback import record_return as persist
    receipt = persist(state, receipt, diagnostic=not formal, dispatch_scope=dispatch_scope)
    if state.node_type == "analysis":
        state.hook_state.setdefault("returned_study_comparisons", {})[dispatch_id] = receipt
    elif state.node_type == "_orchestrator":
        state.hook_state["_study_returned"] = True
    return receipt
