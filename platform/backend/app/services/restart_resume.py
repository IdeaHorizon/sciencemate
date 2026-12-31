"""Reconcile continuous work using existing commands, workers and checkpoints.

One durable run.continue command binds a successor to its predecessor. Command
updated_at is the bounded dispatch claim until a worker/attempt takes ownership;
there is no recovery table, job copy, or second scheduler.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.database import is_sqlite_busy
from app.models.execution import ASSERTS_ACTIVE_WORK, Command, Run, RunStatus
from app.services.run_liveness import ACTIVITY_LEASE_SECONDS

logger = logging.getLogger(__name__)
MAX_RESUMES_PER_PASS = 5
SQLITE_ADMISSION_BACKOFF = (0.1, 0.3, 0.9)
MAX_RECOVERY_ATTEMPTS = 3
RESEARCH_RETRY_INTERVAL = timedelta(minutes=15)
_resuming: set[str] = set()
# Fair admission only. Source of truth remains the latest durable intent.
_waiting: dict[tuple[str, str], None] = {}


@dataclass(frozen=True)
class ResumeTarget:
    run_id: str
    project_id: str
    session_id: str
    continuous_research: bool = False


def worker_presence(project_id: str, session_id: str) -> str:
    """A live PID can be recycled. Only a confirmed free lock rules it out."""
    from app.services.harness_imports import harness_module
    from app.services.harness_sessions import _session_lock_held, _session_lock_path
    from app.services.session_event_log import registry_row

    path = _session_lock_path(project_id, session_id)
    if path is None:
        return "unknown"
    # The worker first takes the OS lock, then publishes its identity. A
    # partial registry (or the previous generation's PID) cannot grant a turn.
    held = _session_lock_held(path)
    if held is True:
        return "live"
    pid = registry_row(path).get("pid")
    if not isinstance(pid, int) or pid <= 1:
        return "unknown"
    if held is False:
        return "dead"
    # A failed probe or unreachable control socket cannot authorize a second writer.
    return "live" if harness_module("shared.lib.process_control").alive(pid) else "dead"


def _recovery_worker(project_id: str, session_id: str) -> str:
    """Only a worker we control and can confirm idle may accept a continuation."""
    from app.services.harness_sessions import harness_session_manager, read_worker_activity

    key = project_id, session_id
    if not harness_session_manager.has_live_runtime(*key):
        return worker_presence(*key)
    activity = read_worker_activity(*key)
    if (activity is not None and activity.declared == "idle"
            and not harness_session_manager.is_occupied(*key)
            and harness_session_manager.paused_binding(*key) is None):
        return "idle"
    return "live"


def _ordered_roots():
    return (
        select(Run)
        .where(Run.tenant_id == settings.runtime_tenant_id, Run.parent_run_id.is_(None))
        .order_by(Run.created_at.desc(), Run.id.desc())
    )


async def _latest_root(db, project_id: str, session_id: str) -> Run | None:
    return await db.scalar(
        _ordered_roots()
        .where(Run.project_id == project_id, Run.session_id == session_id)
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def _latest_runs(db) -> list[Run]:
    rows = await db.scalars(_ordered_roots())
    latest = {}
    for run in rows:
        latest.setdefault((run.project_id, run.session_id), run)
    return list(latest.values())


def _retryable_provider_failure(run: Run) -> bool:
    failure = (run.summary or {}).get("failure") or {}
    # This is the worker's existing typed classification from
    # core.llm.is_transient_provider_error, not another HTTP/provider list.
    return failure.get("code") == "upstream_unavailable" and failure.get("retryable") is True


def _disconnected_research(run: Run) -> bool:
    summary = run.summary if isinstance(run.summary, dict) else {}
    return (
        run.status in {RunStatus.CANCELLED.value, RunStatus.INCOMPLETE.value}
        and summary.get("workerStopReason") == "no_watcher"
        and summary.get("approvalMode") == "continuous_research"
        and not summary.get("interruptionRequestedAt")
        and not summary.get("interruptionDeliveredAt")
    )


def _unsent_research_continuation(run: Run) -> bool:
    """Only an automatic continuation with host evidence that no write was attempted."""
    summary = run.summary or {}
    failure = summary.get("failure") or {}
    return (
        run.status == RunStatus.FAILED.value
        and summary.get("approvalMode") == "continuous_research"
        and bool(summary.get("continuationOf"))
        and failure.get("code") == "harness_message_not_sent"
        and failure.get("requestDispatched") is False
        and failure.get("retryable") is True
    )


async def find_resumable_continuous_runs(
    db,
    *,
    now: datetime | None = None,
) -> list[ResumeTarget]:
    targets = []
    # Select the latest root across all statuses before trying any recovery.
    # A later user action supersedes the entire older command lineage.
    for run in await _latest_runs(db):
        try:
            target = await _resumable(db, run, now or datetime.now(UTC), None)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
            # One corrupt command or inaccessible worker directory cannot
            # authorize this run or prevent every other session from resuming.
            logger.exception("Cannot verify recovery eligibility for run %s", run.id)
            continue
        if target:
            targets.append(target)
    return targets


async def _resumable(db, run: Run, at: datetime, own_reservation: str | None):
    from app.models.execution import RunAttempt, SessionProjection
    from app.models.project import OperationMode, Project, ProjectStatus
    from app.services import run_liveness
    from app.services.local_execution import project_autonomy_policy

    active = {s.value for s in ASSERTS_ACTIVE_WORK}
    summary = run.summary or {}
    interrupted = bool((summary.get("failure") or {}).get("runtimeInterrupted"))
    unsent = _unsent_research_continuation(run)
    disconnected = _disconnected_research(run)
    can_reuse_idle = _retryable_provider_failure(run) or unsent or disconnected
    recoverable = interrupted or can_reuse_idle
    if run.status not in active and not (
        run.status == RunStatus.STALE_UNKNOWN.value or disconnected
        or (run.status == RunStatus.FAILED.value and recoverable)
    ):
        return None
    if summary.get("interruptionRequestedAt") or summary.get("interruptionDeliveredAt"):
        return None
    session = await db.get(SessionProjection, run.session_id)
    project = await db.get(Project, run.project_id)
    if (
        session is None
        or session.project_id != run.project_id
        or session.tenant_id != run.tenant_id
        or session.archived_at is not None
        or session.lifecycle_status != "active"
        or project is None
        or project.status == ProjectStatus.ARCHIVED
        or project.deletion_requested_at is not None
    ):
        return None
    policy = await project_autonomy_policy(db, project)
    ongoing = policy.mode == OperationMode.CONTINUOUS_RESEARCH
    if not policy.resume_after_restart or ((unsent or disconnected) and not ongoing):
        return None
    presence = _recovery_worker(run.project_id, run.session_id)
    if presence == "live":
        return None
    attempt = await db.scalar(
        select(RunAttempt)
        .where(
            RunAttempt.run_id == run.id,
        )
        .order_by(RunAttempt.attempt_no.desc())
        .limit(1)
    )
    command = await db.scalar(
        select(Command)
        .where(
            Command.run_id == run.id,
            Command.session_id == run.session_id,
            Command.project_id == run.project_id,
            Command.tenant_id == run.tenant_id,
            Command.kind.like("run.%"),
        )
        .order_by(Command.created_at.desc())
        .limit(1)
    )
    if command is None:
        return None  # no durable execution intent; an old status alone is not work
    if command.payload.get("continuousResearch") and not ongoing:
        return None
    if unsent and (
        command.kind != "run.continue"
        or command.idempotency_key != f"continuation:{summary['continuationOf']}"
        or command.payload.get("predecessorRunId") != summary["continuationOf"]
    ):
        return None
    if command.payload.get("scienceGoalId"):
        from app.services.science_goals import matches_revision, read_goal

        if (not matches_revision(session.science_goal, command.payload)
                or (await read_goal(session)).status != "running"):
            return None
    pending = command.result is None and command.error is None
    if not pending and not recoverable:
        return None
    reserved_only = (pending and command.kind == "run.continue"
                     and (attempt is None or not attempt.sandbox_manifest))
    if presence == "idle" and not (can_reuse_idle or (ongoing and reserved_only)):
        # A live worker may be handing its terminal to the original observer.
        # Only the unstarted reservation (no frozen execution) is reclaimable.
        return None
    # No arbitrary task expiry: a silent model heartbeat cannot revoke a
    # continuous task. Unknown liveness still uses the existing activity lease.
    if presence != "dead" and not recoverable and attempt is not None:
        if (
            run_liveness.activity(run, attempt=attempt, now=at, has_live_binding=False)
            != "unknown"
        ):
            return None
    target_id = run.id
    if reserved_only:
        # The same durable dispatch can outlive the process which reserved
        # it, including Run-created/attempt-not-created. No worker could have
        # received an execution without the frozen attempt manifest.
        target_id = command.payload["predecessorRunId"]
    if target_id in _resuming and target_id != own_reservation:
        return None
    if ongoing and recoverable:
        from app.services.turn_inputs import deadline_expired
        deadline = summary.get("researchDeadline") or command.payload.get("researchDeadline")
        if deadline_expired(deadline):
            return None
        if (run.updated_at + RESEARCH_RETRY_INTERVAL > at
                and await _recovery_depth(db, run.id) >= MAX_RECOVERY_ATTEMPTS):
            return None
    return ResumeTarget(target_id, run.project_id, run.session_id, ongoing)


_CONTINUATION_MESSAGE = (
    "平台执行进程中断；从本会话已保存的断点继续。先核对现有作业与结果，"
    "复用仍在运行或已完成的物理作业，不要重新提交。未知副作用必须先对账。"
)


async def _claim_open_command(db, command, *, now: datetime) -> bool:
    claimed = await db.execute(
        update(Command)
        .where(
            Command.id == command.id,
            Command.updated_at == command.updated_at,
            Command.updated_at < now - timedelta(seconds=ACTIVITY_LEASE_SECONDS),
            Command.result.is_(None),
            Command.error.is_(None),
        )
        .values(updated_at=now)
    )
    return claimed.rowcount == 1


async def _recovery_depth(db, run_id: str) -> int:
    depth, seen = 0, set()
    while run_id not in seen and depth < MAX_RECOVERY_ATTEMPTS:
        seen.add(run_id)
        command = await db.scalar(
            select(Command)
            .where(
                Command.run_id == run_id,
                Command.kind == "run.continue",
                Command.tenant_id == settings.runtime_tenant_id,
            )
            .order_by(Command.created_at.desc())
            .limit(1)
        )
        if command is None:
            break
        depth += 1
        run_id = command.payload.get("predecessorRunId")
        if not run_id:
            break
    return depth


async def _claim_continuation(db, target, session, user):
    from app.services.turn_inputs import PENDING, lock_inputs

    # A manual Continue and an unattended retry must not both claim a turn,
    # including the interval between recording intent and creating the Run.
    await lock_inputs(db, session)
    # Inspecting an old journal or waiting for a writer can outlast worker
    # startup. Never reserve a successor over a newly registered owner.
    if _recovery_worker(target.project_id, target.session_id) == "live":
        return None
    predecessor = await db.get(Run, target.run_id, populate_existing=True)
    if (predecessor is None or predecessor.session_id != target.session_id
            or predecessor.project_id != target.project_id
            or predecessor.tenant_id != session.tenant_id
            or (predecessor.summary or {}).get("interruptionRequestedAt")
            or (predecessor.summary or {}).get("interruptionDeliveredAt")
            or (predecessor.status == RunStatus.CANCELLED.value and not (
                target.continuous_research and _disconnected_research(predecessor)
            ))):
        return None
    key = f"continuation:{target.run_id}"
    command = await db.scalar(
        select(Command).where(
            Command.tenant_id == session.tenant_id,
            Command.actor_user_id == user.id,
            Command.idempotency_key == key,
        )
    )
    now = datetime.now(UTC)
    # Recheck the latest decision under the input lock, including reclaims
    # of an old command. A later user stop must win the admission race.
    latest = await _latest_root(db, target.project_id, target.session_id)
    if latest is None:
        return None
    if latest.id != target.run_id and (
        command is None or latest.id != command.run_id
        or latest.status not in {s.value for s in ASSERTS_ACTIVE_WORK}
        or (latest.summary or {}).get("interruptionRequestedAt")
        or (latest.summary or {}).get("interruptionDeliveredAt")
    ):
        return None
    if command is not None:
        if (command.project_id != target.project_id or command.session_id != target.session_id
                or command.kind != "run.continue"
                or command.payload.get("predecessorRunId") != target.run_id):
            return None
        if command.result is not None or command.error is not None:
            return None
        # Compare-and-swap the existing command's dispatch claim. Concurrent
        # consumers cannot both acquire it, including when no Run was created yet.
        return command if await _claim_open_command(db, command, now=now) else None
    manual = await db.scalar(select(Command.id).where(
        Command.session_id == target.session_id, Command.kind == PENDING,
        Command.payload["target"]["mode"].as_string() == "continue",
        Command.payload["predecessor"].as_string() == target.run_id,
    ).limit(1))
    if manual:
        return None
    depth = await _recovery_depth(db, target.run_id)
    if depth >= MAX_RECOVERY_ATTEMPTS and not target.continuous_research:
        from app.services.app_events import record_app_event

        await record_app_event(
            db,
            session_id=target.session_id,
            kind="run.recovery_attention",
            run_id=target.run_id,
            payload={"reason": "recovery_attempt_budget", "attempts": depth},
            dedupe_key=f"recovery-budget:{target.run_id}",
        )
        return None
    deadline = (predecessor.summary or {}).get("researchDeadline")
    source = await db.scalar(select(Command).where(
        Command.run_id == target.run_id, Command.session_id == session.session_id,
        Command.kind.like("run.%"),
    ).order_by(Command.created_at.desc()).limit(1))
    goal = {
        key: source.payload[key]
        for key in ("scienceGoalId", "scienceGoalRevision", "originRunId")
        if source and key in source.payload
    }
    command = Command(
        tenant_id=session.tenant_id,
        workspace_id=session.workspace_id,
        project_id=target.project_id,
        session_id=target.session_id,
        actor_user_id=user.id,
        kind="run.continue",
        idempotency_key=key,
        run_id="run_" + uuid5(NAMESPACE_URL, key).hex,
        payload={"predecessorRunId": target.run_id, **goal,
                 **({"continuousResearch": True} if target.continuous_research else {}),
                 **({"researchDeadline": deadline} if deadline else {})},
        updated_at=now,
    )
    db.add(command)
    await db.flush()  # unique command key arbitrates two first-time consumers
    return command


async def _prepare_resume(db, target: ResumeTarget) -> dict | None:
    """Claim one command and persist its context in the same short transaction."""
    from app.models.execution import SessionProjection
    from app.models.project import Project
    from app.models.user import User
    from app.services.harness_sessions import terminal_result_on_disk
    from app.services.local_execution import RejoinTarget, _open_command_for_run
    from app.services.sessions import build_platform_context_snapshot

    latest = await _latest_root(db, target.project_id, target.session_id)
    if latest is None or await _resumable(db, latest, datetime.now(UTC), target.run_id) != target:
        return None
    session = await db.get(SessionProjection, target.session_id, with_for_update=True)
    if session is None:
        return None
    driver = session.initiating_user_id or session.created_by_user_id
    user = await db.get(User, driver) if driver else None
    project = await db.get(Project, target.project_id)
    if user is None or not user.is_active or project is None:
        return None

    run = await db.get(Run, target.run_id)
    result = None
    if run is not None and run.status in {s.value for s in ASSERTS_ACTIVE_WORK}:
        result, request_id = await asyncio.to_thread(terminal_result_on_disk, run)
    if result is not None:
        command = await _open_command_for_run(db, run_id=run.id)
        if command is None or not await _claim_open_command(db, command, now=datetime.now(UTC)):
            return None
        operation = {
            "message": "",
            "rejoin": RejoinTarget(run_id=run.id, request_id=request_id, disk_result=result),
        }
    else:
        command = await _claim_continuation(db, target, session, user)
        if command is None:
            return None
        operation = {
            "message": _CONTINUATION_MESSAGE,
            "system_continuation": True,
            "continuation": command,
        }
    session.platform_context_snapshot = build_platform_context_snapshot(
        project=project, session=session,
    )
    return {
        **operation,
        "project": project,
        "user": user,
        "conversation": session,
        "platform_context_snapshot": session.platform_context_snapshot,
    }


async def _resume_one(factory, target: ResumeTarget, *, admission=None) -> None:
    from app.services.harness_sessions import _replay_worker_events
    from app.services.local_execution import execute_local_turn

    async def _noop_progress(_event):
        return None

    try:
        async with factory() as db:
            # SQLAlchemy rolls back the entire admission on a failed flush/commit.
            # Re-read the user's intent on each attempt. Never replay execution.
            for delay in (0, *SQLITE_ADMISSION_BACKOFF):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    async with admission or nullcontext(), db.begin():
                        turn = await _prepare_resume(db, target)
                    break
                except OperationalError as exc:
                    if not is_sqlite_busy(exc):
                        raise
            else:
                logger.warning("SQLite still busy, deferring recovery of run %s", target.run_id)
                return
            if turn is None:
                return
            if rejoin := turn.get("rejoin"):
                await _replay_worker_events(
                    db, run=await db.get(Run, rejoin.run_id), owner_user_id=turn["user"].id,
                    request_id=rejoin.request_id, terminal_result=rejoin.disk_result,
                )
                await db.commit()
            await execute_local_turn(db, **turn, on_progress=_noop_progress)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("automatic continuation failed for run %s", target.run_id)


async def resume_interrupted_continuous_runs(factory) -> list[str]:
    from app.models.execution import SessionProjection
    from app.services.harness_sessions import harness_session_manager
    from app.services.local_execution import REJOIN_KIND, retain_detached_execution

    async with factory() as db:
        for run in await _latest_runs(db):
            try:
                # A failed attempt to start a new worker may be newer than the
                # run that still owns the session. Adopt the owner independently
                # of whether that failed command is eligible for another turn.
                if run.status not in {s.value for s in ASSERTS_ACTIVE_WORK} and not (
                    _disconnected_research(run)
                    or _retryable_provider_failure(run)
                    or _unsent_research_continuation(run)
                    or (run.status == RunStatus.FAILED.value
                        and worker_presence(run.project_id, run.session_id) == "live")
                ):
                    continue
                session = await db.get(SessionProjection, run.session_id)
                if (session is None or session.project_id != run.project_id
                        or session.tenant_id != run.tenant_id):
                    continue
                owner = session.initiating_user_id or session.created_by_user_id
                if owner:
                    await db.commit()
                    await harness_session_manager.adopt_live_worker(
                        run.project_id,
                        run.session_id,
                        owner_user_id=owner,
                    )
            except Exception:
                logger.exception("Cannot attach to worker for run %s", run.id)
        targets = await find_resumable_continuous_runs(db)
        admission = asyncio.Lock() if db.get_bind().dialect.name == "sqlite" else None
    # Rotate by session, not successor id. A failed admission can return
    # immediately and remain at the head of the newest-first list forever.
    eligible = {(t.project_id, t.session_id): t for t in targets}
    for key in list(_waiting):
        if key not in eligible:
            del _waiting[key]
    for key in eligible:
        _waiting.setdefault(key, None)
    started = []
    for key in list(_waiting):
        target = eligible[key]
        # A resumed study can run indefinitely. Limit new launches in each
        # reconciliation pass, keeping the per-run reservation until it returns.
        if len(started) >= MAX_RESUMES_PER_PASS:
            break
        if target.run_id in _resuming:
            continue
        del _waiting[key]
        _resuming.add(target.run_id)
        task = asyncio.create_task(
            _resume_one(factory, target, admission=admission), name=f"resume-{target.run_id[:12]}"
        )
        # Cancellation before the coroutine's first line skips its finally.
        task.add_done_callback(lambda _, rid=target.run_id: _resuming.discard(rid))
        retain_detached_execution(task, kind=REJOIN_KIND, project_id=target.project_id)
        started.append(target.run_id)
    return started
