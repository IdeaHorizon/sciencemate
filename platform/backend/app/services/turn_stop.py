"""Record the stop before delivery and settle the run only on the worker's evidence."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from sqlalchemy import select

from app.models.execution import CANCELLABLE_RUN_STATUSES, ExecutionEvent, Run
from app.services.execution_ingest import ExecutionIngestService, IngestContext
from app.services.harness_sessions import HarnessSessionError
from app.services.harness_sessions import harness_session_manager as runtime
from app.services.turn_inputs import hold_prior_queue, lock_inputs

log = logging.getLogger(__name__)


async def _record(db, run, actor, identity, **fields):
    raw = {"at": datetime.now(UTC).isoformat(), **fields}
    context = IngestContext(
        tenant_id=run.tenant_id,
        workspace_id=run.workspace_id,
        project_id=run.project_id,
        session_id=run.session_id,
        run_id=run.id,
        actor_user_id=actor,
    )
    await ExecutionIngestService().ingest_raw_record(
        db,
        context=context,
        file_identity=f"{identity}:{run.id}",
        byte_offset=0,
        raw_line=json.dumps(raw).encode(),
        raw=raw,
        adapter_state={},
    )


async def request_stop(db, session, run, actor, reason):
    await lock_inputs(db, session)
    await db.refresh(run)
    if run.status not in CANCELLABLE_RUN_STATUSES:
        return run.status
    summary = run.summary or {}
    if summary.get("interruptionDeliveredAt"):
        return "interrupt_requested"
    if not summary.get("interruptionRequestedAt"):
        await hold_prior_queue(db, session, run.id)
        await _record(
            db,
            run,
            actor,
            "interrupt",
            event="execution_interrupt_requested",
            reason=reason,
            requested_by=actor,
        )
    await db.commit()
    if not runtime.has_live_runtime(run.project_id, run.session_id):
        await runtime.adopt_live_worker(run.project_id, run.session_id, owner_user_id=actor)
    receipt = await runtime.interrupt_run(
        user_id=actor,
        project_id=run.project_id,
        session_id=run.session_id,
        run_id=run.id,
        reason=reason,
    )
    await lock_inputs(db, session)
    await db.refresh(run)
    if run.status not in CANCELLABLE_RUN_STATUSES:
        return run.status
    settled = receipt.get("result")
    if isinstance(settled, dict):
        # A paused worker has no outstanding turn RPC to project its final result.
        status = settled.get("status")
        if status not in {"cancelled", "completed", "failed", "void"}:
            raise HarnessSessionError(
                "Worker returned an invalid terminal result", code="invalid_interrupt_receipt"
            )
        await _record(db, run, actor, "worker-interrupt-result", event="run_end", status=status)
    else:
        status = "interrupt_requested"
        run.summary = {
            **(run.summary or {}),
            "interruptionDeliveredAt": datetime.now(UTC).isoformat(),
        }
    await db.commit()
    return status


async def recover_stops(factory):
    """Retry an acknowledged user request if its worker delivery was interrupted."""
    from app.models.execution import SessionProjection
    from app.services.restart_resume import worker_presence

    async with factory() as db:
        rows = (
            await db.execute(
                select(Run.id, ExecutionEvent.payload)
                .join(ExecutionEvent, ExecutionEvent.run_id == Run.id)
                .where(
                    Run.status.in_(CANCELLABLE_RUN_STATUSES),
                    Run.summary["interruptionDeliveredAt"].as_string().is_(None),
                    ExecutionEvent.kind == "run.interrupt_requested",
                    ExecutionEvent.payload["requestedBy"].as_string().is_not(None),
                    ExecutionEvent.payload["requestedBy"].as_string() != "no_watcher",
                )
            )
        ).all()
    for run_id, intent in rows:
        async with factory() as db:
            run = await db.get(Run, run_id)
            if run is None or (
                not runtime.has_live_runtime(run.project_id, run.session_id)
                and worker_presence(run.project_id, run.session_id) != "live"
            ):
                continue
            session = await db.get(SessionProjection, run.session_id)
            try:
                await request_stop(db, session, run, intent["requestedBy"], intent["reason"])
            except (ValueError, OSError, HarnessSessionError):
                log.info("Stop awaiting worker confirmation for %s", run_id)
