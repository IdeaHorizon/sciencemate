"""Continuous scientific responsibility and evidence dependencies, not a stage machine.

The ordinary Core loop still owns execution, recovery, cancellation and child calls.
This workspace remembers one research owner and a small, optional reasoning graph.
File identity is observed by the host; scientific judgments remain attributed opinions.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
from core.measurement_records import observed_builds
from shared.lib import filelock


def _directory(state):
    if not state.project_worktree:
        raise ValueError("A research workspace needs an actual project worktree")
    return Path(state.project_worktree) / "paper" / "research_reasoning"


def _control(state):
    if not state.project_worktree:
        raise ValueError("A research workspace needs an actual project worktree")
    return Path(state.project_worktree) / ".research" / "runtime" / "research_owner"


def _owner(state):
    path = _control(state) / "owner.json"
    if not path.exists():
        return None
    owner = json.loads(path.read_text())
    if (owner["project_id"], owner["session_id"]) != (state.project_id, state.session_id):
        raise ValueError("Research owner belongs to another project/session")
    return owner


@contextmanager
def transaction(state):
    directory = _directory(state)
    control = _control(state)
    control.mkdir(parents=True, exist_ok=True)
    with filelock.exclusive(control / "lock"):
        path = directory / "workspace.json"
        work = json.loads(path.read_text()) if path.exists() else {
            "schema": 2, "project_id": state.project_id,
            "revision": 0, "records": {}, "events": []}
        if work["project_id"] != state.project_id:
            raise ValueError("Research reasoning belongs to another project")
        before = json.dumps(work, sort_keys=True)
        yield work
        if json.dumps(work, sort_keys=True) != before:
            work["revision"] += 1
            directory.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(work, ensure_ascii=False, indent=2) + "\n")
            os.replace(temporary, path)


def _event(work, state, kind, **fields):
    work["events"].append({"at": datetime.now(timezone.utc).isoformat(),
        "run_id": state.run_id, "session_id": state.session_id, "kind": kind, **fields})


def bind_owner(state):
    control = _control(state)
    control.mkdir(parents=True, exist_ok=True)
    with filelock.exclusive(control / "lock"):
        owner = _owner(state)
        if owner and owner["run_id"] != state.run_id:
            raise ValueError("This session already has a research owner; resume that exact run")
        if not owner:
            owner = {"run_id": state.run_id, "node_type": state.node_type,
                "project_id": state.project_id, "session_id": state.session_id,
                "task_instance_uuid": state.task_instance_uuid,
                "task_contract_digest": state.task_contract_digest}
        attempt = str(state.platform_attempt_id or "local")
        clocks = owner.setdefault("attempt_clocks", {})
        if attempt not in clocks:
            clocks[attempt] = datetime.now(timezone.utc).isoformat()
            temporary = control / "owner.tmp"
            temporary.write_text(json.dumps(owner) + "\n")
            os.replace(temporary, control / "owner.json")
            state.append_transcript("research_owner_bound", owner_run_id=state.run_id, attempt_id=attempt)


def _observe(state, paths, *, allow_missing=False):
    root = Path(state.project_worktree).resolve()
    observed = []
    for name in paths:
        requested = root / name
        path = requested.resolve()
        if allow_missing:
            # Historical references were normalized on publication. Keep that
            # original name even after deletion or a change of symlink target.
            if not requested.is_relative_to(root) or ".." in requested.parts:
                raise ValueError("Evidence reference must remain inside the project worktree")
            if not path.is_relative_to(root) or not path.is_file():
                observed.append({"path": str(requested.relative_to(root)), "sha256": None})
                continue
        if not path.is_relative_to(root):
            raise ValueError("Evidence reference must remain inside the project worktree")
        if not path.is_file():
            raise ValueError(f"Evidence file does not exist: {name}")
        with path.open("rb") as stream:
            identity = requested if allow_missing else path
            observed.append({"path": str(identity.relative_to(root)),
                             "sha256": hashlib.file_digest(stream, "sha256").hexdigest()})
    return observed


def _refresh(state, work):
    """Changed evidence/decisions invalidate dependent reasoning, never certify truth."""
    records = work["records"]
    current_digests = {}
    def matches(ref):
        path = ref["path"]
        if path not in current_digests:
            try:
                current_digests[path] = _observe(state, [path])[0]["sha256"]
            except (OSError, ValueError):
                current_digests[path] = None
        return current_digests[path] == ref["sha256"]
    for row in records.values():
        for ref in (*row["evidence"], *row.get("issue_evidence_at_response", []),
                    *row.get("issue_evidence_linked_later", [])):
            if not matches(ref):
                row["needs_reassessment"] = True
        footprint = row.get("manuscript_revision_observed", [])
        if footprint:
            # Changed prose is not mechanically a changed scientific premise.
            # Preserve byte scope without reopening research after every edit.
            row["manuscript_changed_since_response"] = not all(matches(ref) for ref in footprint)
    changed = True
    while changed:
        changed = False
        for row in records.values():
            stale = any(records[key]["revision"] != version or
                        (key != row.get("subject_issue") and records[key]["needs_reassessment"])
                        for key, version in row["dependencies"].items())
            if stale and not row["needs_reassessment"]:
                row["needs_reassessment"] = True
                changed = True


def read_workspace(state):
    with transaction(state) as work:
        _refresh(state, work)
        issue_states = {}
        for key, row in work["records"].items():
            if row["kind"] != "issue":
                continue
            response = work["records"].get(row.get("response_key"))
            issue_states[key] = ("open" if not response else "needs_reassessment"
                if response["needs_reassessment"] else "unresolved"
                if response["disposition"] == "unresolved" else "addressed_opinion")
        return {**json.loads(json.dumps(work)), "owner": _owner(state), "issue_states": issue_states}


def measured_evidence(state, groups):
    """Bind downstream reasoning to the actual producer, raw inputs and derived files."""
    expected = {}
    builds = observed_builds(state) if groups else {}
    for group in groups:
        receipt = builds.get(group)
        if not receipt:
            raise ValueError(f"No observed calculation for group {group}")
        for path, digest in receipt["files"].items():
            if path in expected and expected[path] != digest:
                raise ValueError(f"Measured groups reference different revisions of {path}")
            expected[path] = digest
    return expected


def remember(state, *, key, kind, text, evidence_paths=(), depends_on=(),
             disposition="open", manuscript_paths=(), measurement_groups=(), quantity_keys=()):
    with transaction(state) as work:
        row = _record(state, work, key=key, kind=kind, text=text, evidence_paths=evidence_paths,
                      depends_on=depends_on, disposition=disposition, manuscript_paths=manuscript_paths,
                      measurement_groups=measurement_groups, quantity_keys=quantity_keys)
        return json.loads(json.dumps(row))


def _issue_sources(state, issue):
    evidence = issue["evidence"]
    current = {item["path"]: item["sha256"] for item in _observe(
        state, dict.fromkeys(ref["path"] for ref in evidence), allow_missing=True)}
    return [{**ref, "current_sha256": current[ref["path"]]} for ref in evidence]


def read_issue(state, key):
    with transaction(state) as work:
        issue = work["records"].get(key)
        if not issue or issue["kind"] != "issue":
            raise ValueError("Select the actual existing issue")
        return {"key": key, "account": issue["text"], "references": _issue_sources(state, issue),
                "quantity_keys": issue.get("quantity_keys", [])}


def plan_research_action(state, *, key, text, issue_key):
    with transaction(state) as work:
        _record(state, work, key=key, kind="next_action", text=text, issue_key=issue_key)
        if not issue_key:
            return []
        return _issue_sources(state, work["records"][issue_key])


def _record(state, work, *, key, kind, text, evidence_paths=(), depends_on=(),
             disposition="open", manuscript_paths=(), measurement_groups=(), quantity_keys=(), issue_key=None, answer=None, captured_evidence=None):
    if kind not in {"question", "claim", "alternative", "issue", "decision", "next_action"}:
        raise ValueError("Unknown research record kind")
    if not key or not text.strip():
        raise ValueError("A research record needs its stable key and actual reasoning")
    expected = measured_evidence(state, measurement_groups)
    evidence = (captured_evidence if captured_evidence is not None else
                _observe(state, dict.fromkeys([*evidence_paths, *expected])))
    if any(row["path"] in expected and expected[row["path"]] != row["sha256"] for row in evidence):
        raise ValueError("Measured inputs or outputs have changed. Recheck the recorded calculation.")
    _refresh(state, work)
    if issue_key:
        issue = work["records"].get(issue_key)
        if not issue or issue["kind"] != "issue":
            raise ValueError("Select the actual existing issue")
        depends_on = [issue_key, *issue["dependencies"], *depends_on]
    missing = set(depends_on) - work["records"].keys()
    if missing or key in depends_on:
        raise ValueError("Dependencies must name existing other records")
    def reaches(target, seen):
        if target == key:
            return True
        if target in seen:
            return False
        return any(reaches(child, seen | {target})
                   for child in work["records"][target]["dependencies"])
    if any(reaches(target, set()) for target in depends_on):
        raise ValueError("Research dependencies must not contain a cycle")
    previous = work["records"].get(key)
    row = {"key": key, "kind": kind, "text": text, "disposition": disposition,
        "evidence": evidence, "dependencies": {k: work["records"][k]["revision"] for k in depends_on},
        "manuscript_paths": list(manuscript_paths), "needs_reassessment": False,
        "scientific_approval_implied": False}
    if issue_key:
        row["subject_issue"] = issue_key
    if answer is not None:
        row.update(answer)
        digests = {ref["path"]: ref["sha256"] for ref in evidence}
        row["cited_readings"] = [ref for ref in answer.get("cited_readings", ())
                                 if digests.get(ref["path"]) == ref["sha256"]]
    if quantity_keys:
        row["quantity_keys"] = list(dict.fromkeys(quantity_keys))
    if measurement_groups:
        row["measurement_groups"] = list(dict.fromkeys(measurement_groups))
    if previous and all(previous.get(k) == v for k, v in row.items()) and (
            previous.get("subject_issue") == row.get("subject_issue") and
            previous.get("measurement_groups") == row.get("measurement_groups") and
            previous.get("quantity_keys") == row.get("quantity_keys")):
        return previous
    row["revision"] = (previous or {}).get("revision", 0) + 1
    work["records"][key] = row
    _event(work, state, "reasoning_recorded", key=key, previous=previous, current=row)
    _refresh(state, work)
    return row


def _review_sources(root, references):
    """Keep the project path and identity captured by the reviewer, even after an edit."""
    sources = []
    for ref in references or ():
        if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
            continue
        path = root / ref["path"]
        digest = ref.get("sha256")
        if (not path.is_relative_to(root) or ".." in path.parts
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            continue
        source = {"path": path.relative_to(root).as_posix(), "sha256": digest}
        if isinstance(ref.get("location"), str) and ref["location"]:
            source["location"] = ref["location"]
        if source not in sources:
            sources.append(source)
    return sources


def import_review_issue(state, key, text, references, manuscript=(), *, replace=False):
    """Import an authenticated public finding. A repeated receipt preserves its response."""
    root = Path(state.project_worktree).resolve()
    sources = _review_sources(root, references)
    passages = list(dict.fromkeys(ref["path"] for ref in _review_sources(root, manuscript)))
    with transaction(state) as work:
        row = work["records"].get(key)
        if row is None or (replace and row["text"] != text):
            _record(state, work, key=key, kind="issue", text=text, captured_evidence=sources,
                    manuscript_paths=passages)
        elif sources != row["evidence"] or passages != row["manuscript_paths"]:
            # Enrich an older saved issue without relabeling today's evidence as
            # something the previous author observed when answering.
            row.update(evidence=sources, manuscript_paths=passages)
            reply = work["records"].get(row.get("response_key"))
            if reply is not None:
                accounted = {ref["path"] for field in ("evidence", "manuscript_revision_observed",
                             "issue_evidence_at_response") for ref in reply.get(field, ())}
                reply["issue_evidence_linked_later"] = [ref for ref in sources if ref["path"] not in accounted]
            _event(work, state, "review_sources_linked", key=key, sources=sources)
            _refresh(state, work)


def observe_review(state, critique_id, stamp, native):
    """Record authenticated objections without adopting the reviewer's verdict."""
    from core.review_revision import current_concern_references, subject_context
    concerns = native.get("concerns") or []
    context = {}
    if any(isinstance(row, dict) and row.get("revision_origin") for row in concerns):
        try:
            _, context = subject_context(state, (native.get("review_subject") or {}).get("artifact_id") or "")
        except (ValueError, OSError, TypeError):
            # Keep the original cited identities if the frozen dialogue is unavailable.
            pass
    assessments = (native.get("revision_review") or {}).get("assessments") or []
    issues = {}
    for number, concern in enumerate(concerns, 1):
        if not isinstance(concern, dict):
            continue
        key = f"review:{critique_id}:{stamp}:{concern.get('concern_id') or number}"
        text = json.dumps({"source": "authenticated reviewer opinion, not an established error",
                           "critique_id": critique_id, "content_hash": stamp,
                           "review_subject": native.get("review_subject"), "concern": concern}, ensure_ascii=False)
        import_review_issue(state, key, text, current_concern_references(concern, context, assessments))
        issues[str(concern.get("concern_id") or number)] = key
    return issues


