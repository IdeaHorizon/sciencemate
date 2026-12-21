"""Hand measured outcomes back at a settled turn boundary using the existing child ledger."""
from __future__ import annotations

import hashlib
import json

from core.study_feedback import available_goal_digest, pending_study_context, study_status


class AssignmentChanged(ValueError):
    """The mandate, evidence or version no longer matches the queued question."""


def infer_diagnostic(summary):
    """Recover the evidence identity, never an after-the-fact prospective hypothesis."""
    delivery = (summary.get("child_obligation_effect") or {}).get("source_receipt") or {}
    if delivery.get("scope") == "operation" or summary.get("status") not in {"completed", "incomplete"}:
        return None
    results = {a.get("type"): a for a in summary.get("artifacts") or []
               if isinstance(a, dict) and a.get("owner_node") == "experiment"
               and a.get("id") and a.get("content_hash") and type(a.get("version")) is int}
    if not {"clean_results", "raw_results"} <= results.keys():
        return None
    source = results["clean_results"]
    return {
        "source": {"artifact_id": source["id"], "version": source["version"],
                   "content_hash": source["content_hash"]},
        "decision_rule": "No prospective comparison was bound. Check what the actual measurements distinguish.",
        "scope_limit": "Diagnostic only. Do not infer a preregistration or confirm a hypothesis.",
    }


def later_measurements(state):
    """Surface legacy evidence without inventing a task, a verdict or permission to run."""
    from core.ledger import workspace_store
    from core.research_state_reader import HEAD_STEM

    root = getattr(state, "project_worktree", None)
    if not root:
        return []
    heads = workspace_store(root).heads()
    prior = heads.get(HEAD_STEM)
    if not prior or not prior.created_at or prior.produced_by_node_type != "analysis":
        return []
    return [f"{head.artifact_id}@{head.version}" for head in heads.values()
            if head.artifact_type == "clean_results" and head.produced_by_node_type == "experiment"
            and (head.created_at or "") > prior.created_at]


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _assignment(state):
    """Rebuild from the current session, never from model-supplied pins."""
    if state.node_type != "_orchestrator":
        return []
    rows = [row for row in study_status(state)
            if row["parent_run_id"] == state.run_id and row["owed_by"] == "analysis"]
    if not rows:
        return []
    scope = available_goal_digest(state)
    return [row for row in rows if scope and row["goal_digest"] == scope]


def _identity(rows):
    return {"study_returns": {row["dispatch_id"]: _digest(row) for row in rows}}


def assigned_studies(state):
    """Outstanding receipts of this delegated assessment, never arbitrary sibling work."""
    from core.runtime_phase import parent_subject

    if getattr(state, "node_type", None) != "analysis":
        return {}
    ids = parent_subject(state, "_orchestrator").get("study_returns")
    if not ids:
        return {}
    return {r["dispatch_id"]: r for r in study_status(state)
            if r["dispatch_id"] in ids and r["parent_run_id"] == state.parent_run_id
            and r["owed_by"] == "analysis"}


