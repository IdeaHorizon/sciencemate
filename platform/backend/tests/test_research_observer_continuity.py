"""Real socket + SQLite fixtures, without an LLM or an external service."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.models.execution import Command, ExecutionEvent, Run, SessionMessage
from app.schemas.session import RunObservationOut
from app.services import harness_sessions as hs
from app.services.execution_ingest import IngestContext
from app.services.harness_sessions import harness_session_manager as manager
from app.services.local_execution import (
    REJOIN_KIND,
    detached_execution_count,
    rejoin_adopted_session,
)
from app.services.run_observation import live_observation, record_disconnect
from tests import test_a_rejoined_turn_settles_in_the_new_backend as setup
from tests import test_an_adopted_pause_keeps_its_original_owner as native
from tests._live_worker import cue, declare_activity
from tests.test_a_rejoined_turn_settles_in_the_new_backend import (
    RESEARCHER,
    TOKEN,
    _adopt_through_the_real_entry,
    _completed_result,
    _headers,
    _paused_result,
    _rejoin_is_waiting,
    _token,
    _wait_until,
)

pytestmark = pytest.mark.asyncio

runtime_client = setup.runtime_client
adoption_wired = setup.adoption_wired
seeded = setup.seeded
short_root = native.short_root
adopted_pause = native.adopted_pause


async def _adopt(item, factory, request):
    declare_activity(
        item.state_root,
        pid=item.proc.pid,
        spawn_token=TOKEN,
        state="working",
        turn_id=request,
        app_binding=item.binding(),
    )
    assert await _adopt_through_the_real_entry(factory) == 0
    await _rejoin_is_waiting(item, request)
    return manager.observer_for(item.project_id, item.session_id, item.run_id)


async def test_closed_channel_rejoins_same_worker_after_initial_repair_failure(
    adoption_wired,
    seeded,
    monkeypatch,
    runtime_client,
):
    item, factory = seeded
    request = "turn-observe-after-failed-repair"
    observer = await _adopt(item, factory, request)
    first = observer.channel
    identity = first.observer_id
    assert identity
    rejoin_adopted_session(observer)
    assert detached_execution_count(REJOIN_KIND) == 1
    original = hs._connect_control_address
    attempts = 0

    async def temporary_failure(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise hs.HarnessSessionError("observer temporarily unavailable")
        return await original(*args, **kwargs)

    monkeypatch.setattr(hs, "_connect_control_address", temporary_failure)
    first.close()
    await _wait_until(
        lambda: observer.channel is not first and request in observer._pending,
        timeout=20,
        what="repair the original observer",
    )
    assert observer.channel.observer_id == identity
    client, _ = runtime_client
    response = await client.get(
        f"/api/v1/projects/{item.project_id}/sessions/{item.session_id}",
        headers=_headers(await _token(client, RESEARCHER)),
    )
    assert response.status_code == 200
    assert response.json()["executionView"]["observation"]["disconnectCount"] == 2
    async with factory() as db:
        view = RunObservationOut.model_validate(
            await live_observation(
                db,
                session_id=item.session_id,
                project_id=item.project_id,
                run_id=item.run_id,
            )
        )
        assert view.observer == "connected" and view.worker_state == "working"
        assert view.heartbeat_at and view.last_progress_at is None
        assert view.disconnect_count == 2
        assert view.first_disconnect_at <= view.last_disconnect_at
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ExecutionEvent)
                .where(
                    ExecutionEvent.run_id == item.run_id,
                    ExecutionEvent.kind == "run.transport_disconnected",
                )
            )
            == 1
        )
    declare_activity(item.state_root, pid=item.proc.pid, spawn_token=TOKEN, state="idle")
    cue(
        item.cue_dir,
        type="result",
        request_id=request,
        data=_completed_result(item, request, "done"),
    )
    await _wait_until(lambda: detached_execution_count(REJOIN_KIND) == 0, timeout=15, what="settle")
    async with factory() as db:
        assert (await db.get(Run, item.run_id)).status == "completed"
        assert (
            await db.scalar(
                select(func.count()).select_from(Command).where(Command.run_id == item.run_id)
            )
            == 1
        )
        assert list(
            await db.scalars(
                select(SessionMessage.content).where(
                    SessionMessage.run_id == item.run_id, SessionMessage.role == "assistant"
                )
            )
        ) == ["done"]


async def test_old_observer_cannot_steal_the_new_adopters_connection(adoption_wired, seeded):
    item, factory = seeded
    request = "turn-explicit-handoff"
    old = await _adopt(item, factory, request)
    current = await hs.reattach_session(
        item.project_id, item.session_id, owner_user_id=item.user_id
    )
    try:
        assert (
            current.channel.observer_id and current.channel.observer_id != old.channel.observer_id
        )
        await _wait_until(
            lambda: detached_execution_count(REJOIN_KIND) == 0,
            timeout=10,
            what="retire stale observer",
        )
        assert old.closed and current.alive and current.channel.usable
        assert item.proc.poll() is None
        async with factory() as db:
            assert (await db.get(Run, item.run_id)).status == "running"
            assert (await db.get(Command, item.command_id)).result is None
        manager._sessions[manager._key(item.project_id, item.session_id)] = current
        rejoin_adopted_session(current)
        await _rejoin_is_waiting(item, request)
        declare_activity(item.state_root, pid=item.proc.pid, spawn_token=TOKEN, state="idle")
        cue(
            item.cue_dir,
            type="result",
            request_id=request,
            data=_completed_result(item, request, "finished by the new server"),
        )
        await _wait_until(
            lambda: detached_execution_count(REJOIN_KIND) == 0, timeout=15, what="settle"
        )
        async with factory() as db:
            assert (await db.get(Run, item.run_id)).status == "completed"
            assert (await db.get(Command, item.command_id)).result["status"] == "completed"
    finally:
        await current.detach()


async def test_disconnect_aggregate_and_pending_decision_are_distinct_from_heartbeat(
    seeded,
    monkeypatch,
):
    from app.services.execution_ingest import ExecutionIngestService

    item, factory = seeded
    monkeypatch.setattr(manager, "_sessions", {})
    async with factory() as db:
        run = await db.get(Run, item.run_id)
        context = IngestContext(
            tenant_id=run.tenant_id,
            workspace_id=run.workspace_id,
            project_id=item.project_id,
            session_id=item.session_id,
            run_id=item.run_id,
        )
        for index in [*range(185), 184]:
            await record_disconnect(
                db,
                context,
                operation_id=str(index),
                facts={"workerAlive": True, "safeToResubmit": False},
            )
        await db.commit()
        assert (await db.get(Run, item.run_id)).summary["observerFailures"]["count"] == 185
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ExecutionEvent)
                .where(ExecutionEvent.kind == "run.transport_disconnected")
            )
            == 1
        )

        async def submit(event, dispatch, offset):
            raw = {
                "event": event,
                "at": "2026-12-15T01:00:00Z",
                "dispatch_id": dispatch,
                "test_id": "T3",
                "task_key": "Q2",
                "conformance": "failed",
                "evidence_use": "diagnostic",
                "reason": "retention",
                "owed_by": "analysis",
                "action": "stop",
                "assessment_id": "A",
                "not_exported": "raw evidence",
            }
            outcome = await ExecutionIngestService().ingest_raw_record(
                db,
                context=context,
                file_identity="test-observation",
                byte_offset=offset,
                raw_line=str(raw).encode(),
                raw=raw,
                adapter_state={},
            )
            assert outcome.event.kind == "research.checkpoint"
            assert "not_exported" not in outcome.event.payload
            await db.commit()

        async def view():
            data = await live_observation(
                db,
                project_id=item.project_id,
                session_id=item.session_id,
                run_id=item.run_id,
            )
            return RunObservationOut.model_validate(data)

        await submit("study_returned", "d1", 1)
        await submit("study_decided", "d2", 2)
        await submit("study_returned", "d2", 3)
        current = await view()
        assert current.worker_state == "unknown" and current.observer == "unknown"
        assert current.last_progress_at and current.heartbeat_at is None
        assert current.pending_study.dispatch_id == "d1" and current.pending_study.count == 1
        assert current.pending_study.conformance == "failed"
        await submit("study_decided", "d1", 4)
        assert (await view()).pending_study is None


async def test_pause_during_repair_remains_answerable(adoption_wired, seeded, monkeypatch):
    item, factory = seeded
    request = "pause-during-offline-repair"
    observer = await _adopt(item, factory, request)
    original = hs._connect_control_address
    failures = 0

    async def first_dial_fails(*args, **kwargs):
        nonlocal failures
        if not failures:
            failures += 1
            raise hs.HarnessSessionError("observer unavailable")
        return await original(*args, **kwargs)

    monkeypatch.setattr(hs, "_connect_control_address", first_dial_fails)
    observer.channel.close()
    await _wait_until(
        lambda: failures and not observer.conversation_in_flight,
        timeout=10,
        what="fail the first repair",
    )
    declare_activity(
        item.state_root,
        pid=item.proc.pid,
        spawn_token=TOKEN,
        state="waiting_human",
        app_binding=item.binding(),
        detail={"question": "Post-node decision", "pause_id": "pause-rejoin-1"},
    )
    cue(item.cue_dir, type="result", request_id=request, data=_paused_result(item, request))
    await _wait_until(lambda: detached_execution_count(REJOIN_KIND) == 0, timeout=15, what="pause")
    assert manager.paused_binding(item.project_id, item.session_id).run_id == item.run_id
    assert observer.pause_id == "pause-rejoin-1" and observer.channel.usable
    async with factory() as db:
        assert (await db.get(Run, item.run_id)).status == "waiting_human"


async def test_single_service_observes_answer_after_socket_failure_without_repeating_effect(
    adopted_pause,
    monkeypatch,
):
    """The same backend dispatches the answer and observes its completion."""
    case = adopted_pause
    before = case.session.channel
    send = before.send_line
    deliveries = []

    async def break_after_delivery(line):
        await send(line)
        command = json.loads(line)
        if command.get("op") == "answer":
            deliveries.append(command["request_id"])
            before.close()

    monkeypatch.setattr(before, "send_line", break_after_delivery)
    result = await asyncio.wait_for(native._answer(case), timeout=20)
    assert result["status"] == "completed" and case.session.alive
    assert case.session.channel is not before
    assert case.session.channel.observer_id == before.observer_id
    assert len(deliveries) == 1
    approvals = [json.loads(p.read_text()) for p in (case.run_root / "approvals").glob("*.json")]
    assert len(approvals) == 1 and approvals[0]["phase"] == "completed"
    effects = Path(approvals[0]["result"]["effect_path"]).read_text().splitlines()
    assert [json.loads(line) for line in effects] == [{"value": "frozen", "pid": case.process.pid}]


async def test_explicit_worker_error_during_repair_settles_as_error_not_observer_retry(
    adoption_wired,
    seeded,
    monkeypatch,
):
    item, factory = seeded
    request = "error-observed-after-repair"
    observer = await _adopt(item, factory, request)
    original = hs._connect_control_address
    first = True

    async def fail_once(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            raise hs.HarnessSessionError("observer unavailable")
        return await original(*args, **kwargs)

    monkeypatch.setattr(hs, "_connect_control_address", fail_once)
    observer.channel.close()
    await _wait_until(
        lambda: not first and not observer.conversation_in_flight,
        timeout=10,
        what="fail the first repair",
    )
    declare_activity(item.state_root, pid=item.proc.pid, spawn_token=TOKEN, state="idle")
    cue(
        item.cue_dir,
        type="error",
        request_id=request,
        code="worker_fixture",
        message="exercise failure",
    )
    cue(item.cue_dir, type="error", request_id="different-control", message="unrelated")
    await _wait_until(
        lambda: detached_execution_count(REJOIN_KIND) == 0, timeout=15, what="settle error"
    )
    assert observer.alive and observer.channel.usable and not observer.inflight_request_id
    async with factory() as db:
        run = await db.get(Run, item.run_id)
        assert run.status == "failed"
        assert run.summary["observerFailures"]["count"] == 1


@pytest.mark.parametrize("unattended", [False, True])
async def test_new_message_repairs_its_observer_before_the_only_write(adopted_pause, unattended):
    case = adopted_pause
    await native._answer(case)
    session = case.session
    old = session.channel
    old.close()
    session.autonomy_mode = "continuous_research" if unattended else "assisted"
    run_id = "run_after_disconnect"
    request = ("unattended-" if unattended else "turn-") + run_id
    async with asyncio.timeout(10), session.claim():
        result = await session.turn(
            binding=hs.AppRunBinding(case.owner, case.conversation, run_id, case.conversation),
            message="Continue the existing study.",
            on_progress=native._noop,
            on_protocol_event=native._noop,
            unattended=unattended,
            max_turns=1,
            system_continuation=unattended,
        )
    if unattended:
        assert result["stop_reason"] == "turn_limit"
    else:
        assert result["status"] == "completed"
    assert session.worker.pid == case.process.pid
    assert session.channel is not old and session.channel.observer_id == old.observer_id
    journal = (case.run_root / "events.jsonl").read_text().splitlines()
    replies = [e for e in map(json.loads, journal) if e.get("request_id") == request
               and e["type"] == "result"]
    assert len(replies) == 1


async def test_new_message_cannot_take_over_a_newer_observer(adopted_pause):
    case = adopted_pause
    await native._answer(case)
    session = case.session
    current = await hs.reattach_session(case.project, case.conversation, owner_user_id=case.owner)
    try:
        assert current and current.channel.usable
        session.channel.close()
        binding = hs.AppRunBinding(case.owner, case.conversation, "unsent", case.conversation)
        async with session.claim():
            with pytest.raises(hs.HarnessSessionError) as caught:
                await session.turn(
                    binding=binding,
                    message="Continue the existing study.",
                    on_progress=native._noop,
                    on_protocol_event=native._noop,
                )
        assert caught.value.code == "harness_message_not_sent"
        assert caught.value.details["observer_replaced"] is True
        assert caught.value.details["request_dispatched"] is False
        assert current.channel.usable and await hs._probe_worker_status(current)
        assert "turn-unsent" not in (case.run_root / "events.jsonl").read_text()
    finally:
        await current.detach()


async def test_failed_start_does_not_hide_the_worker_that_owns_the_session(
    adoption_wired, seeded,
):
    from datetime import UTC, datetime, timedelta

    from app.models.execution import SessionProjection
    from app.models.project import Project
    from app.models.user import User
    from app.services import restart_resume, sessions

    item, factory = seeded
    request = f"unattended-{item.run_id}"
    declare_activity(
        item.state_root, pid=item.proc.pid, spawn_token=TOKEN, state="working",
        turn_id=request, app_binding=item.binding(),
    )
    async with factory() as db:
        owner = await db.get(Run, item.run_id)
        owner.started_at = datetime.now(UTC) - timedelta(minutes=10)
        db.add(Run(
            id="failed-start", session_id=owner.session_id, project_id=owner.project_id,
            tenant_id=owner.tenant_id, workspace_id=owner.workspace_id, status="failed",
            started_at=datetime.now(UTC), created_at=datetime.now(UTC) + timedelta(seconds=1),
            summary={"failure": {"code": "project_busy"}},
        ))
        await db.commit()
    assert not await restart_resume.resume_interrupted_continuous_runs(factory)
    live = manager.live_binding(item.project_id, item.session_id)
    assert live and live.run_id == item.run_id
    await _rejoin_is_waiting(item, request)
    async with factory() as db:
        root, status, _ = await sessions.session_execution_view(
            db, user=await db.get(User, item.user_id),
            project=await db.get(Project, item.project_id),
            session=await db.get(SessionProjection, item.session_id),
        )
        assert root.id == item.run_id and status == "running"
        assert (await db.get(Run, "failed-start")).status == "failed"
    declare_activity(item.state_root, pid=item.proc.pid, spawn_token=TOKEN, state="idle")
    cue(item.cue_dir, type="result", request_id=request,
        data=_completed_result(item, request, "original complete"))
    await _wait_until(lambda: detached_execution_count(REJOIN_KIND) == 0, timeout=15, what="settle")
    async with factory() as db:
        assert (await db.get(Run, item.run_id)).status == "completed"
        assert await db.scalar(select(func.count()).select_from(Command)) == 1