def record_execution(state, key, result):
    """Bind a research action to an actual Core child; execution is not interpretation."""
    with transaction(state) as work:
        row = work["records"][key]
        execution = {field: result.get(field) for field in (
            "child_run_id", "child_node_type", "child_status", "status", "error", "all_child_artifacts")}
        execution["accepted_child"] = bool(result.get("child_run_id"))
        if row.get("execution") == execution:
            return
        row["execution"] = execution
        row["interpretation_pending"] = True
        row["revision"] += 1
        _event(work, state, "research_action_returned", key=key, execution=execution)
        _refresh(state, work)


def address_issue(state, *, issue_key, reasoning, disposition,
                  evidence_paths=(), work_keys=(), manuscript_paths=(), measurement_groups=(), quantity_keys=(),
                  cited_readings=()):
    if disposition not in {"corrected", "rebutted", "unresolved"}:
        raise ValueError("Disposition must be corrected, rebutted or unresolved")
    with transaction(state) as work:
        records = work["records"]
        issue = records.get(issue_key)
        if not issue or issue["kind"] != "issue":
            raise ValueError("Select the actual existing issue")
        if any(records.get(key, {}).get("kind") != "next_action" or
               not records[key].get("execution") for key in work_keys):
            raise ValueError("Work references must name actual attempted research actions")
        # The objection identifies what is being answered. It can describe a
        # superseded number, or a file that the correction itself replaced.
        # Observe its sources anew without claiming the author checked them.
        footprint = _observe(state, manuscript_paths)
        output_paths = {ref["path"] for ref in footprint}
        original_sources = _observe(state, (ref["path"] for ref in issue["evidence"]
                                            if ref["path"] not in output_paths), allow_missing=True)
        key = "response:" + issue_key
        prior_revision = records[key]["revision"] if issue.get("response_key") == key and key in records else None
        row = _record(state, work, key=key, kind="decision", text=reasoning, disposition=disposition,
                      issue_key=issue_key, depends_on=work_keys, evidence_paths=evidence_paths,
                      manuscript_paths=manuscript_paths, measurement_groups=measurement_groups,
                      quantity_keys=quantity_keys, answer={"issue_evidence_at_response": original_sources,
                          "manuscript_revision_observed": footprint, "cited_readings": cited_readings})
        issue["response_key"] = key
        for work_key in work_keys:
            action = records[work_key]
            action["interpretation_pending"] = False
            action["interpretation_key"] = key
        if row["revision"] != prior_revision:
            _event(work, state, "issue_answered", issue_key=issue_key, response_key=key,
                   response_revision=row["revision"], disposition=disposition, manuscript_revision_observed=footprint)
        return json.loads(json.dumps(row))
