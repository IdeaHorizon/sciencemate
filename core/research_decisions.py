"""Scoped links between native Analysis choices and the checks actually commissioned.

The notebook is a private, rebuildable index of pins only. Dispatch facts own the
selection and the results. A report can interpret a result, never certify its own
forecast or release a formal test from this view.
"""

from __future__ import annotations

import json
import sqlite3

from core import study_feedback
from core.autonomous_learning import _principal
from core.research_learning import Notebook, digest
from core.side_effect_contract import promised_read_only
from shared.lib.scientific_assessments import pinned_assessment

_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, sqlite3.Error)
_FIELDS = ("artifact_id", "version", "content_hash")


def offer_read(graph, node, view):
    """Remember only a bounded set of fingerprints. Issuance alone proves no delivery."""
    version = graph.decision_version(node["id"], expected=node)
    if not version:
        raise ValueError("source changed during inspection")
    state = graph.state
    offers = state.hook_state.setdefault("_science_offers", {})
    offers[digest(view)] = dict(
        science_id=node["id"],
        version=version,
        owner=graph.owner,
        run=state.run_id,
        dispatch=state.parent_dispatch_id,
    )
    if len(offers) > 16:
        offers.pop(next(iter(offers)))


def acknowledge_reads(state, messages, turn, request_digest):
    """Only a whole inspected view in the last exchange can support recorded use."""
    offers = state.hook_state.get("_science_offers")
    if not offers:
        return
    for message in reversed(messages):
        if message.role == "assistant":
            break
        if message.role != "tool" or message.name != "research_learning":
            continue
        try:
            result = json.loads(message.content)
            if not isinstance(result, dict) or result.get("status") != "success":
                continue
            checksum = digest(result.get("view"))
        except (TypeError, ValueError):
            continue
        if pin := offers.pop(checksum, None):
            reads = state.hook_state.setdefault("_science_reads", {})
            key = pin["science_id"]
            reads.pop(key, None)
            reads[key] = dict(pin, turn=turn, request_digest=request_digest, view_digest=checksum)
            if len(reads) > 16:
                reads.pop(next(iter(reads)))
            state.append_transcript("science_input_delivered", **reads[key])


def use_read(state, item):
    """Retain a declared influence. It never certifies that the advice helped."""
    from core.research_learning import required
    from core.science_graph import Graph

    if not isinstance(item, dict) or item.keys() != {"science_id", "response", "reason"}:
        raise ValueError("Specify the inspected science_id, response and reason.")
    key = required(item["science_id"], 64)
    if item["response"] not in ("adopted", "modified", "rejected", "deferred"):
        raise ValueError("invalid history response")
    read = state.hook_state.get("_science_reads", {}).get(key)
    graph = Graph(state, read_only=True)
    if (
        not read
        or read["owner"] != graph.owner
        or read["run"] != state.run_id
        or read["dispatch"] != state.parent_dispatch_id
        or graph.decision_version(key) != read["version"]
    ):
        raise ValueError("Inspect the live source in a separate turn before citing this influence.")
    return dict(
        science_id=key,
        response=item["response"],
        reason=required(item["reason"], 500),
        version=read["version"],
        request_digest=read["request_digest"],
        turn=read["turn"],
        view_digest=read["view_digest"],
    )


def _scope(state, book):
    from core import research_target

    if not state.session_id or (book.tenant and not book.actor):
        return None
    goal = study_feedback.available_goal_digest(state)
    if not goal:
        return None
    target = research_target.binding(state)
    if state.node_type == "analysis":
        target = state.hook_state.get("_direction_target")
    return digest([book.scope, _principal(book), state.session_id, goal, target])


def _direction(state, source):
    record = pinned_assessment(state, source)
    meta = record.get("metadata") if record else None
    if meta and meta.get("direction_choice") and not meta.get("author_declared_provisional"):
        return meta


