"""Public scientific objections from a real reviewer, independently of a final opinion."""
import json
import re

from core.ledger import sha256_text
from core.review_revision import capture_references


def _subject(state, identifier, pin=None):
    record = state.read_artifact(identifier) if identifier else None
    if pin is not None:
        if (not isinstance(pin, dict) or pin.get("artifact_id") != identifier
                or type(pin.get("version")) is not int or not pin.get("content_hash")):
            return None
        if (record or {}).get("version") != pin["version"]:
            from core.review_revision import _record
            try:
                record = _record(state, identifier, pin["version"])
            except ValueError:
                return None
        if (record or {}).get("content_hash") != pin["content_hash"]:
            return None
    if (not record or record.get("type") != "manuscript"
            or record.get("content_hash") != sha256_text(record.get("content") or "")):
        return None
    return {"artifact_id": identifier, "version": record["version"], "content_hash": record["content_hash"],
            "pdf_sha256": (record.get("metadata") or {}).get("pdf_sha256")}


def _finding_references(state, paths):
    """Keep a scientific observation even when an optional locator cannot be fingerprinted."""
    bound = []
    unbound = []
    for path in paths:
        try:
            bound.extend(capture_references(state, [{"path": path}]))
            continue
        except (OSError, ValueError) as exc:
            reason = str(exc)
        # Accept the ordinary file:line citation while still validating the underlying
        # file through the same project/library permissions and byte fingerprint.
        match = re.fullmatch(r"(.+):([1-9][0-9]*)", path)
        if match:
            try:
                bound.extend(capture_references(state, [{"path": match[1], "location": "line " + match[2]}]))
                continue
            except (OSError, ValueError) as exc:
                reason = str(exc)
        unbound.append({"requested_locator": path, "status": "unverified", "reason": reason})
    return bound, unbound


def publish(state, subject_id, key: str, text: str, evidence_paths=(), manuscript_paths=()):
    from core.approvals import current_operation
    if not key.strip() or not text.strip():
        raise ValueError("A reviewer can publish an issue with its evidence and affected passages. The author adjudicates it.")
    inputs = state.hook_state.get("node_inputs") or {}
    assigned = inputs.get("artifact_id") or inputs.get("review_target")
    if assigned and subject_id and assigned != subject_id:
        raise ValueError("The finding belongs to a different manuscript assignment")
    subject = _subject(state, subject_id or assigned)
    if not subject or state.node_type != "_reviewer":
        raise ValueError("Publish a manuscript finding only from its assigned native reviewer.")
    pin = inputs.get("project_review_assignment") or inputs.get("review_subject")
    if pin and any(pin.get(field) != subject[field] for field in ("artifact_id", "version", "content_hash")):
        raise ValueError("The assigned manuscript revision has changed. Select its current review subject.")
    evidence, unbound_evidence = _finding_references(state, evidence_paths)
    passages, unbound_passages = _finding_references(state, manuscript_paths)
    finding = {"key": key, "text": text, "subject": subject, "reviewer_run_id": state.run_id,
               "evidence": evidence, "manuscript": passages}
    if unbound_evidence or unbound_passages:
        finding["unbound_references"] = {"evidence": unbound_evidence, "manuscript": unbound_passages}
    # The reviewer owns this run's public event. No author file or private scratchpad is touched.
    op = current_operation(state) or {}
    state.append_transcript("review_finding_published", finding=finding, tool_call_id=op.get("tool_call_id"),
                            dispatch_anchor=op.get("dispatch_anchor"), arguments=op.get("arguments"))
    return {"status": "success", "published_finding": finding, "complete_review": False}


def _published(child):
    with (child / "transcript.jsonl").open(encoding="utf-8") as log:
        for line in log:
            if '"review_finding_published"' in line:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(event, dict) and event.get("event") == "review_finding_published"
                        and isinstance(event.get("finding"), dict)):
                    yield event


def recover(arguments, *, state, tool_call_id):
    anchor = getattr(state, "_tool_dispatches", {}).get(tool_call_id)
    if state.node_type != "_reviewer" or not anchor or not state.transcript_path.is_file():
        return None
    for event in _published(state.root):
        if (event.get("tool_call_id") == tool_call_id and event.get("dispatch_anchor") == anchor
                and event.get("arguments") == arguments and event["finding"].get("reviewer_run_id") == state.run_id):
            return {"result": {"status": "success", "published_finding": event["finding"], "complete_review": False}}
    return None


def receive(state, child_id, subject_id, *, review_subject=None):
    """Import only public notes matching both the dispatched child and the immutable subject."""
    if not child_id or not getattr(state, "project_worktree", None):
        return []
    child = (state.root.parent / child_id).resolve()
    if child.parent != state.root.parent.resolve() or not (child / "transcript.jsonl").is_file():
        return []
    expected = _subject(state, subject_id, review_subject)
    if not expected:
        return []
    latest = {}
    for event in _published(child):
        finding = event.get("finding") or {}
        if (finding.get("subject") == expected and finding.get("reviewer_run_id") == child_id
                and finding.get("key") and finding.get("text")):
            latest[finding["key"]] = finding
    return [{**finding, "complete_review": False} for finding in latest.values()]
