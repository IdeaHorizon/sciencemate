"""Sequence an independent manuscript reading and a rebuttal on one frozen subject.

This is the presentation order of the native dialogue, not a file sandbox.
The reviewer can still inspect the project's underlying scientific records.
"""
from __future__ import annotations

import json
from pathlib import Path


def independent_first(metadata):
    return (bool(metadata.get("revision_context"))
            and (metadata.get("review_request") or {}).get("kind") == "full")


def initial_opinion(state, record):
    identity = [record["id"], record["version"], record["content_hash"]]
    saved = state.hook_state.get("review_opening") or {}
    if saved.get("subject") == identity:
        return saved["opinion"]
    # Only cache positive results. A pre-call checkpoint can be restored
    # after the first opinion was recorded but before its result was delivered.
    if state.transcript_path.is_file():
        with state.transcript_path.open("rb") as events:
            for line in events:
                if b"review_dialogue_opened" not in line:
                    continue
                try:
                    event = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if event.get("event") == "review_dialogue_opened" and event["subject"] == identity:
                    state.hook_state["review_opening"] = event
                    return event["opinion"]
    return None


def _pending(state):
    if getattr(state, "node_type", None) != "_reviewer":
        return None
    inputs = state.hook_state.get("node_inputs") or {}
    assigned = inputs.get("artifact_id")
    if not assigned or inputs.get("source_node_type") != "writing":
        return None
    subject = state.read_artifact(assigned) or {}
    metadata = subject.get("metadata") or {}
    if independent_first(metadata) and not initial_opinion(state, {**subject, "id": assigned}):
        return metadata
    return None


def withheld_files(state) -> frozenset[Path]:
    """The same dialogue is absent from project searches and read-only calculations.

    Select the registered sources, never words in a question, a program or its
    output. The host still has the original bytes to authenticate the exchange.
    """
    if getattr(state, "node_type", None) != "_reviewer" or not getattr(state, "project_worktree", None):
        return frozenset()
    metadata = _pending(state)
    if not metadata:
        return frozenset()
    from core.ledger import iter_heads

    root = Path(state.project_worktree).resolve()
    paper = root / "paper"
    files = {root / ".research/ledger/records.jsonl", paper / "referee_report.json", paper / "author_notes.md"}
    for head in iter_heads(root):
        if head.artifact_type == "review_critique":
            files.add(root / head.path)
        elif head.artifact_type == "manuscript" and head.metadata.get("revision_context"):
            files.update(_history_sources(head.metadata))
    files.update(_history_sources(metadata))
    return frozenset(path for value in files if (path := (root / value).resolve()).is_relative_to(root)
                     and path.is_file())


def _history_sources(metadata):
    history = metadata["revision_context"]
    delta = (metadata.get("review_request") or {}).get("revision_delta") or {}
    for item in (history.get("author_response"), history.get("prior_critique_snapshot"),
                 history.get("unverified_inherited_report_snapshot"), delta.get("source_diff")):
        for kind in ("snapshot_path", "original_path", "path"):
            if item and item.get(kind):
                yield Path(item[kind])


def reading_view(state, record):
    """Use the assigned subject to sequence *all* manuscript and critique views."""
    if record.get("type") not in ("manuscript", "review_critique") or not _pending(state):
        return record
    if record["type"] == "review_critique":
        return None
    visible = {k: v for k, v in (record.get("metadata") or {}).items()
               if k not in ("revision_context", "review_dialogue_arguments", "scientific_revision_scope")}
    if visible.get("review_request"):
        visible["review_request"] = {**visible["review_request"], "revision_delta": None}
    visible["dialogue_available"] = "open_review_dialogue"
    return {**record, "metadata": visible}


def open_dialogue(state, opinion, *, submission=None):
    """Preserve the first public assessment, including a favourable or unresolved one."""
    inputs = state.hook_state.get("node_inputs") or {}
    if (state.node_type != "_reviewer" or inputs.get("source_node_type") != "writing"
            or not inputs.get("artifact_id") or not isinstance(opinion, str) or not opinion.strip()):
        raise ValueError("Supply your current scientific assessment of the assigned manuscript.")
    from core.review_revision import subject_context
    subject, history = subject_context(state, inputs["artifact_id"])
    if (subject["type"] != "manuscript" or not independent_first(subject["metadata"])
            or inputs.get("subject_version", subject["version"]) != subject["version"]):
        raise ValueError("No full revision dialogue for this assignment. Use the actual review scope.")
    if not initial_opinion(state, subject):
        opening = {"subject": [subject["id"], subject["version"], subject["content_hash"]],
                   "opinion": opinion.strip()}
        if submission:
            opening["submission"] = submission
        state.append_transcript("review_dialogue_opened", **opening)
        state.hook_state["review_opening"] = opening
        # Searches and reads can now return material hidden in earlier calls.
        state.hook_state["_tool_call_cache_generation"] = state.hook_state.get("_tool_call_cache_generation", 0) + 1
    return initial_opinion(state, subject), history