def selected(state, sources):
    """Resolve only explicit, versioned choices. No matching on Q-number or prose."""
    if not isinstance(sources, list) or not 1 <= len(sources) <= 4:
        raise ValueError("Choose one to four direction references.")
    refs = []
    for source in sources:
        if not _direction(state, source):
            raise ValueError(
                "Select a non-provisional Analysis direction from this session by version and hash."
            )
        ref = {k: source[k] for k in _FIELDS}
        if ref not in refs:
            refs.append(ref)
    return refs


def _pin(scope, source, meta):
    # The artifact content hash by itself does not cover the decision metadata.
    ref = {k: source[k] for k in _FIELDS}
    stamp = digest(meta)
    return dict(
        decision_id=digest(["direction-v1", scope, ref, stamp]), source=ref, metadata_digest=stamp
    )


def _index(state, scope, pin):
    if promised_read_only(state) is not None:
        return
    try:
        book = Notebook(state)
        if scope != _scope(state, book):
            return
        with book.transaction(write=True) as db:
            book._append(db, "science_direction:" + scope, pin["decision_id"], pin)
    except _ERRORS as exc:
        state.append_transcript("direction_index_deferred", reason=type(exc).__name__)


def record_delivery(state, report, goal):
    """Called after the parent checked dispatch owner, stage, target and goal."""
    if not report.get("direction_choice") or report.get("author_declared_provisional"):
        return
    try:
        if goal and goal == study_feedback.available_goal_digest(state):
            scope = _scope(state, Notebook(state, read_only=True))
            meta = _direction(state, report)
            if scope and meta and meta["direction_choice"] == report["direction_choice"]:
                pin = _pin(scope, report, meta)
                _index(state, scope, pin)
                return pin["decision_id"]
    except _ERRORS as exc:
        state.append_transcript("direction_index_deferred", reason=type(exc).__name__)


def freeze(state, *, diagnostic=None, binding=None):
    """Called under the study lock before execution. A failed index loses no link."""
    candidates = []
    if diagnostic and not diagnostic.get("inferred_after_return"):
        candidates = [diagnostic.get("source"), *diagnostic.get("direction_refs", ())]
    elif binding:
        from core.continuous_research import current_replan

        plan = current_replan(state) or {}
        test = dict(
            proposal=binding["proposal"],
            key=binding["task"]["key"],
            test_id=binding["test_id"],
            questions=list(binding["task"]["question_ids"]),
        )
        if plan.get("step") == "test" and test in plan.get("tests", ()):
            candidates = [plan.get("source")]
    if not candidates or promised_read_only(state) is not None:
        return {}
    try:
        scope = _scope(state, Notebook(state, read_only=True))
        if not scope:
            return {}
        pins = []
        for source in candidates:
            if source and (meta := _direction(state, source)):
                pin = _pin(scope, source, meta)
                if pin not in pins:
                    pins.append(pin)
        if pins:
            return {"direction_scope": scope, "direction_pins": pins}
    except _ERRORS as exc:
        state.append_transcript("direction_link_unavailable", reason=type(exc).__name__)
    return {}


def _stamp(path):
    try:
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    except OSError:
        return None


def changed(state):
    """Cheap refresh hints for raw evidence outside the versioned workspace catalog.

    A matching stat can only reuse the optional reminder. All actual reads and
    memory decisions still recheck original bytes and the current review.
    """
    return any(
        _stamp(path) != stamp for path, stamp in getattr(state, "_direction_files", {}).items()
    )


