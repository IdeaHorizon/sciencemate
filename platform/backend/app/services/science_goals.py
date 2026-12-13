"""Session controls are user decisions. Worker checkpoints are progress reports only."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.models.execution import (
    CANCELLABLE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    Command,
    Run,
    SessionProjection,
)
from app.models.project import Project, ProjectStatus
from app.models.user import User
from app.schemas.session import ScienceGoalOut, ScienceGoalUpdate
from app.services import turn_inputs
from app.services.harness_sessions import HarnessSessionError
from app.services.harness_sessions import harness_session_manager as runtime
from app.services.sessions import latest_root_run, require_drive_access
from app.services.user_interface import say

logger = logging.getLogger(__name__)
_MAX_REPORT_BYTES = 4 * 1024 * 1024
_RESUMABLE = {"paused", "blocked"}
_RESUME_MESSAGE = {
    "zh": "恢复本会话已保存的科学增强目标。先核对当前修订、时限、已有证据和在途作业回执，"
          "避免重复提交。",
    "en": "Resume this session's saved research goal. Check revisions, time limits, existing "
          "evidence and outstanding jobs first. Do not submit duplicate work.",
}


def _progress(project_id: str, session_id: str, control: dict) -> dict:
    """Accept only the matching session and goal, never controls or arbitrary file fields."""
    from app.services.project_repository import get_project_repository

    try:
        path = get_project_repository().session_runtime_path(project_id, session_id)
        report = path / "science_goal.json"
        if report.is_symlink() or not report.is_file():
            return {}
        with report.open("rb") as stream:
            data = stream.read(_MAX_REPORT_BYTES + 1)
        if len(data) > _MAX_REPORT_BYTES:
            return {}
        raw = json.loads(data)
        if (not isinstance(raw, dict) or raw.get("session_id") != session_id
                or raw.get("goal_id") != control["goal_id"]
                or not isinstance(raw.get("revision"), int)
                or not 0 < raw["revision"] <= control["revision"]):
            return {}
        view = ScienceGoalOut.model_validate({
            k: v for k, v in raw.items()
            if k in ScienceGoalOut.model_fields and k not in {"enabled", "amendments"}
        })
        if view.remaining_seconds is not None and not math.isfinite(view.remaining_seconds):
            return {}
        # A paused or offline worker's last report is a snapshot. The original
        # clock still runs. This estimate is display-only, never a dispatch grant.
        deadline = raw.get("research_deadline")
        if isinstance(deadline, dict) and isinstance(deadline.get("closeout_at"), str):
            closeout = datetime.fromisoformat(deadline["closeout_at"])
            if closeout.tzinfo is not None:
                view.remaining_seconds = max(
                    0.0, (closeout - datetime.now(UTC)).total_seconds(),
                )
        return {
            **view.model_dump(exclude={"enabled", "amendments"}),
            "origin_run_id": str(raw.get("origin_run_id") or ""),
        }
    except (OSError, ValueError, ValidationError, RecursionError):
        logger.warning("Cannot read scientific progress for session %s", session_id)
        return {}


async def _read(session: SessionProjection) -> dict:
    control = session.science_goal
    if not control:
        return {}
    return await asyncio.to_thread(_progress, session.project_id, session.session_id, control)


def _view(control: dict | None, progress: dict) -> ScienceGoalOut:
    if not control:
        return ScienceGoalOut()
    current = progress.get("revision") == control["revision"]
    has_goal = bool(progress.get("goal"))
    if control["ended"]:
        status = "ended"
    elif control.get("failure"):
        status = "blocked"
    elif not control["enabled"]:
        status = "paused" if has_goal else "off"
    elif current and progress.get("status") in {"completed", "blocked", "paused", "ended"}:
        status = progress["status"]
    else:
        status = "running" if has_goal else "ready"
    return ScienceGoalOut.model_validate({
        **progress,
        "goal_id": control["goal_id"],
        "revision": control["revision"],
        "amendments": control["amendments"],
        "enabled": status in {"ready", "running"},
        "status": status,
        "reason": control.get("failure") or (
            progress.get("reason", "") if current else control.get("note", "")
        ),
        "next_step": "" if status == "ended" else progress.get("next_step", ""),
        "updated_at": (progress.get("updated_at") if current else None) or control["updated_at"],
    })


async def read_goal(session: SessionProjection) -> ScienceGoalOut:
    return _view(session.science_goal, await _read(session))


def wire_control(
    control: dict | None, *, can_continue: bool, resume: bool = False, intake: bool = False,
) -> dict | None:
    if not control:
        return None
    return {
        **{k: control[k] for k in ("goal_id", "revision", "enabled", "ended", "amendments")},
        "resume": resume,
        "allow_intake": intake,
        "allow_continuation": can_continue,
    }


def matches_revision(control: dict | None, payload: dict) -> bool:
    return bool(control and control["enabled"] and not control["ended"]
                and payload.get("scienceGoalId") == control["goal_id"]
                and payload.get("scienceGoalRevision") == control["revision"])


def _conflict(lang, zh, en):
    return HTTPException(409, say({"zh": zh, "en": en}, lang))


def _change(current: ScienceGoalOut, data: ScienceGoalUpdate, lang) -> tuple[dict, bool]:
    """Produce a new control revision. Reopening a finished goal always creates a fresh ID."""
    if data.expected_revision != current.revision:
        raise _conflict(lang, "目标已更新，请刷新后重试。", "The goal changed. Refresh and retry.")
    at = datetime.now(UTC).isoformat()
    amendments = [entry.model_dump() for entry in current.amendments]
    goal_id = current.goal_id
    enabled = current.enabled
    resume = False
    if data.action == "enable":
        if enabled:
            raise _conflict(lang, "科学增强已开启。", "Scientific enhancement is already enabled.")
        resume = bool(current.goal and current.status in _RESUMABLE)
        if not resume:
            goal_id, amendments = str(uuid4()), []
        enabled = True
    elif data.action == "pause":
        enabled = False
    elif data.action in {"revise", "end"}:
        if not current.goal or current.status not in {"running", "paused", "blocked"}:
            raise _conflict(lang, "没有可修改的研究目标。", "There is no editable research goal.")
        if data.action == "revise":
            if not data.goal or not data.goal.strip():
                raise HTTPException(
                    422, say({"zh": "请填写修订内容。", "en": "Enter a revision."}, lang),
                )
            amendments.append({"text": data.goal, "at": at})
        else:
            enabled = False
    if not goal_id or (data.action == "pause" and not current.enabled):
        raise _conflict(lang, "科学增强尚未开启。", "Scientific enhancement is off.")
    note = ""
    if current.goal and (data.action != "enable" or resume):
        note = say({
            "pause": {"zh": "科学增强已暂停，已有作业可能继续运行。",
                      "en": "Research paused. Submitted jobs may still be running."},
            "revise": {"zh": "修订已保存，需重新核对受影响的设计和证据。",
                       "en": "Revision saved. Affected methods and evidence need another check."},
            "end": {"zh": "目标已结束，保留研究记录。",
                    "en": "Goal ended. The research record is retained."},
            "enable": {"zh": "正在核对已有进度和剩余预算。",
                       "en": "Checking progress and remaining budget."},
        }[data.action], lang)
    return {
        "goal_id": goal_id, "revision": current.revision + 1,
        "enabled": enabled, "ended": data.action == "end",
        "updated_at": at, "amendments": amendments, "note": note,
    }, resume


async def _resume_command(db, session, user, control, progress, lang) -> Command | None:
    """Only a matching, durable, explicitly initiated goal can resume its original budget."""
    from app.services.harness_sessions import assert_conversation_runtime_available
    from app.services.local_execution import _recorded_research_deadline

    key = session.project_id, session.session_id
    if runtime.paused_binding(*key) or runtime.is_occupied(*key):
        # Sync updates this owner immediately. Never turn a pending approval into a new run.
        return None
    try:
        await assert_conversation_runtime_available(
            db, project_id=key[0], conversation_id=key[1], user_id=user.id,
        )
    except HarnessSessionError as exc:
        raise _conflict(
            lang, "请先恢复会话中待处理的审批。", "Recover the pending decision first.",
        ) from exc
    prior = await latest_root_run(db, *key)
    if not prior or prior.status not in TERMINAL_RUN_STATUSES:
        raise _conflict(
            lang, "请先确认上一轮执行和待处理的审批。", "Resolve the current turn first.",
        )
    if (await db.execute(turn_inputs.pending_inputs(session.session_id).limit(1))).first():
        raise _conflict(lang, "请先处理排队中的输入。", "Resolve queued inputs first.")
    origin = progress.get("origin_run_id")
    start = await db.scalar(select(Command).where(
        Command.project_id == key[0], Command.session_id == key[1], Command.run_id == origin,
        Command.kind == "run.start",
    ))
    if not start or start.payload.get("scienceGoalId") != control["goal_id"]:
        raise _conflict(
            lang, "无法确认原始研究委托，未重新派工。",
            "The original research instruction could not be verified. No work was dispatched.",
        )
    deadline = await _recorded_research_deadline(
        db, tenant_id=session.tenant_id, session_id=session.session_id, run_id=origin,
    )
    if deadline and datetime.fromisoformat(deadline["closeout_at"]) <= datetime.now(UTC):
        raise _conflict(
            lang, "原研究时限已到，未追加预算。", "The original research budget expired.",
        )
    return Command(
        tenant_id=session.tenant_id, workspace_id=session.workspace_id,
        project_id=key[0], session_id=key[1], actor_user_id=user.id,
        run_id=f"run_{uuid4().hex}", kind="run.continue",
        idempotency_key=f"science-resume:{control['goal_id']}:{control['revision']}",
        payload={
            "predecessorRunId": prior.id,
            "scienceGoalId": control["goal_id"], "scienceGoalRevision": control["revision"],
            "scienceGoalResume": True, "originRunId": origin, "language": lang,
            **({"researchDeadline": deadline} if deadline else {}),
        },
    )


async def _dispatch_resume(factory, command_id) -> None:
    try:
        await _execute_resume(factory, command_id)
    except Exception:
        # A rejected, not-yet-started dispatch must not retry indefinitely or
        # leave the UI claiming that research is running.
        logger.exception("Scientific resumption failed for command %s", command_id)
        async with factory() as db:
            command = await db.get(Command, command_id)
            if not command:
                return
            session = await db.get(SessionProjection, command.session_id)
            if not session:
                return
            await turn_inputs.lock_inputs(db, session)
            await db.refresh(command)
            if await db.get(Run, command.run_id) is not None:
                return
            reason = say({
                "zh": "未能恢复研究，请检查会话权限、执行环境和模型设置。",
                "en": "Unable to resume. Check permissions, the worker and model settings.",
            }, command.payload["language"])
            command.result = {"status": "blocked", "reason": reason}
            if matches_revision(session.science_goal, command.payload):
                session.science_goal = {**session.science_goal, "enabled": False, "failure": reason}
            await db.commit()


async def _execute_resume(factory, command_id) -> None:
    """The input lock and the first Run row fence re-delivery after a crash."""
    from app.services.local_execution import execute_local_turn, project_autonomy_policy

    async with factory() as db:
        command = await db.get(Command, command_id)
        if not command:
            return
        session = await db.get(SessionProjection, command.session_id)
        if not session:
            return
        await turn_inputs.lock_inputs(db, session)
        await db.refresh(command)
        if (command.result is not None or command.error is not None
                or await db.get(Run, command.run_id) is not None):
            return
        lang = command.payload["language"]
        key = session.project_id, session.session_id
        user = await db.get(User, command.actor_user_id)
        project = await db.get(Project, session.project_id)
        prior = await latest_root_run(db, *key)
        deadline = command.payload.get("researchDeadline")
        expired = deadline and datetime.fromisoformat(deadline["closeout_at"]) <= datetime.now(UTC)
        policy = await project_autonomy_policy(db, project, lang=lang)
        if (expired or not policy.unattended) and matches_revision(
            session.science_goal, command.payload,
        ):
            reason = policy.blocked_reason or say({
                "zh": "研究时限已到或执行环境已变化，未派发新任务。",
                "en": "The deadline passed or execution limits changed. No new work was sent.",
            }, lang)
            session.science_goal = {**session.science_goal, "enabled": False, "failure": reason}
            command.result = {"status": "blocked", "reason": reason}
            await db.commit()
            return
        if (not user or not project or project.status == ProjectStatus.ARCHIVED
                or project.deletion_requested_at or session.lifecycle_status != "active"
                or not matches_revision(session.science_goal, command.payload)
                or not prior or prior.id != command.payload["predecessorRunId"]
                or runtime.paused_binding(*key) or runtime.is_occupied(*key)):
            command.result = {"status": "superseded"}
            await db.commit()
            return
        await require_drive_access(db, user=user, project=project, session_id=session.session_id)

        async def observe(_event):
            pass

        await execute_local_turn(
            db, user=user, project=project, conversation=session,
            message=say(_RESUME_MESSAGE, lang), on_progress=observe,
            system_continuation=True, continuation=command,
        )


def _schedule(factory, command_id: str, project_id: str):
    from app.services.local_execution import retain_detached_execution

    task = asyncio.create_task(_dispatch_resume(factory, command_id))
    retain_detached_execution(task, project_id=project_id)


async def recover_pending_resumes(factory) -> None:
    """Recover only explicit resumptions committed before their first dispatch.

    Once a Run exists, ordinary liveness and restart policy own recovery.
    """
    async with factory() as db:
        pending = (await db.execute(
            select(Command.id, Command.project_id)
            .outerjoin(Run, Run.id == Command.run_id)
            .where(
                Command.kind == "run.continue",
                Command.idempotency_key.startswith("science-resume:"),
                Command.created_at < datetime.now(UTC) - timedelta(seconds=60),
                Command.result.is_(None), Command.error.is_(None), Run.id.is_(None),
            )
        )).all()
    for command_id, project_id in pending:
        _schedule(factory, command_id, project_id)


async def update_goal(db, *, session, user, project, data: ScienceGoalUpdate, lang):
    from app.database import get_session_factory
    from app.services.local_execution import project_autonomy_policy
    from app.services.restart_resume import worker_presence
    from app.services.turn_stop import request_stop

    key = session.project_id, session.session_id
    if not runtime.has_live_runtime(*key) and worker_presence(*key) == "live":
        if not await runtime.adopt_live_worker(*key, owner_user_id=user.id):
            raise _conflict(lang, "当前执行进程无法连接。", "The current worker is unreachable.")
    session = await turn_inputs.lock_inputs(db, session)
    if not session or session.lifecycle_status != "active" or session.archived_at:
        raise _conflict(lang, "只读会话不能切换目标。", "The session is read-only.")
    progress = await _read(session)
    current = _view(session.science_goal, progress)
    control, resume = _change(current, data, lang)
    policy = await project_autonomy_policy(db, project, lang=lang)
    worker = runtime.science_goal_worker(*key)
    if control["enabled"]:
        if not policy.unattended:
            raise HTTPException(409, policy.blocked_reason or say({
                "zh": "当前环境无法自动续轮。", "en": "Automatic continuation is unavailable.",
            }, lang))
        if worker and (not worker.supports_science_goal or worker.private_runtime_root is not None):
            raise _conflict(
                lang, "当前进程无法持久保存科学增强进度。请检查会话目录并重启执行进程。",
                "Check the session directory and restart the worker to enable scientific goals.",
            )
    resume_command = (
        await _resume_command(db, session, user, control, progress, lang) if resume else None
    )
    if resume_command is not None:
        db.add(resume_command)
    session.science_goal = control
    await db.commit()
    if resume_command is not None:
        # This idle worker receives the control and its one-shot resume together.
        _schedule(get_session_factory(), resume_command.id, key[0])
        return _view(control, progress)
    sync_error = None
    try:
        await runtime.sync_science_goal(
            *key, wire_control(control, can_continue=policy.unattended), policy,
        )
    except (HarnessSessionError, OSError, TimeoutError) as exc:
        logger.warning("Goal sync not confirmed for %s", key, exc_info=True)
        sync_error = exc
    if control["ended"]:
        latest = await latest_root_run(db, *key)
        if latest and latest.status in CANCELLABLE_RUN_STATUSES:
            start = await db.scalar(select(Command).where(
                Command.session_id == key[1], Command.run_id == latest.id,
                Command.kind.in_(("run.start", "run.continue")),
            ))
            if start and start.payload.get("scienceGoalId") == control["goal_id"]:
                try:
                    await request_stop(db, session, latest, user.id, "science_goal_ended")
                except (HarnessSessionError, OSError, TimeoutError):
                    logger.warning("Goal stop not confirmed for %s", key, exc_info=True)
                    raise _conflict(
                        lang, "目标已结束，执行尚未确认停止。", "Goal ended. Stop not confirmed.",
                    )
    if sync_error:
        raise _conflict(
            lang, "已保存设置，但运行进程尚未确认。请刷新并检查在途工作。",
            "Saved. The worker did not acknowledge the change. Check ongoing work.",
        ) from sync_error
    return await read_goal(session)
