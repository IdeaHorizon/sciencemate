"""Frozen Writing task intent; no scientific verdict or completion permission."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from core.conversation_store import write_snapshot
from core.research_intake import session_human_requests as _human_requests
from core.secrets import redact
from core.side_effect_contract import promised_read_only

SCOPES = {"standalone_document", "complete_manuscript", "focused_edit", "read_only"}


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _identity(state) -> dict:
    return {"run_id": state.run_id, "project_id": state.project_id,
            "session_id": state.session_id, "node_type": state.node_type}


def _path(state) -> Path:
    return Path(state.root) / "writing_owner.json"


def direct_session_assignment(state, inputs, *, resumed=False):
    """Bind source material, delegated work and the actual user intake independently."""
    inputs = inputs or {}
    plan = dict(inputs.get("writing_work") or {})
    if not plan.get("scope") and (inputs.get("complete_manuscript") is True or inputs.get("edit_target")):
        if inputs.get("complete_manuscript") is True:
            plan["scope"] = "complete_manuscript"
        plan["brief_source"] = "session_request"
        if inputs.get("material_paths"):
            plan.setdefault("material_paths", inputs["material_paths"])
        if inputs.get("edit_target"):
            plan["edit_target"] = inputs["edit_target"]
        inputs = {**inputs, "writing_work": plan}
    target = state.hook_state.get("deliverable_target")
    if isinstance(target, dict) and target:
        inputs = {**inputs, "deliverable_target": dict(target)}
    if (not plan.get("scope") and inputs.get("scientific_assessment_refs") and
            inputs.get("material_paths") and not resumed and not inputs.get("mode")):
        inputs = {**inputs, "mode": "reader_edition"}
    # A short user-selected edit of a named Analysis version is already an
    # editorial assignment, including dispatches from older coordinators.
    if (isinstance(plan, dict) and plan.get("scope") in {"standalone_document", "focused_edit"}
            and plan.get("brief_source") == "session_request" and not inputs.get("mode")
            and (inputs.get("scientific_assessment_refs") or plan.get("material_paths")) and not inputs.get("writing_revision_delta")
            and not resumed and _human_requests(state)):
        inputs = {**inputs, "mode": "reader_edition"}
    if (not isinstance(plan, dict) or plan.get("scope") != "complete_manuscript"
            or plan.get("brief_source") != "session_request"
            or any(key in inputs for key in ("research_question", "rewrite_spec", "writing_owner", "writing_revision_delta"))):
        return inputs
    requests = _human_requests(state)
    if not requests:
        return inputs
    # Resolve an unqualified whole research article once, before freezing the
    # author assignment. Explicit draft or format requests remain narrower.
    if inputs.get("mode") != "reader_edition":
        outputs = plan.setdefault("requested_outputs", ["source", "pdf"])
        if isinstance(outputs, list) and "pdf" in outputs and "source" in outputs:
            plan["final_review_scope"] = "full"
        inputs = {**inputs, "writing_work": plan}
    current = requests[-1]
    resolved = {**inputs, "task": current["text"]}
    resolved.pop("study_direction_sources", None)
    if not resumed:
        from shared.lib.scientific_assessments import directions_for_materials
        sources = directions_for_materials(state, plan.get("material_paths"))
        if sources:
            resolved["study_direction_sources"] = sources
    supplemental = inputs.get("task")
    if isinstance(supplemental, str) and supplemental.strip() and supplemental != current["text"]:
        if resumed or inputs.get("revision_action"):
            # A native author follow-up assigns concrete work on the current
            # version. Preserve its exact task, separately from the human aim.
            resolved.update(task=supplemental, task_source="orchestrator",
                            session_request={key: current[key] for key in ("source", "session_id", "index", "text_sha256")})
        else:
            resolved["coordinator_handoff"] = {
                "source": "orchestrator", "instructions": supplemental,
                "scope": "Implementation details and material to check. The reader, length and content requested "
                         "by the user govern the document. Check scientific suggestions against original evidence.",
            }
    state.append_transcript("writing_dispatch_uses_session_request", session_id=state.session_id,
                            request_index=current["index"], human_request_sha256=current["text_sha256"],
                            task_source=resolved.get("task_source") or current["source"],
                            has_coordinator_handoff="coordinator_handoff" in resolved)
    return resolved


def load_owner(state) -> dict | None:
    try:
        owner = json.loads(_path(state).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(owner, dict) or owner.get("identity") != _identity(state):
        raise ValueError("Writing owner belongs to another run/project/session")
    frozen = owner.get("accepted")
    if not isinstance(frozen, dict) or _digest(frozen) != owner.get("accepted_digest"):
        raise ValueError("Frozen Writing request bytes do not match their owner digest")
    revisions = owner.get("scope_revisions")
    if not isinstance(revisions, list):
        raise ValueError("Invalid Writing scope revision history")
    previous = owner["accepted_digest"]
    for revision in revisions:
        if not isinstance(revision, dict) or revision.get("parent_digest") != previous:
            raise ValueError("Invalid Writing scope revision chain")
        payload = {key: value for key, value in revision.items() if key != "digest"}
        if _digest(payload) != revision.get("digest"):
            raise ValueError("Changed Writing scope revision")
        previous = revision["digest"]
    return owner


def _requested_paper(plan, requests):
    """Explicit derived manuscript outputs under the host's user-source write protection."""
    if not isinstance(plan, dict) or not requests or plan.get("scope") != "complete_manuscript":
        return False
    outputs = plan.get("requested_outputs")
    return isinstance(outputs, list) and any(kind in outputs for kind in ("source", "pdf"))


