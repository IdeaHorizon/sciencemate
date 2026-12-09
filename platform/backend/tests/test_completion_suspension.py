"""A suspended child stays nonterminal and exposes a real management action."""

import json

import pytest
from sqlalchemy import select

from app.models.execution import ExecutionEvent, Run, RunAttempt, RunStatus
from app.services.execution_ingest import ExecutionIngestService
from app.services.execution_view import build, build_session_view
from tests.test_execution_foundation import (  # noqa: F401
    AT,
    _context,
    _ingest as _ingest_original,
    _runtime_transcript,
    execution_db,
    ingest_transcript_like_production,
)


async def _ingest(service, db, context, raw, **kwargs):
    return await _ingest_original(
        service, db, context, {"at": "2026-11-18T12:00:00Z", **raw}, **kwargs
    )


@pytest.mark.asyncio
async def test_suspend_resume_and_terminal_use_the_same_attempt_and_only_admitted_end(execution_db):
    service = ExecutionIngestService()
    context = _context()
    state = {}
    raws = [
        {"event": "run_start", "run_id": "original", "node_type": "experiment"},
        {
            "event": "run_suspended",
            "run_id": "original",
            "code": "closure_manifest_missing",
            "disposition": "suspend",
            "fact_revision": "actual-facts",
            "facts": {},
            "notice": "交付尚未封存。",
            "recoverable": True,
            "resumable": True,
        },
    ]
    for index, raw in enumerate(raws):
        await _ingest(service, execution_db, context, raw, offset=index * 100, state=state)
    run = await execution_db.scalar(select(Run))
    assert run.status == RunStatus.SUSPENDED
    assert run.ended_at is None
    attempt = await execution_db.scalar(select(RunAttempt))
    assert attempt.ended_at is None
    attempt_id = attempt.id
    view = build(run, observed_status=RunStatus.SUSPENDED, live_runtime=True)
    assert view["phase"] == "alive"
    assert view["waitingOn"] == {"kind": "completion"}
    assert view["canStop"]
    session = build_session_view(
        run,
        pause=None,
        completion_runs=[run],
        observed_status=RunStatus.SUSPENDED,
        live_runtime=True,
    )
    assert session["completions"] == [
        {"runId": run.id, "notice": "交付尚未封存。", "canResume": True, "recoverable": True}
    ]
    readonly = build_session_view(
        run,
        pause=None,
        completion_runs=[run],
        observed_status=RunStatus.SUSPENDED,
        live_runtime=True,
        may_drive=False,
    )
    assert not readonly["completions"][0]["canResume"]
    await _ingest(
        service,
        execution_db,
        context,
        {"event": "completion_resumed", "run_id": "original"},
        offset=200,
        state=state,
    )
    assert run.status == RunStatus.RUNNING
    assert run.summary["completion"] is None
    await _ingest(
        service,
        execution_db,
        context,
        {"event": "run_end", "status": "completed"},
        offset=300,
        state=state,
    )
    assert run.status == RunStatus.COMPLETED
    assert run.ended_at is not None
    assert (await execution_db.scalar(select(RunAttempt))).id == attempt_id


@pytest.mark.asyncio
async def test_loop_observation_never_completes_executor_owned_run(execution_db):
    service = ExecutionIngestService()
    context = _context()
    state = {}
    await _ingest(service, execution_db, context, {"event": "run_start"}, offset=0, state=state)
    await _ingest(
        service,
        execution_db,
        context,
        {"event": "loop_finished", "status": "completed", "managed_finalization": True},
        offset=100,
        state=state,
    )
    run = await execution_db.scalar(select(Run))
    assert run.status == RunStatus.RUNNING
    assert run.ended_at is None


@pytest.mark.asyncio
async def test_repeated_child_keeps_its_own_completion_and_replay_identity(execution_db):
    service = ExecutionIngestService()
    context = _context()
    start = {
        "at": AT, "event": "run_start", "node_type": "experiment",
        "depth": 1, "parent_run_id": "orchestrator-runtime",
        "sub_run_id": "_orchestrator->experiment@d1",
    }
    first = _runtime_transcript("runs/experiment-first/transcript.jsonl", [
        {**start, "runtime_run_id": "experiment-first"},
        {"at": AT, "event": "run_end", "status": "completed"},
    ])
    second = _runtime_transcript("runs/experiment-second/transcript.jsonl", [
        {**start, "runtime_run_id": "experiment-second"},
        {"at": AT, "event": "run_suspended", "run_id": "experiment-second",
         "code": "closure_manifest_missing", "disposition": "suspend",
         "recoverable": True, "resumable": True},
    ])
    parent = _runtime_transcript("runs/orchestrator-runtime/transcript.jsonl", [
        {"at": AT, "event": "run_start", "node_type": "_orchestrator"},
    ])
    for path in (parent, first, second, second):
        await ingest_transcript_like_production(
            execution_db, service=service, context=context, path=path, harness_states={},
        )
    first_id = f"{context.run_id}::experiment-first"
    second_id = f"{context.run_id}::experiment-second"
    runs = {run.id: run for run in (await execution_db.scalars(select(Run))).all()}
    assert set(runs) == {context.run_id, first_id, second_id}
    assert runs[first_id].status == RunStatus.COMPLETED
    assert runs[second_id].status == RunStatus.SUSPENDED
    assert runs[second_id].summary["completion"]["runtimeRunId"] == "experiment-second"
    suspension_events = (await execution_db.scalars(
        select(ExecutionEvent).where(ExecutionEvent.kind == "run.suspended")
    )).all()
    assert [event.run_id for event in suspension_events] == [second_id]

    offset = second.stat().st_size
    with second.open("ab") as f:
        f.write((json.dumps({
            "at": AT, "event": "completion_resumed", "run_id": "experiment-second",
        }) + "\n").encode())
    await ingest_transcript_like_production(
        execution_db, service=service, context=context, path=second,
        harness_states={}, from_offset=offset,
    )
    assert runs[first_id].status == RunStatus.COMPLETED
    assert runs[second_id].status == RunStatus.RUNNING