def _current(state, source, meta, watch=None):
    """Require the same opinion and all observed inputs, including measured premises."""
    from core.manuscript_evidence import _current_sources
    from core.review_revision import _record
    from nodes.analysis.tools.scientific_assessment import _evidence

    choice = meta.get("direction_choice") or {}
    if history := choice.get("history_use"):
        from core.science_graph import Graph

        graph = Graph(state, read_only=True)
        if watch is not None:
            for path in (graph.book.path, graph.book.path.with_name(graph.book.path.name + "-wal")):
                watch[path] = _stamp(path)
        if graph.decision_version(history["science_id"]) != history["version"]:
            return False
    premise = choice.get("decisive_premise") or {}
    sources = (premise.get("source"), premise.get("paired_measurement"))
    if watch is not None:
        from core.project_workspace import resolve_tool_path

        for row in (*sources, *(meta.get("evidence_observations") or [])):
            if row and row.get("path") and row.get("sha256"):
                path = resolve_tool_path(state, row.get("project_path") or row["path"], write=False)
                watch[path] = _stamp(path)
    record = _record(state, source["artifact_id"])
    if record["version"] != source["version"] or record["content_hash"] != source["content_hash"]:
        return False
    if meta.get("evidence_observations") and not _current_sources(state, meta):
        return False
    for item in sources:
        if item and item.get("status") in ("located", "counted"):
            (actual,) = _evidence(state, [item["path"]], [])
            if not item.get("sha256") or item["sha256"] != actual.get("sha256"):
                return False
    receipts = meta.get("study_comparison_results") or [meta.get("study_comparison_result")]
    for receipt in filter(None, receipts):
        # Reassessments can change the interpretation while every byte of the
        # measured outputs is unchanged. Only the current opinion may guide work.
        if meta.get("study_action"):
            fact = study_feedback._read(study_feedback._path(state, receipt["dispatch_id"]))
            if fact.get("assessment") != source or fact.get("receipt") != receipt:
                return False
        if not study_feedback._pins_current(state, receipt):
            return False
    return True


def reviewed_outcomes(state, receipts, reviews):
    """Analysis interpretations only. No score or truth label is inferred."""
    if not isinstance(reviews, list) or not 1 <= len(reviews) <= 12:
        raise ValueError("Provide one to twelve direction reviews.")
    scope = _scope(state, Notebook(state, read_only=True))
    known = {row["dispatch_id"]: row for row in receipts}
    seen = set()
    for review in reviews:
        if not isinstance(review, dict) or set(review) != {
            "decision_id",
            "dispatch_id",
            "outcome",
            "reason",
        }:
            raise ValueError("Provide the decision, dispatch, outcome and reason.")
        pair = review["dispatch_id"], review["decision_id"]
        reason = review["reason"]
        if (
            not all(isinstance(x, str) for x in (*pair, reason))
            or not reason.strip()
            or len(reason) > 800
        ):
            raise ValueError("Invalid direction reference or reason.")
        if pair in seen or review["outcome"] not in ("consistent", "contradicted", "unresolved"):
            raise ValueError("Select one interpretation per reviewed decision and dispatch.")
        seen.add(pair)
        receipt = known.get(pair[0])
        if not receipt or not scope:
            raise ValueError("Choose an actual comparison in this assessment.")
        fact = study_feedback._read(study_feedback._path(state, pair[0]))
        pin = next((p for p in fact.get("direction_pins", ()) if p["decision_id"] == pair[1]), None)
        if not pin or fact.get("direction_scope") != scope or fact["receipt"] != receipt:
            raise ValueError("Choose a direction bound to this comparison before dispatch.")
        if review["outcome"] != "unresolved":
            meta = _direction(state, pin["source"])
            if (
                not meta
                or _pin(scope, pin["source"], meta) != pin
                or not meta["direction_choice"].get("prediction")
                or not _current(state, pin["source"], meta)
                or receipt["child_status"] != "completed"
                or receipt.get("input_integrity")
                or not (receipt.get("returned_artifacts") or receipt.get("observations"))
                or not study_feedback._pins_current(state, receipt)
            ):
                raise ValueError(
                    "Without the original prediction and current result, record unresolved."
                )
    return reviews


