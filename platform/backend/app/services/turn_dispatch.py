"""Claim durable inputs in session order and reconnect their observers after restart."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import OperationalError

from app.models.execution import Command, SessionProjection
from app.models.project import Project, ProjectStatus
from app.models.user import User
from app.services.harness_sessions import harness_session_manager as runtime
from app.services.sessions import allocate_session_sequence, latest_root_run, require_drive_access
from app.services.turn_inputs import (
    PENDING,
    TERMINAL,
    close_failed_input,
    deadline_expired,
    lock_inputs,
    pending_inputs,
    turn_settled,
)

log = logging.getLogger(__name__)


async def run_ready(db, *, user, project, conversation, command_id, on_progress):
    """Claim the FIFO head. The claim and run_start share their first commit."""
    from app.services.harness_sessions import assert_conversation_runtime_available
    from app.services.local_execution import execute_local_turn
    from app.services.restart_resume import worker_presence

    key = (project.id, conversation.session_id)
    if not runtime.has_live_runtime(*key) and worker_presence(*key) == "live":
        if not await runtime.adopt_live_worker(*key, owner_user_id=user.id):
            return None
    await lock_inputs(db, conversation)
    head = (await db.execute(pending_inputs(conversation.session_id).limit(1))).first()
    if not head or head[0].id != command_id:
        return None
    command, message = head
    if runtime.is_occupied(*key) or runtime.paused_binding(*key):
        return None
    # Only the current root can be between claiming a turn and binding its
    # worker. A superseded command (including a parked human wait) cannot
    # own this session, even when it was the original target of a queued input.
    current = await latest_root_run(db, *key)
    if current and current.status not in TERMINAL:
        claiming = await db.scalar(
            select(Command.id).where(
                Command.session_id == conversation.session_id,
                Command.run_id == current.id,
                or_(
                    and_(Command.kind == "run.start", Command.idempotency_key.startswith("input:")),
                    and_(Command.kind == "run.continue",
                         Command.idempotency_key.startswith("science-resume:")),
                ),
                Command.result.is_(None),
                Command.error.is_(None),
            ).limit(1)
        )
        if claiming or command.payload.get("predecessor") == current.id:
            if not await turn_settled(db, current):
                return None
    await require_drive_access(db, user=user, project=project, session_id=conversation.session_id)
    if project.status == ProjectStatus.ARCHIVED or project.deletion_requested_at:
        raise HTTPException(409, "Project is no longer active")
    await assert_conversation_runtime_available(
        db, project_id=project.id, conversation_id=conversation.session_id, user_id=user.id
    )
    prompt = message.content
    target = command.payload.get("target") or {}
    if target.get("review_event_id"):
        from app.services.network_reviews import require_pending
        from app.services.turn_inputs import InputTarget

        review = await require_pending(
            db, conversation, current, user, InputTarget(**target), prompt
        )
        command.payload = {**command.payload, "networkReview": review}
    if (conversation.platform_context_snapshot or {}).get("automaticWorkspace"):
        from app.services.research_routing import resolve
        resolved = await resolve(db, user, project, conversation, command, message)
        if resolved is None or isinstance(resolved, dict):
            return resolved
        prompt = resolved
    # The pending sequence orders the queue. Once claimed, place the input after
    # everything the preceding turn wrote while it waited, before the new events.
    # Keep its id and command stable for withdrawal, retries and observers.
    if message.sequence < conversation.next_sequence:
        message.sequence = await allocate_session_sequence(db, conversation)
    command.kind = "run.start"
    message.run_id = command.run_id
    return await execute_local_turn(
        db,
        user=user,
        project=project,
        conversation=conversation,
        message=prompt,
        on_progress=on_progress,
        admitted_command=command,
        research_deadline=command.payload.get("researchDeadline"),
    )


async def _silent(_event):
    pass


async def _dispatch_head(db, cmd) -> bool:
    """Return whether the queue advanced."""
    if cmd.payload.get("routeWaiting") and cmd.payload.get("routeUntil", 0) > time.time():
        if not deadline_expired(cmd.payload.get("researchDeadline")):
            return False
    session_id, project_id, command_id = cmd.session_id, cmd.project_id, cmd.id
    if runtime.is_occupied(project_id, session_id) or runtime.paused_binding(
        project_id, session_id
    ):
        return False
    try:
        actor = await db.get(User, cmd.actor_user_id)
        if not actor or not actor.is_active:
            raise HTTPException(403, "Account is no longer active")
        result = await run_ready(
            db,
            user=actor,
            project=await db.get(Project, project_id),
            conversation=await db.get(SessionProjection, session_id),
            command_id=command_id,
            on_progress=_silent,
        )
        return result is not None
    except OperationalError:
        await db.rollback()
        log.warning("Database unavailable while dispatching %s", command_id, exc_info=True)
        return False
    except Exception:
        await db.rollback()
        log.exception("Could not dispatch queued input %s", command_id)
        await close_failed_input(db, command_id)
        return True


async def _drain(factory, session_id, wake):
    while True:
        wake.clear()
        async with factory() as db:
            head = (await db.execute(pending_inputs(session_id).limit(1))).first()
            if head and await _dispatch_head(db, head[0]):
                continue
        if not head:
            # schedule() may have run during the empty query or session cleanup.
            if wake.is_set():
                continue
            return
        try:
            await asyncio.wait_for(wake.wait(), timeout=1)
        except TimeoutError:
            pass


@dataclass(frozen=True, slots=True)
class _Drainer:
    task: asyncio.Task
    wake: asyncio.Event


_drainers: dict[str, _Drainer] = {}


def schedule(factory, session_id, project_id):
    from app.services.local_execution import retain_detached_execution

    active = _drainers.get(session_id)
    if active and not active.task.done():
        active.wake.set()
        return
    wake = asyncio.Event()
    task = asyncio.create_task(_drain(factory, session_id, wake), name=f"turn-input-{session_id}")
    active = _Drainer(task, wake)
    _drainers[session_id] = active

    def remove(_):
        if _drainers.get(session_id) is active:
            del _drainers[session_id]

    task.add_done_callback(remove)
    retain_detached_execution(task, project_id=project_id)


async def recover(factory):
    from app.services.science_goals import recover_pending_resumes

    await recover_pending_resumes(factory)
    async with factory() as db:
        pending = (
            await db.execute(
                select(Command.session_id, Command.project_id)
                .where(Command.kind == PENDING)
                .distinct()
            )
        ).all()
    for session_id, project_id in pending:
        schedule(factory, session_id, project_id)
