"""Host-owned dispatch facts and the Analysis decisions that cite them.

The accepted task, Experiment events and versioned reports remain authoritative.
A dispatch checkpoint survives parent message compaction. It pins the return and
the exact report version, never a user permission or an editable 'passed' flag.
An exploratory comparison uses this same path, without a formal declaration or
any ability to release a dependent test.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from core.kb_history import atomic_write
from core.planned_task_proposal import ProposalPending
from shared.lib.filelock import exclusive


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                      separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _progress_only(text):
    # Only wholly read-only utterances. An appended condition is never discarded.
    return re.fullmatch(
        r"(?:请|帮我|麻烦)?(?:看[一下看]*|查[一下]*|汇报[一下]*|告诉我)?(?:现在|当前|目前)?"
        r"(?:(?:项目|实验|两边|研究|任务|进展|进度|情况|状态|跑得|跑的){1,3})?(?:咋样了|怎么样了|如何了?|到哪了|进度|进展|状态|情况)"
        r"|(?:(?:what['’]s (?:the )?|show )?(?:current )?(?:progress|status)(?: update)?)",
        text.strip().rstrip("。？?！! "), re.IGNORECASE) is not None


def user_scope(state):
    """A checkpoint revision for research instructions, independent of work summaries."""
    from core.research_intake import _path as intake_path
    from core.research_intake import _session_entries, load_intake, request_scope

    session, workspace = request_scope(state)
    root = getattr(state, "project_root", None)
    intake = load_intake(root)
    if session and root and intake_path(root).exists() and not isinstance(intake, dict):
        raise ProposalPending("goal_unavailable", "Restore the original instruction history before formal execution.")
    # Include later amendments from this workspace, even on an older child assignment.
    entries = _session_entries(intake, session, workspace)
    ref = getattr(state, "hook_state", {}).get("human_intake_ref")
    if ref and not any(all(row[key] == ref.get(key) for key in ("session_id", "index", "text_sha256"))
                       for row in entries):
        raise ProposalPending("goal_unavailable", "The current user message cannot be verified.")
    refs = [{key: row[key] for key in ("index", "source", "text_sha256")}
            for row in entries if not _progress_only(row["text"])]
    source = {"project_id": state.project_id, "session_id": session, "requests": refs}
    if workspace:
        source["workspace"] = workspace
    # Legacy amendments are relevant only while this execution actually owns
    # the saved mandate. An idle checkpoint cannot grant or withhold authority.
    from core.science_goal import active_mandate
    if control := active_mandate(state):
        if control.halted:
            raise ProposalPending("study_scope_changed", "The original mandate was suspended.")
        goal = control.data
        source.update(goal_id=goal["goal_id"], goal=goal["goal"],
                      amendments=goal.get("amendments", []),
                      followups=[r for r in goal.get("followups", []) if not _progress_only(r["text"])])
    return source


def goal_digest(state):
    return _digest(user_scope(state))


def available_goal_digest(state) -> str | None:
    """Missing instructions disable automatic follow-up, not ordinary work."""
    try:
        scope = user_scope(state)
        if not (scope["requests"] or scope.get("goal")):
            return None
        return _digest(scope)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def goal_sources(state):
    """Reference the exact host messages. Never store project instructions as a user grant."""
    scope = user_scope(state)
    return {"session_id": scope["session_id"], "requests": scope["requests"],
            **({"workspace": scope["workspace"]} if "workspace" in scope else {}),
            "goal_id": scope.get("goal_id"), "goal_sha256": _digest(scope.get("goal")),
            "amendment_hashes": [_digest(item) for item in scope.get("amendments", [])],
            "followup_hashes": [_digest(item) for item in scope.get("followups", [])]}


def _directory(state):
    # This is the host's tasks area, never a study/workspace file. Never interpolate
    # a project, session or dispatch string into a file name.
    from core.tasks import task_directory

    return task_directory(state) / "study_dispatches" / _digest(
        [state.project_id, state.session_id])


def _path(state, dispatch):
    return _directory(state) / (_digest(dispatch) + ".json")


def _read(path):
    try:
        if path.is_symlink():
            raise ValueError("symlink")
        data = json.loads(path.read_text(encoding="utf-8"))
        if (path.stem != _digest(data["dispatch_id"]) or data["fact"]["dispatch_id"] != data["dispatch_id"]
                or _digest(data["fact"]) != data["digest"]):
            raise ValueError("identity")
        return data["fact"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ProposalPending("study_checkpoint_invalid", "Cannot verify study dispatch checkpoint") from exc


def _save(state, fact):
    dispatch = fact["dispatch_id"]
    row = {"dispatch_id": dispatch, "fact": fact, "digest": _digest(fact)}
    atomic_write(_path(state, dispatch), json.dumps(row, ensure_ascii=False, allow_nan=False).encode())


def _all(state):
    if not getattr(state, "project_root", None):
        return []
    return sorted((_read(p) for p in _directory(state).glob("*.json")),
                  key=lambda row: row["started_at"])


def _pins_current(state, receipt):
    from core.review_revision import _record
    if receipt.get("unversioned_artifact_ids"):
        return False
    for observation in receipt.get("observations", []):
        child = receipt["child_run_id"]
        if not child or Path(child).name != child or child in (".", ".."):
            return False
        from nodes.experiment.tools.study_measurement import archive_current
        if not archive_current(state.root.parent / child, observation):
            return False
    for pin in receipt["returned_artifacts"]:
        try:
            observed = _record(state, pin["artifact_id"])
            if observed["version"] != pin["version"] or observed["content_hash"] != pin["content_hash"]:
                return False
        except (ValueError, OSError, KeyError):
            return False
    return True


def _decision(state, fact):
    """Never trust an action copied into user-editable metadata or a hook."""
    from shared.lib.scientific_assessments import pinned_assessment
    ref = fact.get("assessment")
    if not ref:
        return None
    report = pinned_assessment(state, ref)
    if not report:
        return None
    meta = report["metadata"]
    receipts = meta.get("study_comparison_results") or [meta.get("study_comparison_result")]
    if (meta.get("session_id") != state.session_id or fact["receipt"] not in receipts
            or meta.get("author_declared_provisional")):
        return None
    if meta.get("study_action") != fact.get("action"):
        return None
    return meta.get("study_action")


def _links(fact):
    return {k: fact[k] for k in ("direction_scope", "direction_pins") if k in fact}


def _status(state, fact):
    receipt = fact["receipt"]
    valid = _pins_current(state, receipt)
    action = _decision(state, fact)
    invalidated = not valid and (action == "continue" or fact.get("diagnostic_was_current"))
    return {
        **receipt, **_links(fact), "parent_run_id": fact.get("parent_run_id"),
        "action": action, "assessment": fact.get("assessment"),
        "decision_history": fact.get("decision_history", []),
        "reason": ("Evidence changed after Analysis review. Reassess the affected claim."
                   if invalidated else receipt["reason"]),
        "evidence_use": receipt["evidence_use"] if valid and action == "continue" else "diagnostic",
        "sources_current": valid, "goal_digest": fact["goal_digest"],
        "owed_by": "analysis" if not action or invalidated else None,
    }


def study_status(state):
    for fact in _all(state):
        if fact.get("receipt"):
            yield _status(state, fact)


def direction_rows(state, scope, decision_id):
    """Avoid rechecking unrelated experiments when resolving a single handoff."""
    for fact in _all(state):
        if fact.get("direction_scope") != scope:
            continue
        if decision_id and not any(pin["decision_id"] == decision_id for pin in fact["direction_pins"]):
            continue
        if fact.get("receipt"):
            yield _status(state, fact)
        else:
            yield dict(dispatch_id=fact["dispatch_id"], **_links(fact))


def pending_study_context(state, rows=None) -> str:
    """Render one index for the coordinator and Analysis, never page by position."""
    pending = []
    rows = [row for row in (study_status(state) if rows is None else rows) if row["owed_by"] == "analysis"]
    if not rows:
        return ""
    scope = available_goal_digest(state)
    from core.research_decisions import snapshot

    choices = snapshot(state, limit=8, rows=rows) if any(row.get("direction_pins") for row in rows) else []
    for row in rows:
        item = {k: row[k] for k in ("dispatch_id", "child_run_id", "question_ids", "conformance",
                                    "reason", "sources_current", "comparison")}
        if not scope or row.get("goal_digest") != scope:
            item["scope"] = "Historical or unbound. Check the current request before reuse."
        elif row.get("direction_pins"):
            linked = [dict(decision_id=d["decision_id"], source=d["source"],
                           prediction=d.get("prediction", "")[:350], status=d["status"])
                      for d in choices if any(p["decision_id"] == d["decision_id"] for p in row["direction_pins"])]
            if linked:
                item["directions_for_review"] = linked
        if row.get("comparison_kind") == "diagnostic":
            item["comparison_kind"] = "diagnostic"
        else:
            item.update(comparison_kind="formal", test_id=row["test_id"], task_key=row["task_key"])
        if row["observations"]:
            keys = ("counts", "rule", "threshold", "value", "conformance", "reason")
            item["measurements"] = [{k: obs[k] for k in keys if k in obs}
                                    for obs in row["observations"]]
        item["evidence"] = [f'{r["artifact_id"]}@{r["version"]}' for r in row["returned_artifacts"]]
        pending.append(item)
    return (
        "Comparisons awaiting Analysis. Address relevant questions using actual outputs, "
        "failed predictions, counterevidence and design limits. Valid negative findings count. "
        "Cite study_dispatch_id in report_scientific_assessment. Include study_action for "
        "formal tests and omit it for diagnostics. Results marked inferred_after_return have "
        "no prior commitment. Diagnostics cannot confirm a claim or release another test.\n"
        + ("If relevant, use direction_reviews to compare the original prediction to this result. "
           "A prediction is not a scientific finding.\n" if choices else "")
        + json.dumps(pending, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _current_prerequisite(state, fact):
    """An old success remains evidence about its own revision only."""
    from core.formal_study import formal_binding
    try:
        binding = formal_binding(state, fact)
    except ProposalPending:
        return False
    return bool(binding and binding["declaration"] == fact["declaration"]
                and binding["proposal"] == fact["proposal"] and binding["task"]["key"] == fact["task_key"])


def check_dispatch(state, binding, *, dispatch_id=None):
    if not binding:
        return
    scope = user_scope(state)
    if _digest(scope) != binding["goal_digest"]:
        raise ProposalPending("study_scope_changed", "User scope changed or halted. Reconcile with Analysis before launch.")
    task = binding["task"]
    needed = set(task["depends_on"])
    same = {}
    previous = None
    current = dispatch_id or getattr(state, "parent_dispatch_id", None)
    for fact in _all(state):
        if "diagnostic" in fact:
            continue
        if fact["declaration"] == binding["declaration"]:
            previous = fact
        if fact["proposal"] == binding["proposal"] and fact["goal_digest"] == binding["goal_digest"]:
            same[fact["task_key"]] = fact
    for key in needed:
        fact = same.get(key)
        if (not fact or not fact.get("receipt") or not _current_prerequisite(state, fact)
                or _decision(state, fact) != "continue"
                or fact["receipt"]["conformance"] != "passed"
                or not _pins_current(state, fact["receipt"])):
            raise ProposalPending("study_dependency_pending", "The prerequisite has no current verified Analysis decision.",
                                  prerequisite=key, owed_by="analysis",
                                  dispatch_id=(fact or {}).get("dispatch_id"))
    if previous:
        if previous["task_contract_digest"] != binding["task_contract_digest"]:
            raise ProposalPending("study_declaration_consumed", "This test already belongs to a different dispatch. "
                                  "Register a new test for a new comparison.", dispatch_id=previous["dispatch_id"])
        if previous["dispatch_id"] == current and not previous.get("receipt"):
            return
        if _decision(state, previous) != "retry":
            raise ProposalPending("study_already_dispatched", "Reconcile the existing dispatch or obtain an Analysis decision.",
                                  dispatch_id=previous["dispatch_id"], task_key=task["key"])


def bind_attempt(state, binding):
    """A worker recovery cannot attach a different physical child to a live attempt."""
    dispatch = getattr(state, "parent_dispatch_id", None)
    if not dispatch:
        raise ProposalPending("study_dispatch_missing", "Launch via the adopted study dispatch")
    path = _path(state, dispatch)
    with exclusive(path.parent / ".lock"):
        fact = _read(path)
        if ("diagnostic" in fact or fact.get("receipt")
                or fact["task_contract_digest"] != binding["task_contract_digest"]
                or fact.get("physical_child", state.run_id) != state.run_id):
            raise ProposalPending("study_child_conflict", "Reconcile the original study job before retrying.")
        if not fact.get("physical_child"):
            _save(state, {**fact, "physical_child": state.run_id})


def reserve_dispatch(state, identity, dispatch, *, diagnostic=None):
    """One accepted execution per task. Recovery reuses its original handle."""
    from core.formal_study import formal_binding
    root = _directory(state)
    root.mkdir(parents=True, exist_ok=True)
    with exclusive(root / ".lock"):
        path = _path(state, dispatch)
        if path.exists():
            old = _read(path)
            if (old.get("diagnostic") != diagnostic
                    or old.get("task_contract_digest") != identity.get("task_contract_digest")
                    or old.get("task_instance_uuid") != identity.get("task_instance_uuid")
                    or (diagnostic is not None and old["node_type"] != identity["node_type"])
                    or old["parent_run_id"] != state.run_id):
                raise ProposalPending("study_dispatch_conflict", "The dispatch belongs to another assignment")
            return old.get("receipt")
        fact = {"dispatch_id": dispatch, "parent_run_id": state.run_id,
                "started_at": datetime.now(UTC).isoformat()}
        from core.research_decisions import freeze

        if diagnostic is not None:
            fact.update(freeze(state, diagnostic=diagnostic))
            _save(state, {**fact, "diagnostic": diagnostic, "node_type": identity["node_type"],
                          "task_contract_digest": identity.get("task_contract_digest"),
                          "task_instance_uuid": identity.get("task_instance_uuid"),
                          "goal_digest": goal_digest(state)})
            return
        binding = formal_binding(state, identity)
        if not binding:
            raise ProposalPending("study_dispatch_missing", "The adopted study is unavailable")
        check_dispatch(state, binding, dispatch_id=dispatch)
        fact.update(freeze(state, binding=binding))
        _save(state, {key: binding[key] for key in (
            "task_instance_uuid", "task_contract_digest", "test_id", "goal_digest", "proposal", "prereg",
            "workflow", "declaration")} | {
                **fact, "task_key": binding["task"]["key"],
                "question_ids": list(binding["task"]["question_ids"])})


def _formal_result(state, fact, receipt):
    from core.formal_study import data_digest, formal_binding
    from nodes.experiment.tools.study_measurement import observations

    binding = None
    result = dict(conformance="missing", reason="No verified job observation", observations=[])
    try:
        binding = formal_binding(state, fact, historical=True)
        if binding and receipt["child_node_type"] == "experiment":
            result = observations(state, binding, receipt["child_run_id"], receipt["dispatch_id"])
    except (ProposalPending, ValueError, OSError, KeyError) as exc:
        result["reason"] = str(exc)[:300]
    if binding:
        contract = binding["execution_contract"]
        result.update(data_version=contract["data_version"], data_sha256=data_digest(contract),
                      max_remedies=contract["max_remedies"],
                      goal_sources=binding.get("goal_sources"))
    return {**{k: fact[k] for k in (
        "test_id", "task_key", "task_instance_uuid", "task_contract_digest", "proposal",
        "workflow", "prereg", "declaration", "question_ids")}, **result}


def record_return(state, receipt, *, diagnostic=False, dispatch_scope=None):
    """Called only on the host completion path. Unknown/unbound runs stay exploratory."""
    if not getattr(state, "project_root", None):
        return receipt
    dispatch = receipt["dispatch_id"]
    path = _path(state, dispatch)
    inferred = diagnostic and receipt["comparison"].get("inferred_after_return") is True
    if inferred:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        return receipt
    with exclusive(path.parent / ".lock"):
        if inferred and not path.exists():
            fact = {"dispatch_id": dispatch, "parent_run_id": state.run_id,
                    "started_at": datetime.now(UTC).isoformat(),
                    "diagnostic": receipt["comparison"], "node_type": receipt["child_node_type"],
                    "goal_digest": dispatch_scope}
        else:
            fact = _read(path)
        if (diagnostic != ("diagnostic" in fact)
                or (diagnostic and (fact["diagnostic"] != receipt["comparison"]
                                    or fact["node_type"] != receipt["child_node_type"]))
                or fact["parent_run_id"] != state.run_id
                or (fact.get("physical_child") and fact["physical_child"] != receipt["child_run_id"])):
            raise ProposalPending("study_dispatch_conflict", "Return does not belong to the selected parent and child")
        if fact.get("receipt"):
            prior = fact["receipt"]
            if any(prior[k] != receipt[k] for k in ("child_run_id", "comparison", "returned_artifacts")):
                raise ProposalPending("study_return_conflict", "A returned dispatch cannot replace its recorded evidence")
            return prior
        if diagnostic:
            comparison = fact["diagnostic"]
            result = dict(
                comparison_kind="diagnostic", test_id=None,
                task_key=comparison["source"]["artifact_id"],
                question_ids=comparison.get("question_ids", []),
                observations=[], conformance="not_applicable",
                reason=("Unplanned output. Interpret without assuming any prior decision rule."
                        if inferred else "Exploratory comparison. Assess its rule and limits."),
            )
        else:
            result = _formal_result(state, fact, receipt)
        receipt = {**receipt, **result, "returned_at": datetime.now(UTC).isoformat()}
        if result.get("input_integrity"):
            receipt.update(conformance="missing")
        elif receipt["child_status"] != "completed":
            detail = result.get("reason") or ""
            receipt.update(conformance="missing",
                           reason=f"Execution did not complete. {detail}"[:350])
        elif not _pins_current(state, receipt):
            receipt.update(conformance="missing", reason="Versioned output unavailable or changed")
        receipt["evidence_use"] = "verified_measurement" if receipt["conformance"] == "passed" else "diagnostic"
        fact["receipt"] = receipt
        _save(state, fact)
    state.append_transcript("study_returned", owed_by="analysis", **{k: receipt[k] for k in
        ("dispatch_id", "child_run_id", "test_id", "task_key", "conformance", "reason",
         "evidence_use", "input_integrity") if k in receipt})
    return receipt


def check_implementation(state, binding, *, runner, command, workdir):
    """Scientific verification only. Device and execution grants remain independent."""
    from nodes.experiment.tools.study_measurement import check_launch
    check_launch(state, binding, runner=runner, command=command, workdir=workdir)


def resolve_return(state, dispatch):
    if not isinstance(dispatch, str) or state.node_type != "analysis" or not state.project_root:
        return None
    path = _path(state, dispatch)
    if path.exists():
        return _read(path).get("receipt")
    return None


def validate_action(state, receipts, action, *, provisional, disposition, basis):
    if state.node_type != "analysis":
        raise ValueError("Only Analysis can interpret a returned comparison.")
    if not action and provisional:
        return
    if not action and receipts and all(r.get("comparison_kind") == "diagnostic" for r in receipts):
        action = "exploratory"
    if provisional or action not in ("continue", "retry", "revise", "exploratory", "stop"):
        raise ValueError("Choose study_action for each formal result, or record a provisional opinion.")
    for receipt in receipts:
        if resolve_return(state, receipt["dispatch_id"]) != receipt:
            raise ValueError("Select a verified return from this project and session.")
        if receipt.get("comparison_kind") == "diagnostic" and action in {"continue", "retry"}:
            raise ValueError("A diagnostic comparison cannot release or retry a formal test.")
        if action == "continue" and (receipt["conformance"] != "passed"
                or not _pins_current(state, receipt) or disposition != "retain"
                or basis not in ("existing_evidence", "supplemented_evidence")):
            raise ValueError("A missing, failed or changed measurement cannot release a dependent comparison.")
        if action == "retry" and (receipt.get("exhausted") or receipt.get("unsettled")
                                  or receipt.get("observations") or receipt["conformance"] == "passed"):
            raise ValueError("The registered branch ended. Keep the original result or propose a new test.")
    return action


def commit_action(state, receipts, action, save_report):
    """Check every decision before publishing even a single competing report."""
    from core.review_revision import _record
    with exclusive(_directory(state) / ".lock"):
        facts = []
        existing = None
        for receipt in receipts:
            fact = _read(_path(state, receipt["dispatch_id"]))
            if fact.get("receipt") != receipt:
                raise ValueError("The selected study result changed before the decision.")
            current = _pins_current(state, receipt)
            if "diagnostic" in fact:
                if action in {"continue", "retry"}:
                    raise ValueError("A diagnostic cannot release or retry a formal test.")
                fact["diagnostic_was_current"] = current
                facts.append(fact)
                continue
            if action == "continue" and not current:
                raise ValueError("The measurement changed before the decision.")
            prior = fact.get("assessment")
            if prior:
                # Only a loss of evidence can invalidate a release in place. Keep
                # the earlier exact opinion, disallow another release or rerun.
                if not current and fact["action"] == "continue" and action in ("revise", "exploratory", "stop"):
                    fact.setdefault("decision_history", []).append(
                        {"assessment": prior, "action": fact["action"], "reason": "evidence_changed"})
                elif action != fact["action"] or (existing and existing != prior):
                    raise ValueError("A different Analysis decision already cites this dispatch. Use a new revision.")
                else:
                    existing = prior
                    continue
            facts.append(fact)
        saved = save_report(existing)
        report = _record(state, saved["id"], saved["version"])
        pin = {"artifact_id": saved["id"], "version": saved["version"], "content_hash": report["content_hash"]}
        if existing and pin != existing:
            raise ValueError("The pinned Analysis report has changed.")
        changed = []
        for fact in facts:
            prior = fact.get("assessment")
            if prior == pin:
                # Replaying an old opinion neither closes a newly stale return
                # nor publishes a duplicate decision.
                continue
            if prior and "diagnostic" in fact:
                # A diagnostic opinion may be corrected. The prior assessment
                # stays attributable and neither revision authorizes a test.
                fact.setdefault("decision_history", []).append(
                    {"assessment": prior, "action": fact["action"],
                     "reason": "diagnostic_reassessment"})
            fact.update(assessment=pin, action=action)
            if not _decision(state, fact):
                raise ValueError("The Analysis report no longer verifies against this dispatch.")
            changed.append(fact)
        for fact in changed:
            _save(state, fact)
            state.append_transcript("study_decided", dispatch_id=fact["dispatch_id"],
                                    action=action, assessment_id=saved["id"])
        return saved


def review_bindings(state):
    """Deterministic version and evidence-use facts for the independent reviewer."""
    keys = (
        "dispatch_id", "test_id", "task_contract_digest", "question_ids", "declaration", "goal_digest",
        "returned_artifacts", "assessment", "action", "decision_history", "sources_current", "evidence_use",
        "goal_sources", "data_version", "data_sha256", "comparison", "max_remedies",
        "conformance", "reason", "observations", "exhausted", "input_integrity")
    # Preserve the exact fingerprints of settled, pre-existing formal tests.
    result = []
    for row in study_status(state):
        binding = {k: row.get(k) for k in keys}
        if row["owed_by"]:
            binding["owed_by"] = row["owed_by"]
        if row.get("comparison_kind"):
            binding["comparison_kind"] = row["comparison_kind"]
        result.append(binding)
    return result
