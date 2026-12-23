"""Bind an Analysis opinion to a particular open question and its actual evidence.

The orchestrator retains just report references. A comparison returning, an
issue disappearing from a plan, or another child succeeding never closes it.
"""

from __future__ import annotations

from core import research_claims, research_issues, study_feedback
from core.artifact_provenance import true_producer
from core.continuous_research import enabled
from core.research_learning import digest
from core.scientific_questions import substance
from shared.lib.artifact_policy import is_empirical_result, research_evidence_role
from shared.lib.scientific_assessments import pinned_assessment

_REVIEWS = "_research_issue_reviews"
_EPOCH = "_issue_review_epoch"
_INVALID = (OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError, AttributeError)

SCHEMA = {
    "type": "array",
    "description": (
        "Continuous research only. Optional judgments on specific issues. Cite original evidence "
        "via evidence_refs (from evidence_paths or artifact_ids) or a dispatch_id selected in "
        "study_dispatch_id or study_dispatch_ids and bound in advance to this issue. "
        "Use irrelevant only for the current manuscript_case, explaining why its revised claim "
        "is independent of this issue."
    ),
    "items": {
        "type": "object",
        "properties": {
            "issue_id": {"type": "string"},
            "disposition": {"type": "string", "enum": ["addressed", "challenged", "irrelevant"]},
            "basis": {"type": "string"},
            "evidence_refs": {"type": "array", "items": {"type": "string"}},
            "dispatch_id": {"type": "string"},
        },
        "required": ["issue_id", "disposition", "basis"],
        "additionalProperties": False,
    },
}


def _context(state):
    """Use existing host receipts, not timestamps or a model-authored success flag."""
    goal = study_feedback.available_goal_digest(state)
    receipts = {
        r["dispatch_id"]: r
        for r in study_feedback.study_status(state)
        if goal and r["goal_digest"] == goal
    }
    versions = research_issues.scoped_versions(state)
    return receipts, research_claims.questions(versions)


def _dependencies(issue, receipts, questions):
    """A new relevant comparison or revised hypothesis merits a fresh look."""
    pin = research_issues.fingerprint(issue)
    associated = sorted(
        r["dispatch_id"]
        for r in receipts.values()
        if ((r.get("comparison") or {}).get("issue_pins") or {}).get(issue["id"]) == pin
    )
    judgment = substance(questions.get(issue.get("question_id"), {}))
    # Changing the next experiment need not reopen a proven proposition.
    judgment.pop("next_test", None)
    return digest([pin, associated, judgment])


def _matches(issue, row):
    comparison = row.get("comparison") or {}
    return (
        issue["id"] in (comparison.get("issue_ids") or [])
        and (comparison.get("issue_pins") or {}).get(issue["id"])
        == research_issues.fingerprint(issue)
        and not comparison.get("inferred_after_return")
        and row.get("sources_current")
        and row.get("child_status") == "completed"
        and row.get("conformance") in {"passed", "not_applicable"}
        and bool(row.get("returned_artifacts"))
    )


