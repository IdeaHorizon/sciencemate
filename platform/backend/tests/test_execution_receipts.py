"""Worker receipts must survive clipping and never expose candidate host paths."""

import json

import pytest

from app.services.execution_ingest import IngestContext, TranscriptAdapter


def _project(tool="run_bash", **raw):
    return TranscriptAdapter().adapt(
        {"event": "tool_result", "at": "2026-11-01T00:00:00Z", **raw},
        context=IngestContext(
            tenant_id="t",
            workspace_id="w",
            project_id="p",
            session_id="s",
            run_id="r",
        ),
        adapter_state={
            "activeTool": {"stepId": "step", "toolCallId": "call", "toolName": tool}
        },
        event_id="result",
    )


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("status", ["success", "error"])
def test_receipts_describe_success_or_failure_without_private_paths(current, status):
    boundary = {
        "target": "local",
        "net_scope": "all",
        "network_access": False,
        "host_network_inferred": False,
        "backend": "seatbelt",
        "write_boundary_scope": "workspace",
        "run_local_packages": True,
    }
    receipt = {
        "workspace_revision": "a" * 64,
        "mode": "edit",
        "publication_status": "published" if status == "success" else "conflict",
        "published": ["study/report.csv"] if status == "success" else [],
        "unchanged": ["study/input.csv"],
        "changed_inputs": [],
        "changed_outputs": [],
    }
    raw = {"status": status, "result_preview": {"status": status}}
    details = dict(receipt)
    if status == "error":
        details.update(
            candidates={"study/report.csv": "/private/worker/report.csv"},
            candidate_manifest="/private/worker/manifest.json",
            changed_outputs=[
                "study/report.csv",
                "/private/secret",
                r"C:\private\file",
                "../secret",
            ],
        )
        receipt.update(candidates=["study/report.csv"], changed_outputs=["study/report.csv"])
    if current:
        raw.update(shell_boundary=boundary, workspace_receipt=details, content='{"status":...')
    else:
        raw.update(content=json.dumps({**details, "shell_boundary": boundary}))
    draft = _project(**raw)
    assert draft.kind == ("tool.completed" if status == "success" else "tool.failed")
    assert draft.payload["shellBoundary"] == boundary
    assert draft.payload["workspaceReceipt"] == receipt
    assert "private" not in json.dumps(draft.payload)


def test_partial_transcript_does_not_invent_boundary_or_revision():
    event = _project(result_preview='{"status": "timeout", ...', resource="walltime")
    assert event.payload["resource"] == "walltime"
    assert "shellBoundary" not in event.payload and "workspaceReceipt" not in event.payload


def test_python_limit_without_command_boundary():
    event = _project(tool="execute_python", resource="memory", result_preview={"status": "error"})
    assert event.payload["resource"] == "memory"
    assert "shellBoundary" not in event.payload
