"""Public scientific objections from a real reviewer, independently of a final opinion."""
import hashlib
import json

from core.ledger import sha256_text
from core.review_revision import capture_references


def _subject(state, identifier):
    record = state.read_artifact(identifier) if identifier else None
    if (not record or record.get("type") != "manuscript"
            or record.get("content_hash") != sha256_text(record.get("content") or "")):
        return None
    return {"artifact_id": identifier, "version": record["version"], "content_hash": record["content_hash"],
            "pdf_sha256": (record.get("metadata") or {}).get("pdf_sha256")}


def publish(state, subject_id=None, *, key: str, text: str, evidence_paths=(), manuscript_paths=(), kind="issue", **other):
    from core.approvals import current_operation
    if kind != "issue" or any(other.values()) or not key.strip() or not text.strip():
        raise ValueError("A reviewer can publish an issue with its evidence and affected passages. The author adjudicates it.")
    inputs = state.hook_state.get("node_inputs") or {}
    assigned = inputs.get("artifact_id") or inputs.get("review_target")
    if assigned and subject_id and assigned != subject_id:
        raise ValueError("The finding belongs to a different manuscript assignment")
    subject = _subject(state, subject_id or assigned)
    if not subject or state.node_type != "_reviewer":
        raise ValueError("Publish a manuscript finding only from its assigned native reviewer.")
    finding = {"key": key, "text": text, "subject": subject, "reviewer_run_id": state.run_id,
               "evidence": capture_references(state, [{"path": path} for path in evidence_paths]),
               "manuscript": capture_references(state, [{"path": path} for path in manuscript_paths])}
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


def receive(state, child_id, subject_id):
    """Import only public notes matching both the dispatched child and the immutable subject."""
    if not child_id or not getattr(state, "project_worktree", None):
        return []
    child = (state.root.parent / child_id).resolve()
    if child.parent != state.root.parent.resolve() or not (child / "transcript.jsonl").is_file():
        return []
    expected = _subject(state, subject_id)
    if not expected:
        return []
    latest = {}
    for event in _published(child):
        finding = event.get("finding") or {}
        if (finding.get("subject") == expected and finding.get("reviewer_run_id") == child_id
                and finding.get("key") and finding.get("text")):
            latest[finding["key"]] = finding
    from core.research_workspace import import_review_issue
    if not latest:
        return []
    received = []
    for name, finding in latest.items():
        digest = hashlib.sha256(json.dumps([child_id, expected, name], sort_keys=True).encode()).hexdigest()
        issue = "review-finding:" + digest
        text = json.dumps(finding, ensure_ascii=False, sort_keys=True)
        import_review_issue(state, issue, text, finding["evidence"], finding["manuscript"], replace=True)
        received.append({"issue_key": issue, **finding, "complete_review": False})
    return received