def bind_reviews(state, reviews, metadata, selected, paths):
    """Validate optional issue-level assertions before the typed report is saved."""
    if not research_issues.enabled(state) or state.node_type != "analysis":
        raise ValueError("issue_reviews requires a continuous research Analysis task.")
    if not isinstance(reviews, list):
        raise ValueError("Provide an array of issue_reviews.")
    issues = {row["id"]: row for row in research_issues.current(state)["issues"]}
    receipts, questions = _context(state)
    evidence = metadata["evidence_observations"]
    sources = {
        key: idx
        for idx, item in enumerate(evidence)
        for key in (item.get("artifact_id"), item.get("path"), item.get("project_path"))
        if key
    }
    sources.update({p: i for i, p in enumerate(paths or []) if isinstance(p, str)})
    bound = {}
    for review in reviews:
        if not isinstance(review, dict):
            raise ValueError("Each issue review must identify an issue and the evidence.")
        key = review.get("issue_id")
        action, basis = review.get("disposition"), review.get("basis")
        if not isinstance(key, str) or key not in issues or key in bound:
            raise ValueError("Use each exact current research issue_id once.")
        if (
            action not in ("addressed", "challenged", "irrelevant")
            or not isinstance(basis, str)
            or not basis.strip()
        ):
            raise ValueError("Explain why the issue is addressed, challenged or irrelevant.")
        issue = issues[key]
        if action == "irrelevant":
            claim = (metadata.get("manuscript_case") or {}).get("claim")
            if (
                not isinstance(claim, str)
                or not claim.strip()
                or claim.split() == issue["claim"].split()
            ):
                raise ValueError(
                    "Explain why a revised manuscript_case.claim no longer relies on this issue."
                )
        elif action == "addressed" and metadata["declared_basis"] not in {
            "existing_evidence",
            "supplemented_evidence",
        }:
            raise ValueError("An issue cannot be addressed on insufficient evidence.")
        dispatch, refs = review.get("dispatch_id"), review.get("evidence_refs", [])
        if not isinstance(refs, list) or not all(
            isinstance(ref, str) and ref in sources for ref in refs
        ):
            raise ValueError(
                "Each evidence_ref must name an actual evidence_path or artifact_id in this report."
            )
        if action != "irrelevant" and not (refs or dispatch):
            raise ValueError("Cite checkable evidence_refs or a bound comparison dispatch_id.")
        if dispatch is not None:
            if (
                not isinstance(dispatch, str)
                or not any(r["dispatch_id"] == dispatch for r in selected)
                or not _matches(issue, receipts.get(dispatch, {}))
            ):
                raise ValueError(
                    "Select a current completed comparison bound in advance to this issue."
                )
        indices = sorted({sources[ref] for ref in refs})
        for idx in indices:
            item = evidence[idx]
            if item.get("status") != "available":
                raise ValueError("The cited source is unavailable.")
            if identifier := item.get("artifact_id"):
                from core.review_revision import _record

                source = _record(state, identifier)
                kind = source["type"]
                if not source.get("content") or not (
                    research_evidence_role(kind) == "result" or is_empirical_result(kind)
                ):
                    raise ValueError("Cite the original evidence, not a plan or an opinion.")
                if any(
                    r["dispatch_id"] != dispatch
                    and (r.get("comparison") or {}).get("issue_ids")
                    and any(
                        p["artifact_id"] == identifier and p["version"] == item["version"]
                        for p in r["returned_artifacts"]
                    )
                    for r in receipts.values()
                ):
                    raise ValueError(
                        "Cite the comparison dispatch_id for this issue-bound artifact."
                    )
            elif not item.get("sha256") or not item.get("bytes"):
                raise ValueError("Cite a nonempty, verifiable file or a bounded source excerpt.")
        bound[key] = dict(
            disposition=action,
            basis=basis.strip(),
            source_indices=indices,
            dispatch_id=dispatch,
            dependencies=_dependencies(issue, receipts, questions),
        )
    return bound


def note_assessment(state, launch, result):
    """One native result per question. Parallel conflicting reviews require reconciliation."""
    if not enabled(state) or result.get("child_status") != "completed":
        return
    report = result.get("returned_assessment") or {}
    pin = {k: report.get(k) for k in ("artifact_id", "version", "content_hash")}
    goal = launch.get("study_goal_digest")
    if not goal or not pin["artifact_id"] or goal != study_feedback.available_goal_digest(state):
        return
    record = pinned_assessment(state, pin)
    if not record:
        return
    meta = record["metadata"]
    if (
        meta.get("author_declared_provisional")
        or not isinstance(meta.get("issue_reviews"), dict)
        or not meta["issue_reviews"]
        or true_producer(record)[1] != result.get("child_run_id")
        or meta.get("parent_run_id") != state.run_id
        or not launch.get("dispatch_id")
        or meta.get("parent_dispatch_id") != launch["dispatch_id"]
    ):
        return
    reviews = state.hook_state.setdefault(_REVIEWS, {})
    for key, row in meta["issue_reviews"].items():
        if not isinstance(row, dict) or not row.get("disposition"):
            continue
        previous = reviews.get(key, {})
        if previous.get("report") == pin:
            continue
        conflict = previous.get("goal") == goal and previous.get("epoch", 0) > launch.get(
            "issue_review_epoch", 0
        )
        if row["disposition"] == "irrelevant":
            # A narrower paper can set aside a previous dispute only if the
            # reviewer had access to the most recent challenge.
            if conflict:
                previous["stale_exclusion"] = pin
            continue
        epoch = state.hook_state.get(_EPOCH, 0) + 1
        state.hook_state[_EPOCH] = epoch
        reviews[key] = dict(epoch=epoch, report=pin, goal=goal, conflict=conflict)
        # A new challenge invalidates even a prior article-specific exclusion.
        from core.manuscript_evidence import _REVIEW, invalidate_review

        if key in (state.hook_state.get(_REVIEW) or {}).get("issues", {}):
            invalidate_review(state)
        state.append_transcript(
            "research_issue_reviewed", issue_id=key, report=pin, conflict=conflict
        )


