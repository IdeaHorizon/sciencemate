"""Session controls are user decisions. Worker checkpoints are progress reports only."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.models.execution import (
    CANCELLABLE_RUN_STATUSES,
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
    "zh": "恢复本会话已保存的研究目标。先核对当前修订、时限、已有证据和在途作业回执，"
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
    elif not has_goal:
        status = "off"
    elif control.get("failure"):
        status = "blocked"
    elif not control["enabled"]:
        status = "paused"
    elif current and progress.get("status") in {"completed", "blocked", "paused", "ended"}:
        status = progress["status"]
    elif current and has_goal and progress.get("status") == "running":
        status = "running"
    else:
        status = "ready"
    return ScienceGoalOut.model_validate({
        **progress,
        "goal_id": control["goal_id"],
        "revision": control["revision"],
        "amendments": control["amendments"],
        # A stopped or interrupted turn does not change the user's preference.
        "enabled": control["enabled"] and status not in {"off", "completed", "ended"},
        "status": status,
        "reason": control.get("failure") or (
            progress.get("reason", "") if current else control.get("note", "")
        ),
        "next_step": "" if status == "ended" else progress.get("next_step", ""),
        "updated_at": (progress.get("updated_at") if current else None) or control["updated_at"],
    })


async def _active_goal_run(db, session, goal_id) -> Run | None:
    """A late settings sync cannot transfer the current chat turn to a saved goal."""
    run = await latest_root_run(db, session.project_id, session.session_id)
    if not run or run.tenant_id != session.tenant_id or run.status not in CANCELLABLE_RUN_STATUSES:
        return None
    owner = await db.scalar(select(Command.id).where(
        Command.tenant_id == session.tenant_id, Command.project_id == session.project_id,
        Command.session_id == session.session_id, Command.run_id == run.id,
        Command.kind.in_(("run.start", "run.continue")),
        Command.payload["scienceGoalId"].as_string() == goal_id,
    ))
    return run if owner else None


async def read_goal(session: SessionProjection, *, db=None) -> ScienceGoalOut:
    """API views also check ownership. Restart recovery reads the checkpoint before a retry."""
    view = _view(session.science_goal, await _read(session))
    if (db is not None and view.status == "running"
            and not await _active_goal_run(db, session, view.goal_id)):
        # Older workers reported "running" after an idle sync even if nothing began.
        view.status = "ready"
        view.reason = session.science_goal.get("note", "")
    return view


async def saved_binding(session) -> dict:
    """Never tag a new command with an empty, finished or unverified historical goal."""
    if not (getattr(session, "science_goal", None) or {}).get("enabled"):
        return {}
    saved = await read_goal(session)
    if not saved.enabled:
        return {}
    return {"scienceGoalId": saved.goal_id, "scienceGoalRevision": saved.revision}


def wire_control(
    control: dict | None, *, can_continue: bool, resume: bool = False, intake: bool = False,
) -> dict | None:
    if not control:
        return None
    return {
        **{k: control[k] for k in ("goal_id", "revision", "enabled", "ended", "amendments")},
        **({"switch_off": True} if control.get("switch_off") else {}),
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


def _change(current: ScienceGoalOut, data: ScienceGoalUpdate, lang) -> dict:
    """Only existing mandates can be controlled. New work is always ordinary chat."""
    if data.expected_revision != current.revision:
        raise _conflict(lang, "目标已更新，请刷新后重试。", "The goal changed. Refresh and retry.")
    at = datetime.now(UTC).isoformat()
    amendments = [entry.model_dump() for entry in current.amendments]
    goal_id = current.goal_id
    enabled = current.enabled
    if data.action == "enable":
        if not current.goal or current.status not in _RESUMABLE:
            raise _conflict(lang, "研究核验已纳入常规流程，请直接在对话中说明任务。",
                            "Research checks are built in. Give the task directly in chat.")
        if enabled:
            raise _conflict(lang, "原目标已关联。", "This goal is already linked.")
        enabled = True
    elif data.action in {"disable", "pause"}:
        enabled = False
    elif data.action in {"revise", "end"}:
        if not current.goal or current.status not in {"ready", "running", "paused", "blocked"}:
            raise _conflict(lang, "没有可修改的研究目标。", "There is no editable research goal.")
        if data.action == "revise":
            if not data.goal or not data.goal.strip():
                raise HTTPException(
                    422, say({"zh": "请填写修订内容。", "en": "Enter a revision."}, lang),
                )
            amendments.append({"text": data.goal, "at": at})
        else:
            enabled = False
    if not goal_id or (data.action in {"disable", "pause"} and not current.enabled):
        raise _conflict(lang, "未关联原研究目标。", "No saved goal is linked.")
    note = ""
    if current.goal:
        note = say({
            "disable": {"zh": "已解除原目标关联，保留研究记录。",
                        "en": "Saved goal unlinked. Progress retained."},
            "pause": {"zh": "原研究目标已暂停，已有作业可能继续运行。",
                      "en": "Research paused. Submitted jobs may still be running."},
            "revise": {"zh": "修订已保存，需重新核对受影响的设计和证据。",
                       "en": "Revision saved. Affected methods and evidence need another check."},
            "end": {"zh": "目标已结束，保留研究记录。",
                    "en": "Goal ended. The research record is retained."},
            "enable": {"zh": "已关联原目标。可在对话中继续上次任务。",
                       "en": "Saved goal linked. Continue the previous task in chat."},
        }[data.action], lang)
    return {
        "goal_id": goal_id, "revision": current.revision + 1,
        "enabled": enabled, "ended": data.action == "end",
        **({"switch_off": True} if data.action == "disable" else {}),
        "updated_at": at, "amendments": amendments, "note": note,
    }


async def saved_origin(db, session, predecessor, user) -> str | None:
    """Identify the original command for a saved pre-upgrade mandate.

    The chat queue owns turn eligibility, approval recovery and duplicate suppression.
    A checkpoint alone cannot authorize work or extend the original time limit.
    """
    from app.services.user_interface import language_for

    progress = await _read(session)
    control = session.science_goal
    if not progress.get("goal") or progress.get("status") in {"completed", "ended"}:
        return None
    origin = progress.get("origin_run_id")
    bindings = (await db.scalars(select(Command).where(
        Command.tenant_id == session.tenant_id, Command.project_id == session.project_id,
        Command.session_id == session.session_id,
        Command.run_id.in_([origin, predecessor]), Command.kind.in_(("run.start", "run.continue")),
    ))).all()
    if not any(c.run_id == predecessor and c.payload.get("scienceGoalId") == control["goal_id"]
               for c in bindings):
        return None  # The preceding chat turn was unrelated to this goal.
    if not origin or not any(
        c.run_id == origin and c.kind == "run.start"
        and c.payload.get("scienceGoalId") == control["goal_id"] for c in bindings
    ):
        raise _conflict(
            language_for(user), "无法核对原始研究委托，未重新派工。",
            "Could not verify the original research request. No work was dispatched.",
        )
    return origin


# Drain only commands that an older server committed before upgrade. Switching
# the preference never creates a command. New turns all enter via turn_inputs.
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
        policy = await project_autonomy_policy(db, project, lang=lang)
        if (turn_inputs.deadline_expired(deadline) or not policy.unattended) and matches_revision(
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
    control = _change(current, data, lang)
    policy = await project_autonomy_policy(db, project, lang=lang)
    worker = runtime.science_goal_worker(*key)
    if control["enabled"]:
        if not policy.unattended:
            raise HTTPException(409, policy.blocked_reason or say({
                "zh": "当前环境无法自动续轮。", "en": "Automatic continuation is unavailable.",
            }, lang))
        if worker and (not worker.supports_science_goal or worker.private_runtime_root is not None):
            raise _conflict(
                lang, "当前进程无法持久保存原研究进度。请检查会话目录并重启执行进程。",
                "Check the session directory and restart the worker to enable scientific goals.",
            )
    session.science_goal = control
    await db.commit()
    sync_error = None
    try:
        await runtime.sync_science_goal(
            *key, wire_control(control, can_continue=policy.unattended), policy,
        )
    except (HarnessSessionError, OSError, TimeoutError) as exc:
        logger.warning("Goal sync not confirmed for %s", key, exc_info=True)
        sync_error = exc
    if control["ended"]:
        latest = await _active_goal_run(db, session, control["goal_id"])
        if latest:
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
    return await read_goal(session, db=db)