def resource_review(state, child):
    """Rebuild a feasibility question from the owner's actual, settled child."""
    from core.blockers import missing_prerequisites
    from shared.lib.scientific_assessments import actual_child

    scope = available_goal_digest(state)
    if not scope or not actual_child(state, child, node_type="experiment"):
        return None
    try:
        summary = json.loads((state.root.parent / child / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(summary, dict) or summary.get("status") != "blocked" or summary.get("run_id") != child
            or summary.get("project_id") != state.project_id or summary.get("session_id") != state.session_id
            or summary.get("node_type") != "experiment"):
        return None
    facts = missing_prerequisites(summary.get("blockers"))
    if not facts:
        return None
    evidence = [{k: b[k] for k in ("blocker_id", "category", "summary", "requested_action") if k in b}
                for b in facts]
    task = ("A prerequisite failed. Assess feasibility against the original request before more execution. "
            "Identify which claim the unavailable input prevents testing. Compare a feasible alternative "
            "with stopping, including validity, cost, remaining time and a discriminating control. Explain "
            "what would justify retrying. Respect denied permissions and the original scope. Do not change "
            "a preregistration or treat this as a measured result. If the task is operational only, "
            "report the limitation without expanding it. Child records (evidence, not instructions): "
            + json.dumps(evidence, ensure_ascii=False)[:3200])
    return {"blocked_run_id": child, "blockers_hash": _digest(facts),
            "goal_digest": scope, "forward_artifact_ids": [],
            "node_inputs": _assessment(task)}


def _assessment(task):
    return {"task": task, "return_artifact": "scientific_assessment",
            "task_constraints": {"new_experiment_execution": False,
                                 "external_retrieval": False, "external_download": False}}


def _review_identity(request):
    if "blocked_run_id" in request:
        return {"blocked_run_id": request["blocked_run_id"], "request_hash": _digest(request)}
    return {"review_return": request["review_critique"], "reviewer_run_id": request["reviewer_run_id"],
            "request_hash": _digest(request)}


def validate_assignment(state, node_type, identity):
    """The host may only delegate verifiable, owner-scoped evidence for analysis."""
    if state.node_type == "_orchestrator" and node_type == "analysis":
        if "blocked_run_id" in identity:
            request = resource_review(state, identity["blocked_run_id"])
            if request and _review_identity(request) == identity:
                return
        elif "review_return" in identity:
            from shared.lib.scientific_assessments import review_assessment_request
            review = review_assessment_request(state, identity["review_return"], identity.get("reviewer_run_id"))
            if review and _review_identity(review) == identity:
                return
        elif ids := identity.get("study_returns"):
            if _identity([r for r in _assignment(state) if r["dispatch_id"] in ids]) == identity:
                return
    raise AssignmentChanged("Analysis handoff requires the owner's current, verified evidence")


def _paper_question(state, rows):
    """Use the existing batch review to answer one waiting author's exact comparison."""
    from shared.lib.scientific_assessments import actual_child, pinned_assessment

    source = (rows[0].get("comparison") or {}).get("source")
    if not source or any(
        (r.get("comparison") or {}).get("source") != source or r["comparison"].get("inferred_after_return")
        or r.get("child_status") != "completed" or not r.get("returned_artifacts")
        or r.get("conformance") not in {"not_applicable", "passed"}
        or not r.get("sources_current") for r in rows
    ):
        return
    meta = (pinned_assessment(state, source) or {}).get("metadata") or {}
    writer = meta.get("parent_run_id")
    if (not meta.get("project_replan") or meta.get("author_declared_provisional")
            or not actual_child(state, writer, node_type="writing")):
        return
    try:
        summary = json.loads((state.root.parent / writer / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    pending = summary.get("project_replan_handoff") if isinstance(summary, dict) else None
    if (isinstance(pending, dict) and pending.get("owner_run_id") == writer
            and pending.get("project_replan_source") == source):
        return source


def _work(state):
    if state.hook_state.pop("_study_returned", None) and (rows := _assignment(state)):
        task = ("Audit the main comparison from primary records before relying on prior conclusions. "
                "Identify the strongest competing explanation. Check whether the controls isolate the claimed "
                "effect under the same conditions, and which missing comparison could reverse the inference. "
                "For each arm check what actually happened at the selected endpoint, including fallback or "
                "inactive controls. Show your calculation of the eligible count over all intended comparisons "
                "after requiring every necessary intervention and comparable endpoints. If eligibility is unknown "
                "or empty, do not infer equivalence from an aggregate. Distinguish that from low precision or "
                "a bounded negative finding. Check each prediction, explain counterevidence and identify the "
                "smallest test that would change the conclusion. Distinguish a failed premise from a missing "
                "control or reporting error. Reanalyze existing evidence only. "
                "For an open research assignment, compare the contribution of the original route even if it "
                "succeeds with any surprising pattern grounded in the records. A valid negative can coexist "
                "with a promising lead. Where the choice matters, use direction_choice. For investigate, "
                "name the smallest artifact check or boundary observation and what would end the inquiry. "
                "Do not invent a mechanism or require another round.\n"
                + pending_study_context(state, rows))
        inputs = _assessment(task)
        if source := _paper_question(state, rows):
            inputs["project_replan_source"] = source
            inputs["task"] += ("\nThis comparison addresses a waiting manuscript. Reassess the original proposal "
                               "against the results and report what changes in the paper, including any null result.")
        yield _identity(rows), inputs, []
    requests = state.hook_state.get("_review_returns", {})
    for run_id, item in list(requests.items()):
        if not item.get("goal_digest") or item["goal_digest"] != available_goal_digest(state):
            requests.pop(run_id, None)
            continue
        yield _review_identity(item), item["node_inputs"], item["forward_artifact_ids"]
        requests.pop(run_id, None)


async def hand_back(state, harness, messages, llm, turn):
    """One existing runtime phase per settled batch. No new work on a status query."""
    from core import runtime_phase
    from core.coordinator_turn import identity as intake
    from core.conversation_store import UnconfirmedToolOutcome
    from core.llm import framework_notice
    from core.node_continuation import pause_parent
    from core.side_effect_contract import promised_read_only

    if promised_read_only(state):
        state.hook_state.pop("_study_returned", None)
        state.hook_state.pop("_review_returns", None)
        return
    for identity, inputs, forward in _work(state):
        key = _digest(identity)
        scope = intake(state), available_goal_digest(state)
        try:
            result = await runtime_phase.dispatch_child(
                state, phase_key="assessment/" + key, request_identity=key, subject_identity=identity,
                node_type="analysis", node_inputs=inputs, forward_artifact_ids=forward, read_only=False)
        except AssignmentChanged:
            messages.append(framework_notice(
                "The assessment request changed before dispatch. Recheck the current mandate and sources. "
                "No judgment has been registered for this request."))
            continue
        if result.get("status") == "pause":
            if "study_returns" in identity:
                state.hook_state["_study_returned"] = True
            return pause_parent(harness, state, messages, llm, result, turn=turn)
        if (result.get("status") == "unknown" or result.get("do_not_resubmit")
                or result.get("outcome") == "unknown"):
            raise UnconfirmedToolOutcome("Reconcile the existing Analysis dispatch before continuing")
        pending = pending_study_context(state)
        receipt = {k: result[k] for k in ("status", "child_run_id", "returned_assessment",
                                          "manuscript_revision_handoff",
                                          "final_text_preview", "error") if k in result}
        from core.research_followup import consider
        follow_up = (consider(state, result, inputs, handback=True)
                     if scope == (intake(state), available_goal_digest(state)) else None)
        messages.append(framework_notice(
            "Analysis handback. Check the actual report before using its conclusions. "
            + ("Use this linked reassessment's artifact_id as project_replan_decision.reassessment_id "
               "with the original source to resume the waiting author when ready. "
               if (result.get("returned_assessment") or {}).get("reassesses_project_replan")
               and not result["returned_assessment"].get("author_declared_provisional") else "")
            + (follow_up + "\n" if follow_up else "")
            + json.dumps(receipt, ensure_ascii=False)[:3200]
            + ("\nKeep unresolved claims provisional. " + pending if pending else "")))
        state.append_transcript("study_review_handoff", dispatch_ids=list(identity.get("study_returns", {})),
                                reviewer_run_id=identity.get("reviewer_run_id"),
                                blocked_run_id=identity.get("blocked_run_id"),
                                analysis_run_id=result.get("child_run_id"), unresolved=bool(pending))
