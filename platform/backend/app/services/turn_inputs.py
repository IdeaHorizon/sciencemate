"""Admit user input under the session write lock. Never hold it across a worker RPC."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution import (
    CLEANLY_FINISHED_RUN_STATUSES,
    STREAM_TERMINAL_RUN_STATUSES,
    Command,
    Run,
    SessionMessage,
    SessionProjection,
)
from app.models.user import User
from app.services import run_liveness
from app.services.app_events import record_app_event
from app.services.execution_ingest import lock_session_projection
from app.services.harness_sessions import HarnessSessionError
from app.services.harness_sessions import harness_session_manager as runtime
from app.services.sessions import allocate_session_sequence, append_session_message, latest_root_run

CLOSED = "turn.closed"
PENDING = "turn.pending"
STEER = "turn.steer"
TERMINAL = {s.value for s in STREAM_TERMINAL_RUN_STATUSES}


def deadline_expired(deadline: dict | None) -> bool:
    return bool(deadline and datetime.fromisoformat(deadline["closeout_at"]) <= datetime.now(UTC))


class InputTarget(BaseModel):
    mode: Literal["steer", "next", "after_stop", "continue", "progress"]
    run_id: str = Field(min_length=1, max_length=128)
    review_event_id: str | None = Field(None, min_length=1, max_length=64)


@dataclass(frozen=True, slots=True)
class Admission:
    route: Literal["start", "queued", "interject", "unused", "recorded"]
    command: Command
    message: SessionMessage
    reply: SessionMessage | None = None

    def receipt(self):
        result = self.command.result or {}
        return {
            "type": "done",
            "routed": self.route,
            "status": input_status(self.command),
            "runId": self.message.run_id,
            "commandId": self.command.id,
            "messageId": self.message.id,
            "messageSequence": self.message.sequence,
            "reply": self.reply.content if self.reply else "",
            **({"replyMessageId": self.reply.id, "replySequence": self.reply.sequence}
               if self.reply else {}),
            "deliveredAt": result.get("itemId"),
            "occupancy": result.get("occupancy"),
        }


def input_status(command: Command) -> str | None:
    if command.kind == PENDING:
        return "queued"
    if command.kind in {STEER, CLOSED}:
        return (command.result or {}).get("status", "recorded")
    return "started" if command.idempotency_key.startswith("input:") else None


async def message_statuses(db: AsyncSession, session_id: str, command_ids: set[str]) -> tuple[dict, dict]:
    if not command_ids:
        return {}, {}
    rows = await db.execute(
        select(Command, Run.status)
        .outerjoin(Run, Run.id == Command.run_id)
        .where(
            Command.session_id == session_id,
            Command.id.in_(command_ids),
            Command.idempotency_key.startswith("input:"),
        )
    )
    result, retries = {}, {}
    for command, run_status in rows:
        status = input_status(command)
        if command.kind == PENDING and command.payload.get("routeWaiting"):
            retries[command.id] = command.payload["routeWaiting"]["attempt"]
        if (
            command.kind == STEER
            and run_status in TERMINAL
            and status in {"recorded", "delivered", "awaiting_read", "processing"}
        ):
            status = "unconfirmed"
        result[command.id] = status
    return result, retries


async def lock_inputs(db: AsyncSession, session: SessionProjection):
    return await lock_session_projection(
        db,
        tenant_id=session.tenant_id,
        workspace_id=session.workspace_id,
        project_id=session.project_id,
        session_id=session.session_id,
    )


def _messages(session_id):
    return (
        select(Command, SessionMessage)
        .join(SessionMessage, SessionMessage.command_id == Command.id)
        .where(Command.session_id == session_id, SessionMessage.role == "user")
    )


def pending_inputs(session_id):
    return _messages(session_id).where(Command.kind == PENDING).order_by(SessionMessage.sequence)


def stored_admission(command, message):
    route = {STEER: "interject", PENDING: "queued"}.get(command.kind, "recorded")
    return Admission(route, command, message)


async def current_receipt(db, session_id, command_id):
    command, message = (
        await db.execute(
            _messages(session_id)
            .where(Command.id == command_id)
            .execution_options(populate_existing=True)
        )
    ).one()
    return stored_admission(command, message).receipt()


async def _owner(db, session):
    key = (session.project_id, session.session_id)
    binding = runtime.live_binding(*key)
    if binding and runtime.is_occupied(*key):
        owner = await db.get(Run, binding.run_id, populate_existing=True)
        if owner:
            return owner
    return await latest_root_run(db, *key)


@dataclass(frozen=True, slots=True)
class UploadClaim:
    command_id: str
    input_id: str
    upload_ids: tuple[str, ...]
    retryable: bool
    explicit_only: frozenset[str]


async def upload_claims(db, session_id: str, actor_id: str) -> dict[str, UploadClaim]:
    """Latest claim per receipt, including non-writing dialogue and failed inputs.

    Only fetch receipt metadata. A closed command still owns its uploads.
    """
    prefix = f"input:{session_id}:"
    rows = await db.execute(
        select(
            Command.id, Command.idempotency_key, Command.kind, Command.result["status"].as_string(),
            Command.payload["uploadIds"], Command.payload["clarificationUploads"],
            Command.result["dialogue_only"].as_boolean(),
            Command.payload["researchDecision"]["action"].as_string(),
            Command.payload["researchSelection"]["uploads"],
        )
        .join(SessionMessage, SessionMessage.command_id == Command.id)
        .where(
            Command.session_id == session_id, Command.actor_user_id == actor_id,
            Command.idempotency_key.startswith(prefix), SessionMessage.role == "user",
        )
        .order_by(SessionMessage.sequence)
    )
    claims = {}
    for command_id, key, kind, status, upload_ids, continued, dialogue, action, applied in rows:
        ids = tuple(dict.fromkeys([*(upload_ids or []), *(continued or [])]))
        if ids:
            # A preview or acknowledgement can finish successfully without
            # consuming the originals. They remain claimed until an explicit
            # reattachment. A clarification has its own continuation protocol.
            preview = status == "completed" and dialogue and action in {"read", "reply"}
            # The persisted selection names exact receipts, including which
            # version won a same-name clarification. Unused receipts remain
            # claimed for legacy clients, but can be picked individually.
            deferred = frozenset()
            if (kind == "run.start" and status in CLEANLY_FINISHED_RUN_STATUSES
                    and action in {"use", "create", "fork"} and isinstance(applied, list)):
                deferred = frozenset(ids).difference(applied)
            claim = UploadClaim(
                command_id, key[len(prefix):], ids,
                kind == CLOSED and (status in {"incomplete", "withdrawn"} or bool(preview)),
                deferred,
            )
            claims.update(dict.fromkeys(ids, claim))
    return claims


async def _claim_uploads(db, session, user, upload_ids, retry_of):
    # Called under lock_inputs. Replays have already returned their original
    # receipt. Never assign a failed/withdrawn request's files to the next turn.
    from app.services.project_repository import get_project_repository

    if upload_ids == [] and not retry_of:
        return {"uploadIds": []}
    sid = session.session_id
    data = get_project_repository().workspace_catalogue(session.project_id).read()
    staged = data["automatic"][sid].get("uploads", {})
    owned = {ref["id"]: ref.get("name", key) for key, ref in staged.items()
             if ref.get("uploaded_by") == str(user.id)}
    claims = await upload_claims(db, sid, user.id) if owned else {}
    selected = list(upload_ids or ())
    if any(uid not in owned or (uid in claims and uid not in claims[uid].explicit_only)
           for uid in selected):
        raise HTTPException(409, "This attachment is unavailable or already assigned")
    claim = None
    if retry_of:
        claim = next((c for c in claims.values() if c.input_id == retry_of), None)
        if (not claim or not claim.retryable or
                any(uid not in owned or claims.get(uid) != claim for uid in claim.upload_ids)):
            raise HTTPException(409, "The original attachments are unavailable for reuse")
        selected = [*claim.upload_ids, *selected]
    elif upload_ids is None:
        selected = [uid for uid in owned if uid not in claims]
    if len(selected) > 32 or len({owned[uid] for uid in selected}) != len(selected):
        raise HTTPException(409, "Select up to 32 attachments with distinct filenames")
    return {"uploadIds": selected, **({"retryOf": claim.command_id} if claim else {})}


async def _save_input(db: AsyncSession, command: Command, text: str) -> SessionMessage:
    db.add(command)
    await db.flush()
    return await append_session_message(
        db, session_id=command.session_id, role="user", content=text,
        actor_user_id=command.actor_user_id, command_id=command.id,
        run_id=command.run_id if command.kind == STEER else None,
    )


async def close_dialogue(
    db: AsyncSession, command: Command, reply: str, status: str,
) -> SessionMessage:
    """Close an exchange with no assigned execution. Publish both messages atomically."""
    message = await append_session_message(
        db, session_id=command.session_id, command_id=command.id,
        role="assistant", actor_user_id=None, content=reply,
    )
    command.kind = CLOSED
    command.result = {"status": status, "dialogue_only": True}
    await db.commit()
    return message


async def admit(
    db: AsyncSession,
    session: SessionProjection,
    user: User,
    text: str,
    *,
    target: InputTarget | None = None,
    input_id: str | None = None,
    upload_ids: list[str] | None = None,
    retry_of: str | None = None,
    deadline: dict | None = None,
    steer_only: bool = False,
) -> Admission:
    """Persist destination and input together. The stop fence uses the same session lock."""
    from app.services.user_interface import language_for, say

    progress = target is not None and target.mode == "progress"
    if progress and (target.review_event_id or upload_ids or retry_of or deadline or steer_only):
        raise HTTPException(422, say({
            "zh": "查询进度只接受文字问题和轮次，不能同时提交其他操作。",
            "en": "Progress checks only accept a question and a run.",
        }, language_for(user)))
    await lock_inputs(db, session)
    if target and target.review_event_id and upload_ids is None:
        upload_ids = []  # A review never claims unrelated staged files from a legacy client.
    key = f"input:{session.session_id}:{input_id or uuid4().hex}"
    wanted = target.model_dump(exclude_none=True) if target else None
    previous = (
        await db.execute(
            _messages(session.session_id).where(
                Command.idempotency_key == key, Command.actor_user_id == user.id
            )
        )
    ).first()
    if previous:
        command, message = previous
        if (message.content != text or command.payload.get("target") != wanted
                or command.payload.get("submittedUploadIds") != upload_ids
                or command.payload.get("retryInputId") != retry_of):
            raise HTTPException(409, "This input ID already belongs to another submission")
        if progress:
            reply = (await db.scalars(select(SessionMessage).where(
                SessionMessage.command_id == command.id, SessionMessage.role == "assistant",
            ))).one()
            await db.commit()
            return Admission("recorded", command, message, reply)
        await db.commit()
        return stored_admission(command, message)

    command = Command(
        tenant_id=session.tenant_id, workspace_id=session.workspace_id,
        project_id=session.project_id, session_id=session.session_id,
        actor_user_id=user.id, idempotency_key=key,
        payload={"target": wanted},
    )
    if upload_ids is not None:
        command.payload["submittedUploadIds"] = upload_ids
    if retry_of:
        command.payload["retryInputId"] = retry_of
    if progress:
        from app.services.run_progress import progress_answer

        # The addressed turn supplies evidence only. Do not claim any staged
        # files, a queue position, a run identity or a worker inbox entry.
        answer = await progress_answer(db, session, target.run_id, language_for(user))
        command.kind = CLOSED
        message = await _save_input(db, command, text)
        reply = await close_dialogue(db, command, answer, "completed")
        return Admission("recorded", command, message, reply)

    current = await _owner(db, session)
    if target and target.review_event_id:
        from app.services.network_reviews import require_pending

        if upload_ids or retry_of or deadline:
            raise HTTPException(422, "Review requires the original inputs and budget")
        await require_pending(db, session, current, user, target, text, enqueue=True)
    occupied = runtime.is_occupied(session.project_id, session.session_id)
    stopped = bool(current and (
        current.status == "cancelled" or (current.summary or {}).get("interruptionRequestedAt")
    ))
    mode = target.mode if target else None
    predecessor = target.run_id if target else None
    if target and (current is None or target.run_id != current.id):
        # A stale tab may submit after another turn has already started.
        old = await db.get(Run, target.run_id)
        if old is None or old.session_id != session.session_id:
            raise HTTPException(409, "Unknown turn in this session")
        route = "unused"
    elif mode == "continue":
        snapshot = session.platform_context_snapshot or {}
        if snapshot.get("automaticWorkspace"):
            origin = ((current.summary or {}).get("researchWorkspace") or {}).get("id")
            if not origin or origin != (snapshot.get("researchWorkspace") or {}).get("id"):
                raise HTTPException(409, "Cannot continue a turn in a different research workspace")
        # Continue claims the next turn once, even when two tabs use different input IDs.
        pending = (await db.execute(pending_inputs(session.session_id).limit(1))).first()
        # An unattended retry can own the successor before its Run row exists.
        recovering = await db.scalar(select(Command.id).where(
            Command.session_id == session.session_id, Command.kind == "run.continue",
            Command.idempotency_key == f"continuation:{current.id}",
            Command.result.is_(None), Command.error.is_(None),
        ).limit(1))
        if pending or recovering:
            route = "unused"
        elif not await turn_settled(db, current):
            # Only a request to review a settled child may wait behind the
            # running parent. Never interject a decision into unrelated work.
            route = "queued" if target.review_event_id else "unused"
        else:
            route = "queued" if occupied else "start"
    elif steer_only or mode == "steer":
        route = "interject" if current and occupied and not stopped else "unused"
    elif mode == "next" and stopped:
        route = "unused"
    elif mode in {"next", "after_stop"} or (
        stopped and (occupied or current.status not in TERMINAL)
    ):
        route = "queued"
        predecessor = current.id
    elif occupied and current:
        # An unaddressed request may change studies. Only explicit steering
        # can enter a running automatic session before target resolution.
        if (session.platform_context_snapshot or {}).get("automaticWorkspace"):
            route, predecessor = "queued", current.id
        else:
            route = "interject"
    else:
        waiting = (await db.execute(pending_inputs(session.session_id).limit(1))).first()
        route = "queued" if waiting else "start"

    if route in {"start", "queued"}:
        run_id = f"run_{uuid4().hex}"
    else:
        run_id = predecessor or (current.id if current else None)
    from app.services.science_goals import saved_binding, saved_origin

    binding = await saved_binding(session)
    if mode == "continue" and route in {"start", "queued"}:
        from app.services.local_execution import _recorded_research_deadline

        # The existing command owns the budget even without a legacy goal.
        origin = await saved_origin(db, session, predecessor, user) if binding else None
        if origin:
            binding["originRunId"] = origin
        else:
            binding = {}  # An unrelated predecessor cannot resume a saved mandate.
        deadline = await _recorded_research_deadline(
            db, tenant_id=session.tenant_id, session_id=session.session_id, run_id=origin or predecessor,
        )
        if deadline_expired(deadline):
            raise HTTPException(409, say({
                "zh": "原研究时限已到，未追加预算。", "en": "The original research budget expired.",
            }, language_for(user)))
    if (session.platform_context_snapshot or {}).get("automaticWorkspace"):
        if route != "unused":
            command.payload.update(await _claim_uploads(db, session, user, upload_ids, retry_of))
            if route == "interject" and command.payload["uploadIds"]:
                raise HTTPException(409, "Queue this message to include the staged attachments")
    elif upload_ids or retry_of:
        raise HTTPException(409, "This conversation does not use staged attachments")
    command.kind = {"interject": STEER, "unused": CLOSED}.get(route, PENDING)
    command.run_id = run_id
    command.payload.update(predecessor=predecessor, **binding)
    if deadline:
        command.payload["researchDeadline"] = deadline
    if route == "unused":
        command.result = {"status": "unused"}
    elif route == "interject":
        # The server can exit between this commit and the worker RPC.
        command.result = {"status": "unconfirmed"}
    message = await _save_input(db, command, text)
    await db.commit()
    result = Admission(route, command, message)
    if route == "interject":
        await deliver(db, result)
    return result


async def deliver(db: AsyncSession, admitted: Admission) -> None:
    c, msg = admitted.command, admitted.message
    try:
        receipt = await runtime.deliver(
            project_id=c.project_id,
            session_id=c.session_id,
            kind="message",
            text=msg.content,
            author=c.actor_user_id,
            message_id=msg.id,
            run_id=c.run_id or "",
        )
    except (HarnessSessionError, ValueError, OSError) as exc:
        status = (
            "unused"
            if isinstance(exc, ValueError) or getattr(exc, "code", "") == "execution_conflict"
            else "unconfirmed"
        )
        receipt = {}
    else:
        status = "delivered"
    await lock_inputs(db, await db.get(SessionProjection, c.session_id))
    await db.refresh(c)
    # A worker transcript may reach the database before its transport acknowledgement.
    result = dict(c.result or {})
    if input_status(c) in {"recorded", "unconfirmed"}:
        result["status"] = status
    if receipt:
        result.update(occupancy=receipt.get("occupancy"), itemId=receipt.get("item_id"))
    c.result = result
    if receipt:
        await record_app_event(
            db,
            session_id=c.session_id,
            kind="interject.queued",
            run_id=c.run_id,
            payload={
                "messageId": msg.id,
                "delivery": "delivered_to_live_runtime",
                "occupancy": receipt.get("occupancy"),
                "text": msg.content[:280],
            },
            dedupe_key=msg.id,
        )
    await db.commit()


async def record_worker_receipt(db, session_id, run_id, raw):
    statuses = {
        "inbox_item_received": "delivered",
        "user_interrupt_received": "processing",
        "interrupt_deferred": "awaiting_read",
        "inbox_item_consumed": "read",
        "inbox_item_superseded": "unused",
        "inbox_item_interrupted": "interrupted",
        "user_interrupt_failed": "failed",
    }
    status = statuses.get(raw.get("event"))
    message_id = raw.get("message_id") or raw.get("replies_to_message_id")
    if not status or not message_id:
        return
    command = await db.scalar(
        select(Command)
        .join(SessionMessage, SessionMessage.command_id == Command.id)
        .where(
            Command.session_id == session_id,
            Command.kind == STEER,
            Command.run_id == run_id,
            SessionMessage.id == message_id,
        )
    )
    if command is None:
        return
    progress = {
        "recorded": 0,
        "unconfirmed": 0,
        "delivered": 1,
        "processing": 2,
        "awaiting_read": 3,
    }
    if progress.get(input_status(command), 4) < progress.get(status, 4):
        command.result = {**(command.result or {}), "status": status}


async def hold_prior_queue(db, session, run_id):
    """A stop of the current turn holds outstanding work, including the tail of an older queue."""
    owner = await _owner(db, session)
    if owner is None or owner.id != run_id:
        return
    for command, _ in (await db.execute(pending_inputs(session.session_id))).all():
        if command.payload.get("target") != {"mode": "after_stop", "run_id": run_id}:
            command.kind, command.result = CLOSED, {"status": "unused"}


async def _owned_input(db, session, user, command_id):
    await lock_inputs(db, session)
    command = await db.get(Command, command_id, populate_existing=True)
    if not command or command.session_id != session.session_id or command.actor_user_id != user.id:
        raise HTTPException(404, "Queued input not found")
    return command


async def interject_queued(db, session, user, command_id, run_id):
    """Move one input under the same lock as withdrawal, stop and FIFO claim."""
    command = await _owned_input(db, session, user, command_id)
    if command.kind != PENDING:
        raise HTTPException(409, "This input is already being processed")
    if (command.payload.get("target") or {}).get("review_event_id"):
        raise HTTPException(409, "A network review must wait for the original turn to finish")
    if command.payload.get("uploadIds"):
        raise HTTPException(409, "Queued attachments require research selection")
    if command.payload.get("routeWaiting"):
        raise HTTPException(409, "Pending research selection cannot be bypassed")
    key = (session.project_id, session.session_id)
    binding = runtime.live_binding(*key)
    if not (binding and binding.run_id == run_id and runtime.is_occupied(*key)):
        raise HTTPException(409, "The target execution is no longer current")
    current = await db.get(Run, run_id, populate_existing=True)
    if (not current or current.session_id != session.session_id
            or current.status in TERMINAL or (current.summary or {}).get("interruptionRequestedAt")
            or runtime.paused_binding(*key)):
        raise HTTPException(409, "This turn cannot receive input")
    _, message = (await db.execute(
        _messages(session.session_id).where(Command.id == command_id)
    )).one()
    # Retain the original submission key and payload for idempotent retries.
    command.kind, command.run_id, command.result = STEER, run_id, {"status": "unconfirmed"}
    message.run_id = run_id
    message.sequence = await allocate_session_sequence(db, session)
    await db.commit()
    admitted = Admission("interject", command, message)
    await deliver(db, admitted)
    return admitted.receipt()


async def withdraw(db, session, user, command_id):
    command = await _owned_input(db, session, user, command_id)
    if command.kind == PENDING:
        command.kind, command.result = CLOSED, {"status": "withdrawn"}
        await db.commit()
    elif input_status(command) != "withdrawn":
        raise HTTPException(409, "This input is already being processed")


async def turn_settled(db, run):
    if run is None:
        return False
    if run.status in TERMINAL:
        return True
    observed = await run_liveness.observed_status_map(db, [run])
    return observed.get(run.id) in TERMINAL


async def close_failed_input(db, command_id):
    command = await db.get(Command, command_id)
    if command is None:
        return
    await lock_inputs(db, await db.get(SessionProjection, command.session_id))
    await db.refresh(command)
    if command.kind == PENDING:
        command.kind, command.result = CLOSED, {"status": "failed"}
        await db.commit()
