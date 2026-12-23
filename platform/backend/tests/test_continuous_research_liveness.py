"""A failed admission, missing observer or lost final line cannot strand a study."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.execution import Command, Run, SessionProjection
from app.models.project import OperationMode, ProjectConfig
from app.models.user import User
from app.services import harness_sessions as hs
from app.services import local_execution, restart_resume, turn_stop
from tests import test_a_rejoined_turn_settles_in_the_new_backend as rejoin
from tests._live_worker import cue, declare_activity
from tests.test_a_crashed_reader_says_so import _Channel
from tests.test_continuous_run_resumes_after_restart import _seed
from tests.test_typed_provider_failure_continues_with_a_bound import drain

runtime_client = rejoin.runtime_client
seeded = rejoin.seeded
adoption_wired = rejoin.adoption_wired


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(restart_resume, "_resuming", set())
    monkeypatch.setattr(restart_resume, "_waiting", {})
    monkeypatch.setattr(hs.harness_session_manager, "_sessions", {})


async def _mode(db):
    await db.execute(
        update(ProjectConfig).values(
            operation_mode=OperationMode.CONTINUOUS_RESEARCH,
            autonomous_authorized_risk_classes=[],
        )
    )
    await db.commit()


async def test_unstartable_sessions_cannot_starve_the_rest(db_session, db_engine, monkeypatch):
    ids = [await _seed(db_session) for _ in range(4)]
    await _mode(db_session)
    broken = await db_session.get(Run, ids.pop())
    broken.summary = {"failure": ["unreadable"]}
    await db_session.commit()
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(restart_resume, "MAX_RESUMES_PER_PASS", 1)
    monkeypatch.setattr(
        hs.harness_session_manager,
        "adopt_live_worker",
        AsyncMock(side_effect=PermissionError("cannot reconnect")),
    )
    attempts = []

    async def cannot_launch(db, **kwargs):
        attempts.append(kwargs["continuation"].payload["predecessorRunId"])
        raise OSError("missing runtime")

    monkeypatch.setattr(local_execution, "execute_local_turn", cannot_launch)
    for _ in ids:
        assert len(await restart_resume.resume_interrupted_continuous_runs(factory)) == 1
        await drain()
    assert set(attempts) == set(ids)


@pytest.mark.parametrize("order", ["before", "after", "none"])
async def test_losing_a_watcher_is_distinct_from_the_users_stop(db_session, order):
    rid = await _seed(db_session)
    await _mode(db_session)
    run = await db_session.get(Run, rid)
    session = await db_session.get(SessionProjection, run.session_id)
    user = await db_session.get(User, session.created_by_user_id)

    async def record(actor):
        await turn_stop._record(
            db_session,
            run,
            user.id,
            f"stop-{actor}",
            event="execution_interrupt_requested",
            requested_by=actor,
            reason="test",
        )

    if order == "before":
        await record(user.id)
    await record("no_watcher")
    if order == "after":
        await record(user.id)
    await db_session.refresh(run)
    assert run.summary["workerDisconnectedAt"]
    assert bool(run.summary.get("interruptionRequestedAt")) == (order != "none")
    from app.services.run_status import project_run_status

    project_run_status(run, "cancelled", source="projector", evidence={"kind": "run.cancelled"})
    run.summary = {
        **run.summary,
        "approvalMode": "continuous_research",
        "workerStopReason": "no_watcher",
    }
    source = await db_session.scalar(select(Command).where(Command.run_id == rid))
    source.result = {"status": "cancelled"}
    await db_session.commit()
    find = restart_resume.find_resumable_continuous_runs
    targets = await find(db_session)
    if order != "none":
        assert not targets
        return
    (target,) = targets
    assert target.run_id == rid and target.continuous_research
    original = run.summary
    for update_ in (
        {"workerStopReason": "user"},
        {"approvalMode": "assisted"},
        {"researchDeadline": {"closeout_at": (datetime.now(UTC) - timedelta(days=1)).isoformat()}},
    ):
        run.summary = {**original, **update_}
        assert not await find(db_session)
    run.summary = {**original, "interruptionRequestedAt": datetime.now(UTC).isoformat()}
    await db_session.commit()
    assert await restart_resume._claim_continuation(db_session, target, session, user) is None


@pytest.mark.parametrize("terminal", ["result", "error"])
@pytest.mark.parametrize("stale_activity", [False, True])
async def test_quiet_socket_uses_only_the_current_worker_and_original_request(
    tmp_path,
    monkeypatch,
    terminal,
    stale_activity,
):
    lock, events = tmp_path / ".chat.lock", tmp_path / "events.jsonl"
    session = hs._ProjectHarnessSession(
        project_id="p",
        session_id="s",
        owner_user_id="u",
        platform_context_hash=None,
        spawn_token="current",
        process=SimpleNamespace(pid=909, returncode=None),
        stderr_task=None,
        provider_secrets=[],
        channel=_Channel([]),
    )
    session.autonomy_mode = "continuous_research"
    session._QUIET_CHECK_SECONDS = 0.01
    session.binding = hs.AppRunBinding("u", "s", "r", "s")
    monkeypatch.setattr(hs, "_session_lock_path", lambda *_: lock)
    request_id = "unattended-r"
    activity = SimpleNamespace(turn_id=request_id, state="working") if stale_activity else None
    monkeypatch.setattr(hs, "read_worker_activity", lambda *_: activity)
    records = [
        dict(type="result", request_id="unattended-other", data={"status": "completed"}),
        dict(type="error", request_id="status-check", code="ignored"),
        dict(type="transcript", request_id=request_id, event={"source": "original"}),
        dict(
            type=terminal,
            request_id=request_id,
            data={"status": "cancelled"},
            code="upstream_unavailable",
            message="temporarily offline",
        ),
    ]
    events.write_text("".join(json.dumps(e) + "\n" for e in records))
    row = {"pid": 909, "events_path": str(events)}
    lock.write_text(json.dumps({**row, "spawn_token": "wrong"}))
    sink = AsyncMock()
    session.channel.send_line = AsyncMock()
    try:
        async with session._awaiting(request_id, AsyncMock(), sink, conversation=True) as queue:
            monitor = asyncio.create_task(
                session._await_terminal(
                    queue,
                    terminal_types={"result"},
                    timeout_seconds=None,
                )
            )
            await asyncio.sleep(0.05)
            assert not monitor.done() and not sink.await_count
            lock.write_text(json.dumps({**row, "spawn_token": "current"}))
            if terminal == "result":
                assert await asyncio.wait_for(monitor, 2) == records[-1]
            else:
                with pytest.raises(hs.HarnessSessionError) as failure:
                    await asyncio.wait_for(monitor, 2)
                assert failure.value.code == "upstream_unavailable"
            assert sink.await_args_list[0].args[0] == records[-2]
            assert not session.channel.send_line.await_count
    finally:
        await session._cancel(session._reader)


@pytest.mark.parametrize("terminal", ["disconnected", "upstream"])
async def test_recovery_after_the_terminal_was_written_with_the_backend_offline(
    adoption_wired,
    seeded,
    terminal,
):
    item, factory = seeded
    request_id = f"unattended-{item.run_id}"
    async with factory() as db:
        await _mode(db)
    declare_activity(
        item.state_root,
        pid=item.proc.pid,
        spawn_token=rejoin.TOKEN,
        state="working",
        turn_id=request_id,
        app_binding=item.binding(),
    )
    if terminal == "upstream":
        cue(
            item.cue_dir,
            type="error",
            request_id=request_id,
            code="upstream_unavailable",
            message="service unavailable",
            error_type="TransientProviderError",
        )
    else:
        result = rejoin._completed_result(item, request_id, "Observer disconnected")
        cue(
            item.cue_dir,
            type="result",
            request_id=request_id,
            data={**result, "status": "cancelled", "stop_reason": "no_watcher"},
        )
    await rejoin._wait_until(
        lambda: any(e.get("request_id") == request_id for e in rejoin._events(item.state_root)),
        timeout=10,
        what="record terminal",
    )
    declare_activity(item.state_root, pid=item.proc.pid, spawn_token=rejoin.TOKEN, state="idle")
    assert await rejoin._adopt_through_the_real_entry(factory) == 0
    await asyncio.wait_for(drain(), 10)
    async with factory() as db:
        run = await db.get(Run, item.run_id)
        if terminal == "upstream":
            assert run.status == "failed" and run.summary["failure"]["retryable"] is True
        else:
            assert run.status == "cancelled" and run.summary["workerStopReason"] == "no_watcher"
        targets = await restart_resume.find_resumable_continuous_runs(db)
        assert [target.run_id for target in targets] == [item.run_id]


async def test_slow_publish_and_an_unreachable_stop_cannot_starve_recovery(
    db_engine,
    monkeypatch,
):
    from app.services import deliverable_publishing, turn_dispatch
    from app.services import delivery_scheduler as scheduler

    delivered = asyncio.Event()
    checked = asyncio.Event()

    async def slow_delivery(db):
        delivered.set()
        await asyncio.Event().wait()

    async def resume(factory):
        await delivered.wait()
        checked.set()
        return []

    monkeypatch.setattr(
        "app.database.get_session_factory",
        lambda: async_sessionmaker(db_engine, expire_on_commit=False),
    )
    monkeypatch.setattr(scheduler, "INITIAL_DELAY_SECONDS", 0)
    monkeypatch.setattr(deliverable_publishing, "reconcile_pending_deliveries", slow_delivery)
    monkeypatch.setattr(turn_stop, "recover_stops", AsyncMock(side_effect=OSError("lost control")))
    monkeypatch.setattr(turn_dispatch, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(restart_resume, "resume_interrupted_continuous_runs", resume)
    loop = scheduler.DeliveryReconciler()
    loop.start()
    try:
        await asyncio.wait_for(checked.wait(), 2)
    finally:
        await loop.stop()


async def test_idle_worker_cannot_strand_a_reserved_but_undispatched_continuation(
    db_session,
    monkeypatch,
):
    rid = await _seed(db_session)
    await _mode(db_session)
    parent = await db_session.get(Run, rid)
    session = await db_session.get(SessionProjection, parent.session_id)
    user = await db_session.get(User, session.created_by_user_id)
    (target,) = await restart_resume.find_resumable_continuous_runs(db_session)
    command = await restart_resume._claim_continuation(db_session, target, session, user)
    db_session.add(
        Run(
            id=command.run_id,
            tenant_id=parent.tenant_id,
            workspace_id=parent.workspace_id,
            project_id=parent.project_id,
            session_id=parent.session_id,
            status="dispatching",
            created_at=datetime.now(UTC) + timedelta(seconds=1),
        )
    )
    await db_session.commit()
    monkeypatch.setattr(hs.harness_session_manager, "has_live_runtime", lambda *_: True)
    monkeypatch.setattr(restart_resume, "worker_presence", lambda *_: "live")
    monkeypatch.setattr(hs, "read_worker_activity", lambda *_: SimpleNamespace(declared="idle"))
    monkeypatch.setattr(hs.harness_session_manager, "is_occupied", lambda *_: False)
    find = restart_resume.find_resumable_continuous_runs
    assert await find(db_session) == [target]
    assert await restart_resume._claim_continuation(db_session, target, session, user) is None
    monkeypatch.setattr(hs.harness_session_manager, "is_occupied", lambda *_: True)
    assert not await find(db_session)


async def test_cancelling_before_worker_dispatch_releases_the_recovery_slot(
    db_session,
    db_engine,
    monkeypatch,
):
    rid = await _seed(db_session)
    await _mode(db_session)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    cancelled = []

    def immediate_shutdown(task, **kwargs):
        cancelled.append(task)
        task.cancel()

    monkeypatch.setattr(local_execution, "retain_detached_execution", immediate_shutdown)
    for _ in range(2):
        assert await restart_resume.resume_interrupted_continuous_runs(factory) == [rid]
        await asyncio.gather(*cancelled, return_exceptions=True)
        assert not restart_resume._resuming


async def test_later_stop_supersedes_a_previously_reserved_continuation(db_session):
    rid = await _seed(db_session)
    await _mode(db_session)
    run = await db_session.get(Run, rid)
    session = await db_session.get(SessionProjection, run.session_id)
    user = await db_session.get(User, session.created_by_user_id)
    (target,) = await restart_resume.find_resumable_continuous_runs(db_session)
    claim = restart_resume._claim_continuation
    reserved = await claim(db_session, target, session, user)
    reserved.updated_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.add(
        Run(
            id="run_user_stopped",
            tenant_id=run.tenant_id,
            workspace_id=run.workspace_id,
            project_id=run.project_id,
            session_id=run.session_id,
            status="cancelled",
            created_at=datetime.now(UTC) + timedelta(seconds=1),
        )
    )
    await db_session.commit()
    assert await claim(db_session, target, session, user) is None
