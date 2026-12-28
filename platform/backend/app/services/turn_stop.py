"""Record the stop before delivery and settle the run only on the worker's evidence."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from sqlalchemy import select

from app.models.execution import CANCELLABLE_RUN_STATUSES, ExecutionEvent, Run, RunStatus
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


def active_after_cancellation(run: Run) -> bool:
    """A legacy cancellation projection can contradict the exact worker's current RPC."""
    if run.status != RunStatus.CANCELLED or run.parent_run_id:
        return False
    from app.services.harness_sessions import read_worker_activity
    from app.services.session_event_log import names_another_run

    owner = runtime.observer_for(run.project_id, run.session_id, run.id)
    if not owner or not owner.spawn_token:
        return False
    activity = read_worker_activity(run.project_id, run.session_id)
    return bool(
        activity and activity.state == "working"
        and activity.spawn_token == owner.spawn_token
        and activity.app_binding.get("run_id") == run.id
        and activity.app_binding.get("session_id") == run.session_id
        and activity.turn_id and not names_another_run(activity.turn_id, run.id)
        and activity.turn_id in (owner.inflight_request_id, owner._conversation_request_id)
    )


async def request_stop(db, session, run, actor, reason):
    await lock_inputs(db, session)
    await db.refresh(run)
    contradicted = active_after_cancellation(run)
    if run.status not in CANCELLABLE_RUN_STATUSES and not contradicted:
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
    settled = receipt.get("result")
    if run.status not in CANCELLABLE_RUN_STATUSES:
        if contradicted and not isinstance(settled, dict) and active_after_cancellation(run):
            run.summary = {
                **(run.summary or {}),
                "interruptionDeliveredAt": datetime.now(UTC).isoformat(),
            }
            await db.commit()
            return "interrupt_requested"
        return run.status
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
