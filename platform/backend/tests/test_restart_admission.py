"""Only database admission can be retried. A dispatched turn is never repeated."""

import asyncio
import sqlite3

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import is_sqlite_busy
from app.models.execution import Command, Run, SessionProjection
from app.services import local_execution, restart_resume
from tests.test_continuous_run_resumes_after_restart import _seed
from tests.test_typed_provider_failure_continues_with_a_bound import drain


async def test_restart_waits_for_sqlite_and_releases_the_writer_before_dispatch(
    db_session, db_engine, worker_database_url, monkeypatch,
):
    ids = {await _seed(db_session) for _ in range(5)}
    # A second connection holds the actual database writer past the first timeout.
    engine = create_async_engine(worker_database_url, connect_args={"timeout": 0.02})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    busy = asyncio.Event()
    started = asyncio.Event()
    release = asyncio.Event()
    dispatched = []

    @event.listens_for(engine.sync_engine, "handle_error")
    def observe(context):
        if is_sqlite_busy(context.original_exception):
            busy.set()

    async def execute(db, **kwargs):
        assert not db.in_transaction()
        dispatched.append(kwargs["continuation"].payload["predecessorRunId"])
        if len(dispatched) == len(ids):
            started.set()
        await release.wait()

    monkeypatch.setattr(local_execution, "execute_local_turn", execute)
    try:
        async with db_engine.connect() as other:
            await other.exec_driver_sql("BEGIN IMMEDIATE")
            assert set(await restart_resume.resume_interrupted_continuous_runs(factory)) == ids
            await asyncio.wait_for(busy.wait(), 3)
            assert not dispatched
            await other.rollback()
        await asyncio.wait_for(started.wait(), 4)
        assert len(dispatched) == len(ids) and set(dispatched) == ids
    finally:
        release.set()
        await drain()
        await engine.dispose()


@pytest.mark.parametrize("stop", [False, True])
async def test_snapshot_busy_rolls_back_the_claim_and_rechecks_user_intent(
    db_session, db_engine, monkeypatch, stop,
):
    rid = await _seed(db_session)
    target, = await restart_resume.find_resumable_continuous_runs(db_session)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    blocked = asyncio.Event()
    dispatched = []

    @event.listens_for(db_engine.sync_engine, "do_execute")
    def conflict(cursor, statement, parameters, context):
        if (statement.startswith("UPDATE sessions SET platform_context_snapshot")
                and not blocked.is_set()):
            blocked.set()
            raise sqlite3.OperationalError("database is locked")

    async def execute(db, **kwargs):
        command = kwargs["continuation"]
        async with factory() as reader:
            session = await reader.get(SessionProjection, target.session_id)
            assert session.platform_context_snapshot["project"]["id"] == target.project_id
            assert await reader.get(Command, command.id)
        dispatched.append(command.id)

    monkeypatch.setattr(local_execution, "execute_local_turn", execute)
    task = asyncio.create_task(restart_resume._resume_one(factory, target))
    try:
        await asyncio.wait_for(blocked.wait(), 3)
        if stop:
            run = await db_session.get(Run, rid)
            run.summary = {"interruptionRequestedAt": "2026-12-31T00:00:00Z"}
            await db_session.commit()
    finally:
        await task
    commands = await db_session.scalars(select(Command.id).where(Command.kind == "run.continue"))
    assert list(commands) == dispatched
    assert len(dispatched) == (0 if stop else 1)


async def test_database_error_after_dispatch_cannot_retry_the_worker(
    db_session, db_engine, monkeypatch,
):
    await _seed(db_session)
    target, = await restart_resume.find_resumable_continuous_runs(db_session)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    calls = []

    async def execute(db, **kwargs):
        calls.append(kwargs["continuation"].id)
        raise OperationalError("UPDATE runs", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(local_execution, "execute_local_turn", execute)
    await restart_resume._resume_one(factory, target)
    commands = await db_session.scalars(select(Command.id).where(Command.kind == "run.continue"))
    assert len(calls) == 1 and list(commands) == calls


@pytest.mark.parametrize("timing", ["registering", "after_scan"])
async def test_held_session_lock_fences_recovery_even_during_registration(
    db_session, db_engine, monkeypatch, tmp_path, timing,
):
    from app.services import harness_sessions as hs

    rid = await _seed(db_session)
    target, = await restart_resume.find_resumable_continuous_runs(db_session)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    path = tmp_path / ".chat.lock"
    monkeypatch.setattr(hs, "_session_lock_path", lambda *_: path)
    filelock = hs.harness_module("shared.lib.filelock")
    calls = []

    async def execute(db, **kwargs):
        calls.append(kwargs["continuation"].run_id)

    monkeypatch.setattr(local_execution, "execute_local_turn", execute)
    with path.open("w+b") as handle:
        if timing == "registering":
            # The worker takes the lock before publishing its PID and socket.
            filelock.acquire(handle)
        else:
            def become_owner(run):
                filelock.acquire(handle)
                return None, ""

            monkeypatch.setattr(hs, "terminal_result_on_disk", become_owner)
        await restart_resume._resume_one(factory, target)
        assert hs._session_lock_held(path)
        assert not calls
        assert not await db_session.scalar(select(Command.id).where(Command.kind == "run.continue"))
    targets = await restart_resume.find_resumable_continuous_runs(db_session)
    assert [t.run_id for t in targets] == [rid]