def accept_owner(state, node_inputs: dict | None = None) -> dict:
    """Called once by the Writing adapter, never from a manuscript/context hook."""
    if state.node_type != "writing":
        raise ValueError("Only a Writing run can own Writing work")
    existing = load_owner(state)
    if existing:
        return existing
    inputs = node_inputs if node_inputs is not None else state.hook_state.get("node_inputs") or {}
    if not isinstance(inputs, dict):
        raise ValueError("Actual initial node_inputs must be an object")
    plan = inputs.get("writing_work") or {}
    declared = plan.get("scope") if isinstance(plan, dict) else None
    requests = _human_requests(state)
    observations = []
    valid_scope = isinstance(declared, str) and declared in SCOPES
    scope = declared if valid_scope and requests else "unknown"
    if not valid_scope:
        observations.append("No explicit accepted work scope; ordinary legacy author work is preserved.")
    if not requests:
        observations.append("No current-session human intake anchor; full-paper work is not inferred.")
    if promised_read_only(state) is not None and not _requested_paper(plan, requests):
        scope = "read_only"
        observations.append("Actual host read-only promise governs this owner.")
    projection = redact(inputs)
    accepted = redact({"original_node_inputs": projection, "node_inputs_sha256": _digest(inputs),
        "stored_inputs_projection_sha256": _digest(projection),
        "projection_note": "Stored text is a safety projection, not original bytes. Input/text digests address actual originals; human originals remain at the recorded host intake indices/session.",
        "declared_scope": declared, "scope": scope, "human_requests": requests,
        "task_identity": {key: getattr(state, key, None) for key in
            ("task_instance_uuid", "task_contract_digest", "task_contract_revision")},
        "observations": observations,
        "note": "Scope interpretation is an ordinary task plan, not a host semantic or scientific judgment."})
    owner = {"schema_version": 1, "identity": _identity(state), "accepted": accepted,
             "accepted_digest": _digest(accepted), "scope_revisions": []}
    write_snapshot(_path(state), owner)
    state.append_transcript("writing_owner_accepted", owner_digest=owner["accepted_digest"],
        scope=scope, human_request_hashes=[row["text_sha256"] for row in requests])
    return owner


def effective_scope(state, owner: dict | None = None) -> str:
    owner = owner or load_owner(state)
    if not owner:
        return "read_only" if promised_read_only(state) is not None else "unknown"
    accepted = owner["accepted"]
    revisions = owner["scope_revisions"]
    scope = revisions[-1]["scope"] if revisions else accepted["scope"]
    # Older owners collapsed the host's protected user sources and the
    # requested work in paper/ into one read-only task. Recover the original
    # structured assignment without rewriting its frozen request or digest.
    plan = accepted["original_node_inputs"].get("writing_work")
    if not revisions and _requested_paper(plan, accepted["human_requests"]):
        return "complete_manuscript"
    return "read_only" if promised_read_only(state) is not None else scope


def continuation_inputs(state, incoming: dict) -> dict:
    """Keep original requirements visible; parent follow-up is an added delta."""
    owner = load_owner(state)
    if not owner:
        return incoming
    original = owner["accepted"]["original_node_inputs"]
    if _digest(incoming) in {owner["accepted"]["node_inputs_sha256"],
                             owner["accepted"].get("stored_inputs_projection_sha256")}:
        return dict(original)
    carried = incoming.get("writing_owner") or {}
    if (isinstance(carried, dict) and carried.get("accepted_digest") == owner["accepted_digest"]
            and carried.get("run_id") == state.run_id
            and all(incoming.get(key) == value for key, value in original.items())
            and "writing_revision_delta" in incoming):
        return {**original, "writing_revision_delta": incoming["writing_revision_delta"],
                "writing_owner": {"run_id": state.run_id, "accepted_digest": owner["accepted_digest"],
                                  "scope": effective_scope(state, owner)}}
    return {**original, "writing_revision_delta": incoming,
            "writing_owner": {"run_id": state.run_id, "accepted_digest": owner["accepted_digest"],
                              "scope": effective_scope(state, owner)}}


