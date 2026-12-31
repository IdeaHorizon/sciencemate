"""Read one explicitly forwarded Data delivery. This grants no child-run authority."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from core.artifact_provenance import true_producer
from core.child_dispatch import child_facts
from core.context_engine import (
    TYPED_FIRST_TURN_NODE_INPUTS_RECEIPT, node_inputs_digest, read_first_turn_node_inputs_receipt,
)
from core.delegation_inputs import first_dispatch
from core.ledger import sha256_text
from core.paths import research_scope, run_in_scope
from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
from shared.lib.data_handoff_contract import canonical_digest, data_request_id, request_envelope


def _run(state, run_id):
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError("Invalid run identity")
    root = state.root.parent / run_id
    if (root.is_symlink()
            or any((root / name).is_symlink() for name in
                   ("transcript.jsonl", "first_turn_node_inputs.json", "summary.json"))):
        raise ValueError("Out-of-scope run")
    return SimpleNamespace(root=root, run_id=run_id, session_id=state.session_id)


def _events(run, *kinds):
    # Don't deserialize unrelated prompts and tool outputs in long transcripts.
    keys = [json.dumps(kind).encode() for kind in kinds]
    with (run.root / "transcript.jsonl").open("rb") as stream:
        for line in stream:
            if any(key in line for key in keys):
                row = json.loads(line)
                if isinstance(row, dict) and row.get("event") in kinds:
                    yield row


def _original_dispatch(state, parent, producer, receiver_dispatch, aid, scope):
    """The parent must have received this producer's return before selecting it."""
    launches = {}
    returned = None
    for event in _events(parent, "subagent_call_start", "subagent_call_end"):
        if (event.get("session_id") != state.session_id or event.get("tenant_id") != state.tenant_id
                or event.get("research_scope") != scope):
            continue
        dispatch = event.get("dispatch_id")
        if event["event"] == "subagent_call_start":
            if event.get("child_node_type") == "experiment" and dispatch == receiver_dispatch:
                selected = (event.get("autoresolved") or {}).get("selected_input_ids")
                return returned if isinstance(selected, list) and aid in selected else None
            if dispatch and event.get("child_node_type") == "data":
                launches[dispatch] = event
        elif event.get("child_run_id") == producer and event.get("child_node_type") == "data":
            launch = launches.get(dispatch)
            returned = (launch, event) if launch else None
    return None


def read_forwarded_data(state, aid: str, request: dict) -> tuple[dict | None, dict | None, str | None]:
    """Read from the caller's selection only; never search other sessions or accept a run ID.

    A returned record without a source is for read-only inventory, not admission.
    Caller still checks its frozen task, the delivery echo and current file bytes.
    """
    if (not getattr(state, "project_worktree", None) or not state.project_id
            or aid not in (state.hook_state.get("forwarded_input_ids") or [])):
        return None, None, "dataset_not_selected"
    try:
        start, selected = first_dispatch(state.root)
        if (not start or start.get("node_type") != "experiment" or start.get("runtime_run_id") != state.run_id
                or not start.get("parent_dispatch_id") or start.get("parent_run_id") != state.parent_run_id
                or not isinstance(selected, list) or aid not in selected):
            return None, None, "dataset_not_selected"
        record = state.read_deposited_artifact(aid)
        node, producer = true_producer(record)
        if node != "data" or record.get("type") != "dataset":
            return None, None, "not_data_produced"
        scope = research_scope(state)
        # A coordinator may span multiple studies. Its dispatch edges carry
        # their own scope; the two node runs have immutable workspace stamps.
        child = _run(state, producer)
        if not run_in_scope(child.root, scope) or not run_in_scope(state.root, scope):
            return None, None, "upstream_scope_mismatch"
        parent = _run(state, state.parent_run_id)
        dispatch = _original_dispatch(state, parent, producer, start["parent_dispatch_id"], aid, scope)
        if not dispatch:
            return None, None, "upstream_dispatch_unconfirmed"
        launch, returned = dispatch
        publication = receipt_digest = None

        def observe(event):
            nonlocal publication, receipt_digest
            if event.get("event") == "run_start":
                # A reopened run cannot reuse the original dispatch's publication.
                publication = None
            elif event.get("event") == TYPED_FIRST_TURN_NODE_INPUTS_RECEIPT:
                receipt_digest = event.get("digest")
            elif event.get("event") == "data_files_delivered" and event.get("artifact_id") == aid:
                publication = event

        _, summary = child_facts(parent, {"node_type": "data", "child_run_id": producer,
                                          "dispatch_id": launch["dispatch_id"], "execution": launch},
                                 observe=observe)
        if (not summary or summary.get("status") not in ("completed", "incomplete")
                or summary["status"] != returned["child_status"] or summary.get("node_type") != "data"
                or summary.get("project_id") != state.project_id or summary.get("session_id") != state.session_id
                or summary.get("tenant_id") != state.tenant_id):
            return None, None, "upstream_completion_unconfirmed"
        pin = {"version": record["version"], "content_hash": record["content_hash"]}
        if (returned.get("returned_artifacts_sha256") != canonical_digest(summary["artifacts"])
                or sha256_text(record["content"]) != pin["content_hash"]
                or not any(item.get("id") == aid and item.get("type") == "dataset" and pin.items() <= item.items()
                           for item in summary["artifacts"] if isinstance(item, dict))):
            return None, None, "upstream_dataset_version_mismatch"
        if not publication or not pin.items() <= publication.items():
            return None, None, "upstream_publication_unconfirmed"
        payload = json.loads(record["content"])
        # Use the hashed inventory, never a later review's metadata overlay.
        if (payload.get("record") != "data_file_delivery" or payload.get("schema_version") != 1
                or any(payload.get(k) != record["metadata"].get(k) for k in ("files", "data_handoff"))):
            return None, None, "upstream_inventory_mismatch"
        manifest = resolve_tool_path(state, record["metadata"]["manifest_path"], write=False)
        if json.loads(manifest.read_bytes()) != payload:
            return None, None, "upstream_inventory_mismatch"
        for item in payload["files"]:
            resolve_tool_path(state, item["path"], write=False)
        if launch.get("data_request_sha256") != canonical_digest(request):
            return record, None, "upstream_request_mismatch"
        receipt = read_first_turn_node_inputs_receipt(child)
        values = receipt["values"]
        envelope = request_envelope(request, data_request_id(request))
        if (receipt.get("run_id") != producer or receipt.get("node_type") != "data"
                or receipt.get("input_source") != {"kind": "node_delegation", "parent_run_id": parent.run_id}
                or receipt.get("digest") != receipt_digest
                or node_inputs_digest(values) != receipt_digest
                or values != payload.get("request") or values.get("handoff_envelope") != envelope
                or canonical_digest(json.loads(values["spec"])) != envelope["request_sha256"]):
            return record, None, "upstream_request_receipt_invalid"
        if (summary["status"] != "completed" or publication.get("outcome") != "success"
                or (summary.get("node_task_outcome") or {}).get("outcome") != "success"):
            return record, None, "upstream_delivery_incomplete"
        return record, {
            "producer_run_id": producer, "dispatcher_run_id": parent.run_id,
            "dispatch_id": launch["dispatch_id"], "request_sha256": envelope["request_sha256"],
            "artifact_id": aid, **pin,
        }, None
    except (OSError, ProjectWorkspaceError, ValueError, TypeError, KeyError, AttributeError):
        return None, None, "upstream_evidence_unreadable"
