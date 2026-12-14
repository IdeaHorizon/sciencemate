"""A cancelled native operation cannot become success via a later wrapper return."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import select

from app.models.execution import Command, ExecutionEvent, Run, RunAttempt
from app.services.execution_ingest import ExecutionIngestService
from .test_a_parent_does_not_replay_an_answered_pause import (
    AT, _context, _ingest, execution_db,  # noqa: F401
)
from .test_local_runtime_api import _headers, _token, runtime_client  # noqa: F401
from .test_the_catalog_endpoint_shows_the_paper import _open_session, _worktree


@pytest.mark.asyncio
@pytest.mark.parametrize("late_status", ["completed", "completed_with_warning"])
async def test_cancelled_native_terminal_and_attempt_survive_late_success(execution_db, late_status):
    service, context, state = ExecutionIngestService(), _context("cancelled-original"), {}
    cancelled_at = datetime.fromisoformat(AT) + timedelta(seconds=1)
    for offset, raw in enumerate([
        {"event": "run_start", "at": AT, "node_type": "_orchestrator"},
        {"event": "run_end", "at": cancelled_at.isoformat(), "status": "cancelled"},
    ]):
        await _ingest(service, execution_db, context, raw, offset=offset,
                      state=state, file_identity="original-native")
    await _ingest(service, execution_db, context,
        {"event": "run_end", "at": (cancelled_at + timedelta(seconds=1)).isoformat(), "status": late_status},
        offset=0, state={}, file_identity="late-wrapper-return")
    # Late execution/usage facts remain observable; cancellation is no rollback.
    await _ingest(service, execution_db, context,
        {"event": "llm_response", "at": AT, "usage": {"total_tokens": 9}},
        offset=1, state={}, file_identity="late-wrapper-return")
    run = await execution_db.get(Run, context.run_id)
    attempt = await execution_db.scalar(select(RunAttempt).where(RunAttempt.run_id == context.run_id))
    assert run.status == "cancelled"
    assert run.ended_at.replace(tzinfo=timezone.utc) == cancelled_at
    assert attempt.status == "cancelled"
    assert attempt.exit_reason == "cancelled"
    assert attempt.ended_at.replace(tzinfo=timezone.utc) == cancelled_at
    assert run.total_tokens == 9
    events = list((await execution_db.scalars(select(ExecutionEvent).where(
        ExecutionEvent.run_id == context.run_id,
    ).order_by(ExecutionEvent.sequence))).all())
    assert "run.completed" in {event.kind for event in events}, "Original late event must not be erased"
    refused = run.summary["refusedProjections"][-1]
    assert refused["terminal"] == "cancelled" and refused["refused"] == late_status


@pytest.mark.asyncio
async def test_cancelled_run_does_not_cancel_the_next_distinct_run(execution_db):
    service = ExecutionIngestService()
    for name, status in [("old-run", "cancelled"), ("new-run", "completed")]:
        context, state = _context(name), {}
        await _ingest(service, execution_db, context,
            {"event": "run_start", "at": AT, "node_type": "_orchestrator"},
            offset=0, state=state, file_identity=name)
        await _ingest(service, execution_db, context,
            {"event": "run_end", "at": AT, "status": status},
            offset=1, state=state, file_identity=name)
    assert (await execution_db.get(Run, "old-run")).status == "cancelled"
    assert (await execution_db.get(Run, "new-run")).status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("native_status", ["cancelled", "completed"])
async def test_normal_chat_uses_native_terminal_instead_of_duplicate_wrapper_success(
    runtime_client, monkeypatch, native_status,
):
    client, factory = runtime_client
    token = await _token(client, "researcher@atrium.local")
    project_id, session_id = await _open_session(client, token)
    root = await _worktree(project_id, session_id)
    from app.services.harness_transcript_ingest import _session_runtime_root
    transcript = _session_runtime_root(project_id, session_id) / "orchestrator__cancelled-fixture/transcript.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes(b"")
    actual_file = root / "notes/real-before-stop.txt"
    actual_file.write_text("Actual useful work remains after cancellation.\n")

    async def returned_wire_boundary(role_bindings, message, project, user, project_id,
            conversation_id, run_id, session_id, platform_context_snapshot, is_answer,
            on_progress, on_protocol_event, **kwargs):
        for native in [{"event": "run_start", "node_type": "_orchestrator"},
                       {"event": "run_end", "status": native_status}]:
            native["at"] = datetime.now(timezone.utc).isoformat()
            raw = (json.dumps(native) + "\n").encode()
            offset = transcript.stat().st_size
            with transcript.open("ab") as stream:
                stream.write(raw)
            await on_protocol_event({"type": "transcript", "transcript_path": str(transcript),
                "byte_start": offset, "byte_end": offset + len(raw), "event": native})
        # This is the production failure boundary: the old answer wrapper
        # returned completed even though its own native operation was cancelled.
        result = {"status": "completed", "run_id": transcript.parent.name,
                "final_text": f"Native operation {native_status}.", "tokens_used_delta": 0,
                "transcript_path": str(transcript), "artifact_paths": [],
                "pause_event": None, "pause_pending_path": None, "_session_resumable": False}
        return result["final_text"], {"total_tokens": 0, "coverage": "partial"}, result

    # The transport/provider is outside this projection regression; exercise
    # real native-file ingestion and the normal HTTP/DB/SSE boundary, no model.
    monkeypatch.setattr("app.services.local_execution._model_reply", returned_wire_boundary)
    response = await client.post(f"/api/v1/chat/projects/{project_id}/stream", headers=_headers(token),
        json={"answer": {"kind": "text", "text": "Observe the original cancellation"}, "conversation_id": session_id})
    assert response.status_code == 200, response.text
    done = next(json.loads(line[6:]) for line in response.text.splitlines()
                if line.startswith("data: ") and json.loads(line[6:]).get("type") == "done")
    assert done["status"] == native_status, done
    run_id = done["run_id"]
    detail = (await client.get(f"/api/v1/runs/{run_id}", headers=_headers(token))).json()
    assert detail["run"]["status"] == native_status
    assert detail["attempts"][0]["status"] == native_status
    session = (await client.get(f"/api/v1/projects/{project_id}/sessions/{session_id}", headers=_headers(token))).json()
    assert session["executionState"] == native_status
    page = (await client.get(f"/api/v1/sessions/{session_id}/events", headers=_headers(token))).json()
    assert sum(row["kind"] == "run.cancelled" for row in page["items"]) == int(native_status == "cancelled")
    assert sum(row["kind"] == "run.completed" for row in page["items"]) == int(native_status == "completed")
    raw = await client.get(f"/api/v1/projects/{project_id}/repository/raw", headers=_headers(token),
                           params={"sessionId": session_id, "path": "notes/real-before-stop.txt"})
    assert raw.status_code == 200 and raw.content == actual_file.read_bytes()
    async with factory() as db:
        command = await db.scalar(select(Command).where(Command.run_id == run_id))
        assert command.result["status"] == native_status
        run = await db.get(Run, run_id)
        assert run.summary["returnedHarnessStatus"] == "completed"
        assert (run.summary["title"] == "Research request completed") == (native_status == "completed")


@pytest.mark.asyncio
async def test_inner_loop_cancellation_is_not_the_end_of_the_owning_turn(execution_db):
    service, context, state = ExecutionIngestService(), _context("stop-before-settle"), {}
    for offset, raw in enumerate([
        {"event": "run_start", "node_type": "_orchestrator"},
        {"event": "execution_interrupt_requested", "requested_by": "user_stop"},
        {"event": "loop_cancelled", "where": "job_wait"},
    ]):
        await _ingest(service, execution_db, context, {**raw, "at": AT},
                      offset=offset, state=state, file_identity="during-cleanup")
    run = await execution_db.get(Run, context.run_id)
    assert run.summary["interruptionRequestedAt"]
    assert run.status == "running" and run.ended_at is None
    await _ingest(service, execution_db, context,
                  {"event": "run_end", "status": "cancelled", "at": AT},
                  offset=3, state=state, file_identity="during-cleanup")
    assert run.status == "cancelled"