def _status(state, issue, entry, context):
    from core.manuscript_evidence import _current_sources

    pin = entry["report"]
    record = pinned_assessment(state, pin)
    meta = record["metadata"] if record else {}
    row = (meta.get("issue_reviews") or {}).get(issue["id"])
    receipts, facts = context
    if (
        not row
        or entry["conflict"]
        or meta.get("author_declared_provisional")
        or row["dependencies"] != _dependencies(issue, receipts, facts)
    ):
        return "stale"
    if dispatch := row.get("dispatch_id"):
        receipt = receipts.get(dispatch, {})
        if (
            not _matches(issue, receipt)
            or receipt.get("assessment") != pin
            or not receipt.get("action")
        ):
            return "stale"
    sources = [meta["evidence_observations"][i] for i in row["source_indices"]]
    if not sources and not dispatch and row["disposition"] != "irrelevant":
        return "stale"
    if sources and not _current_sources(state, {"evidence_observations": sources}):
        return "stale"
    for item in sources:
        if item.get("artifact_id"):
            from core.kb_file_evidence import pinned_artifact_record

            if not pinned_artifact_record(state, {**item, "sha256": item["content_hash"]}):
                return "stale"
    return row["disposition"]


def _resolve(state, issues, article=None):
    """Return statuses and specific supporting opinions. Exclusions apply to just this case."""
    goal = study_feedback.available_goal_digest(state)
    outstanding = {issue["id"]: "open" for issue in issues}
    pins = {}
    if not goal or not issues or not enabled(state):
        return outstanding, pins
    opinions = state.hook_state.get(_REVIEWS, {})
    context = None
    exclusion = (
        (pinned_assessment(state, article) or {}).get("metadata", {}).get("issue_reviews", {})
    )
    for issue in issues:
        key = issue["id"]
        if exclusion.get(key, {}).get("disposition") == "irrelevant":
            entry = {
                "report": article,
                "conflict": opinions.get(key, {}).get("stale_exclusion") == article,
            }
        else:
            entry = opinions.get(key)
            if not entry or entry["goal"] != goal:
                continue
        if context is None:
            context = _context(state)
        outstanding[key] = _status(state, issue, entry, context)
        pins[key] = entry["report"]
    return outstanding, pins


def statuses(state, issues):
    """Active research keeps excluded questions open beyond the individual article."""
    try:
        return _resolve(state, issues)[0]
    except _INVALID:
        return {issue["id"]: "stale" for issue in issues}


def coverage(state, article=None):
    """Recheck dependencies at commission time. Unreadable records block only this article."""
    try:
        issues = [r for r in research_issues.current(state)["issues"] if r["role"] == "critical"]
        states, pins = _resolve(state, issues, article)
        pending = [
            dict(issue_id=r["id"], question=r["question"], claim=r["claim"], status=states[r["id"]])
            for r in issues
            if states[r["id"]] not in {"addressed", "irrelevant"}
        ]
        return pins, pending
    except _INVALID:
        return {}, [
            {"status": "unverified", "question": "无法核实当前研究问题或证据，请先恢复原始记录。"}
        ]