def delivery_plan(state, owner):
    """Read the current whole-paper outputs without changing the frozen brief."""
    original = owner["accepted"]["original_node_inputs"].get("writing_work") or {}
    delta = (state.hook_state.get("node_inputs") or {}).get("writing_revision_delta") or {}
    revision = delta.get("writing_work") if isinstance(delta, dict) else None
    if not isinstance(revision, dict) or revision.get("scope") not in (None, "complete_manuscript"):
        return original
    return {**original, **{k: revision[k] for k in ("requested_outputs", "final_review_scope") if k in revision}}


def revision_action_stamp(state, delta):
    """A retry is the same work only on the same paper, evidence and human scope."""
    from .tools.w_project import review_source_manifest
    from .tools.w_deliver import review_evidence_manifest
    from core.review_revision import native_critique, _effective_concern_rows

    action = delta.get("revision_action") if isinstance(delta, dict) else None
    request = delta
    if isinstance(action, dict) and isinstance(action.get("critique_id"), str):
        try:
            record, opinion = native_critique(state, action["critique_id"], action.get("version"), allow_project_manuscript=True)
            available = {row["concern_id"] for row in _effective_concern_rows(
                state, record, opinion, include_contradictions=True)}
            ids = action.get("concern_ids")
            if isinstance(ids, list) and ids and all(isinstance(k, str) and k in available for k in ids):
                request = {**delta, "revision_action": {**action, "version": record["version"],
                    "content_hash": record["content_hash"], "concern_ids": sorted(set(ids))}}
        except (KeyError, ValueError, TypeError, OSError):
            pass  # Keep the actual instructions; an unbound reference carries no authority.
    try:
        basis = [review_source_manifest(state)["revision"], review_evidence_manifest(state)["revision"]]
        from shared.lib.scientific_assessments import for_caller
        assigned = [[a["artifact_id"], a["version"], a["content_hash"]]
                    for a in for_caller(state, revision_delta=delta) if a.get("assignment")]
        if assigned:
            basis.append(assigned)
    except (KeyError, ValueError, TypeError, OSError):
        return None  # Unknown basis cannot establish duplicate work.
    return _digest([request, basis, [r["text_sha256"] for r in _human_requests(state)]])


def scientific_handback(state, delta):
    """Identify the selected independent critique of this owner's paper across draft edits."""
    from core.artifact_provenance import true_producer
    from core.review_revision import _record, native_critique, _effective_concern_rows
    from shared.lib.scientific_assessments import for_caller

    action = delta.get("revision_action") if isinstance(delta, dict) else None
    assessments = sorted((a["artifact_id"], a["version"], a["content_hash"])
                         for a in for_caller(state, revision_delta=delta) if a.get("assignment"))
    if not isinstance(action, dict):
        return _digest(assessments) if assessments else None
    try:
        record, opinion = native_critique(state, action["critique_id"], action.get("version"), allow_project_manuscript=True)
        subject = opinion["review_subject"]
        manuscript = _record(state, subject["artifact_id"], subject["version"])
        if manuscript.get("type") != "manuscript" or true_producer(manuscript) != ("writing", state.run_id):
            return None
        known = {r["concern_id"] for r in _effective_concern_rows(state, record, opinion, include_contradictions=True)}
        selected = action.get("concern_ids")
        if not isinstance(selected, list) or not selected or any(k not in known for k in selected):
            return None
        return _digest([record["id"], record["version"], record["content_hash"], sorted(set(selected)), assessments])
    except (KeyError, OSError, ValueError, TypeError):
        return None


def author_for_review(parent, action):
    """Route a named native opinion back to its caller's actual Writing child."""
    from core.artifact_provenance import true_producer
    from core.review_revision import _record, native_critique
    if not isinstance(action, dict):
        return None
    try:
        _, opinion = native_critique(parent, action["critique_id"], action.get("version"), allow_project_manuscript=True)
        subject = opinion["review_subject"]
        writer, run_id = true_producer(_record(parent, subject["artifact_id"], subject["version"]))
        if writer != "writing" or not run_id or Path(run_id).name != run_id:
            return None
        from shared.lib.scientific_assessments import actual_child
        if actual_child(parent, run_id, node_type="writing"):
            return run_id
    except (TypeError, ValueError, OSError, KeyError):
        return None
    return None