def _check(state, row, key, watch):
    item = dict(dispatch_id=row["dispatch_id"], status="pending")
    if not row.get("returned_at"):
        return item
    item.update(
        assessment=row.get("assessment"),
        corrections=len(row.get("decision_history", [])),
        evidence_use=row.get("evidence_use"),
        outputs=row.get("returned_artifacts", []),
    )
    if not row.get("sources_current"):
        return dict(item, status="evidence_changed")
    if (
        row.get("child_status") != "completed"
        or row.get("input_integrity")
        or not (item["outputs"] or row.get("observations"))
    ):
        return dict(item, status="unresolved")
    if not item["assessment"]:
        return dict(item, status="awaiting_analysis")
    report = pinned_assessment(state, item["assessment"])
    if not report or row.get("owed_by") or not row.get("action"):
        return dict(item, status="review_required")
    meta = report["metadata"]
    if not _current(state, item["assessment"], meta, watch):
        return dict(item, status="review_required")
    # A direction judgment is specific to this dispatch and this choice.
    review = next(
        (
            r
            for r in meta.get("direction_reviews", ())
            if r["dispatch_id"] == row["dispatch_id"] and r["decision_id"] == key
        ),
        None,
    )
    return dict(
        item,
        status="assessed",
        action=row["action"],
        review=review,
        disposition=meta.get("disposition"),
        assessment_digest=digest(meta),
    )


def _view(state, scope, pin, rows, watch):
    key, source = pin["decision_id"], pin["source"]
    item = dict(decision_id=key, source=source, checks=[], status="review_required")
    try:
        meta = _direction(state, source)
        if not meta or _pin(scope, source, meta) != pin or not _current(state, source, meta, watch):
            return item
        checks = [
            _check(state, row, key, watch) for row in rows if pin in row.get("direction_pins", ())
        ]
        last = state.hook_state.get("_research_last_opinion") or {}
        if (
            meta.get("article_hold")
            or (last.get("pin") == source and last.get("hold"))
            or any(r["status"] in {"review_required", "evidence_changed"} for r in checks)
        ):
            return item
        item.update(checks=checks[-3:], check_count=len(checks), version=digest([key, checks]))
        status = "unresolved" if not checks else checks[-1]["status"]
        return dict(
            item,
            status=status,
            **{k: v for k, v in meta["direction_choice"].items() if k != "decisive_premise"},
        )
    except _ERRORS:
        return item


def snapshot(state, *, limit=3, rows=None, decision_id=None, watch=None):
    """Newest current-session decisions, with linked results. Never expose stale text."""
    if state.node_type not in ("analysis", "_orchestrator") or not 1 <= limit <= 8:
        return []
    try:
        book = Notebook(state, read_only=True)
        scope = _scope(state, book)
        if not scope:
            return []
        pins = {}
        if book.path.is_file():
            with book.transaction() as db:
                records = db.execute(
                    "SELECT id,body FROM events WHERE scope=? AND kind=? AND (? IS NULL OR id=?) "
                    "ORDER BY stamp DESC LIMIT ?",
                    (book.scope, "science_direction:" + scope, decision_id, decision_id, limit),
                )
                pins = {r[0]: json.loads(r[1]) for r in records}
        if rows is None:
            rows = study_feedback.direction_rows(state, scope, decision_id)
        linked = [row for row in rows if row.get("direction_scope") == scope]
        # A return/reassessment can concern an older decision. Give it priority
        # even when the optional notebook index has not caught up.
        selected = {}
        last = state.hook_state.get("_research_last_opinion") or {}
        if last.get("decision_id") in pins:
            selected[last["decision_id"]] = pins[last["decision_id"]]
        for row in reversed(linked):
            for pin in row["direction_pins"]:
                if decision_id is None or pin["decision_id"] == decision_id:
                    selected.setdefault(pin["decision_id"], pin)
        selected.update(pins)
        if watch is not None and selected and state.project_root:
            directory = study_feedback._directory(state)
            watch[directory] = _stamp(directory)
        return [_view(state, scope, pin, linked, watch) for pin in list(selected.values())[:limit]]
    except _ERRORS:
        return []


def dependency(state, decision_id):
    if not isinstance(decision_id, str) or len(decision_id) != 64:
        return None
    items = snapshot(state, decision_id=decision_id, limit=1)
    if items and items[0]["status"] != "review_required":
        return items[0]["version"]
