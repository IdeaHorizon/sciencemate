"""Live observation of server-owned turns, independent of scientific outcomes."""

from __future__ import annotations

import time
from datetime import UTC, datetime

from sqlalchemy import select

from app.models.execution import ExecutionEvent, Run
from app.services.app_events import record_app_event
from app.services.execution_ingest import IngestContext, lock_session_projection


async def record_disconnect(db, context: IngestContext, *, operation_id: str, facts: dict) -> None:
    """Keep one immutable alert per Run and an up-to-date aggregate on the Run."""
    session = await lock_session_projection(
        db,
        tenant_id=context.tenant_id,
        workspace_id=context.workspace_id,
        project_id=context.project_id,
        session_id=context.session_id,
    )
    if session is None:
        return
    run = await db.get(Run, context.run_id, populate_existing=True)
    if run is None or run.session_id != context.session_id:
        return
    summary = run.summary or {}
    previous = summary.get("observerFailures") or {}
    if previous.get("lastOperation") == operation_id:
        return
    now = datetime.now(UTC).isoformat()
    run.summary = {
        **summary,
        "observerFailures": {
            "firstAt": previous.get("firstAt", now),
            "lastAt": now,
            "count": previous.get("count", 0) + 1,
            "lastOperation": operation_id,
            **facts,
        },
    }
    await record_app_event(
        db,
        session_id=context.session_id,
        run_id=context.run_id,
        kind="run.transport_disconnected",
        payload=facts,
        dedupe_key=f"transport-disconnected:{context.run_id}",
    )


def _pending(checkpoints) -> dict | None:
    # Replay may ingest child records late. Dispatch identity, never timestamp
    # or run order, links an assessment to its return.
    decisions = set()
    returned = {}
    for item in checkpoints:
        dispatch = item.get("dispatchId")
        if not dispatch:
            continue
        if item.get("kind") == "study_decided":
            decisions.add(dispatch)
        if item.get("kind") == "study_returned" and item.get("owedBy") == "analysis":
            returned[dispatch] = item
    pending = [row for key, row in returned.items() if key not in decisions]
    return {**pending[-1], "count": len(pending)} if pending else None


async def live_observation(db, *, project_id: str, session_id: str, run_id: str) -> dict | None:
    from app.services.harness_sessions import harness_session_manager, read_worker_activity

    run = await db.get(Run, run_id)
    if run is None or (run.project_id, run.session_id) != (project_id, session_id):
        return None
    observer = harness_session_manager.observer_for(project_id, session_id, run_id)
    activity = read_worker_activity(project_id, session_id)
    heartbeat = None
    state = "unknown"
    if (
        activity
        and activity.app_binding.get("run_id") == run_id
        and (not observer or activity.spawn_token == observer.spawn_token)
    ):
        state = activity.state
        if activity.heartbeat_at:
            try:
                heartbeat = datetime.fromtimestamp(activity.heartbeat_at, UTC).isoformat()
            except (OverflowError, OSError, ValueError):
                pass
    connected = observer and observer.observing_turn
    lagging = any(
        since is not None and time.monotonic() - since >= 5
        for since in (getattr(observer, "recording_since", None),
                      getattr(observer, "pending_write_since", None))
    )
    failures = (run.summary or {}).get("observerFailures") or {}
    scope = (
        ExecutionEvent.tenant_id == run.tenant_id,
        ExecutionEvent.workspace_id == run.workspace_id,
        ExecutionEvent.project_id == project_id,
        ExecutionEvent.session_id == session_id,
    )
    science = await db.scalar(
        select(ExecutionEvent.occurred_at)
        .where(
            *scope,
            (ExecutionEvent.run_id == run_id) | (ExecutionEvent.parent_run_id == run_id),
            ExecutionEvent.kind.in_(
                (
                    "artifact.created",
                    "artifact.versioned",
                    "artifact.frozen",
                    "research.checkpoint",
                    "review.completed",
                    "step.completed",
                )
            ),
        )
        .order_by(ExecutionEvent.occurred_at.desc())
        .limit(1)
    )
    checkpoints = await db.scalars(
        select(ExecutionEvent.payload)
        .where(*scope, ExecutionEvent.kind == "research.checkpoint")
        .order_by(ExecutionEvent.sequence)
    )
    return {
        "workerState": state,
        "recordingDelayed": lagging,
        "heartbeatAt": heartbeat,
        "observer": (
            "connected"
            if connected
            else "recovering"
            if observer and observer.inflight_request_id
            else "unknown"
        ),
        "lastProgressAt": science.isoformat() if science else None,
        "disconnectCount": failures.get("count", 0),
        "firstDisconnectAt": failures.get("firstAt"),
        "lastDisconnectAt": failures.get("lastAt"),
        "pendingStudy": _pending(checkpoints),
    }