def begin_manuscript(state):
    """The current author can take responsibility for a newly commissioned paper."""
    owner = load_owner(state)
    if not owner or not owner["accepted"]["human_requests"]:
        raise ValueError("A manuscript needs the actual human intake")
    scope = effective_scope(state, owner)
    if scope == "complete_manuscript":
        return owner
    if scope != "unknown" or promised_read_only(state) is not None:
        raise ValueError("The accepted assignment already has an explicit scope")
    request = owner["accepted"]["human_requests"][-1]
    payload = {"parent_digest": owner["accepted_digest"], "scope": "complete_manuscript",
               "human_request": request, "source": "author",
               "turn": int(state.hook_state.get("_current_turn") or 0)}
    owner["scope_revisions"].append({**payload, "digest": _digest(payload)})
    write_snapshot(_path(state), owner)
    state.append_transcript("author_began_manuscript", owner_digest=owner["accepted_digest"])
    return owner


def amend_scope(state, *, scope: str, human_amendment_index: int) -> dict:
    """An actual new human amendment may change a plan; a parent delta may not."""
    if not isinstance(scope, str) or scope not in SCOPES:
        raise ValueError("Unknown Writing scope")
    owner = load_owner(state)
    if not owner:
        raise ValueError("No accepted Writing owner")
    selected = next((row for row in _human_requests(state) if row["index"] == human_amendment_index), None)
    used = {row["text_sha256"] for row in owner["accepted"]["human_requests"]}
    used |= {row["human_request"]["text_sha256"] for row in owner["scope_revisions"]}
    if not selected or selected["index"] < 0 or selected["text_sha256"] in used:
        raise ValueError("Scope change needs an actual new current-session human amendment")
    if promised_read_only(state) is not None and scope != "read_only":
        raise ValueError("A scope plan cannot widen the actual read-only promise")
    revisions = owner["scope_revisions"]
    payload = redact({"parent_digest": revisions[-1]["digest"] if revisions else owner["accepted_digest"],
                      "scope": scope, "human_request": selected,
                      "unfinished_work": "Scope changed by actual human amendment; prior unfinished work is not marked done."})
    revision = {**payload, "digest": _digest(payload)}
    owner["scope_revisions"].append(revision)
    write_snapshot(_path(state), owner)
    state.append_transcript("writing_owner_scope_amended", owner_digest=owner["accepted_digest"],
        scope=scope, amendment_digest=revision["digest"])
    return owner


def continuation_handle(state) -> dict | None:
    owner = load_owner(state)
    if not owner:
        return None
    return {**owner["identity"], "accepted_digest": owner["accepted_digest"],
            "scope": effective_scope(state, owner), "task_identity": owner["accepted"]["task_identity"],
            "note": "Exact task owner for continuation; exported draft is not scientific completion."}


def stopped_author_result(parent, run_id, summary=None):
    """Observe a finished Core breaker on this parent's own complete Writing run."""
    if not isinstance(run_id, str) or Path(run_id).name != run_id or run_id in {"", ".", ".."}:
        return None
    directory = (parent.root.parent / run_id).resolve()
    if directory.parent != parent.root.parent.resolve():
        return None
    try:
        if summary is None:
            summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
        terminal = summary.get("loop_terminal") or {}
        cause = terminal.get("cause")
        if (summary.get("status") != "failed" or terminal.get("kind") != "failure"
                or cause not in {"progress_circuit_break", "protocol_circuit_break", "degenerate_repetition"}
                or summary.get("run_id") != run_id or summary.get("node_type") != "writing"
                or summary.get("project_id") != parent.project_id or summary.get("session_id") != parent.session_id):
            return None
        with (directory / "transcript.jsonl").open(encoding="utf-8") as stream:
            birth = json.loads(next(stream, "{}"))
        if (birth.get("event") != "run_start" or birth.get("parent_run_id") != parent.run_id
                or birth.get("session_id") != parent.session_id or birth.get("node_type") != "writing"):
            return None
        work = json.loads((directory / "writing_execution.json").read_text(encoding="utf-8"))
        if (work.get("stage") != "stopped" or work.get("run_id") != run_id
                or work.get("stopped_cause") != cause or not isinstance(work.get("delivery"), dict)):
            return None
    except (OSError, ValueError, TypeError, AttributeError):
        return None  # Incomplete checkpoints continue through ordinary recovery.
    delivery = {key: work["delivery"][key] for key in
                ("status", "pdf_path", "source_path", "source_bundle_path", "delivery_format", "error")
                if key in work["delivery"]}
    return {"cause": cause, "same_run_resumable": False,
            "last_author_turn": summary.get("turns"), "previous_delivery": delivery,
            "guidance": "Read the saved manuscript and outstanding findings. For remaining work identify the passage, "
                        "evidence or calculation to change or verify and give it to the appropriate available worker. "
                        "This stopped author cannot execute another instruction."}
