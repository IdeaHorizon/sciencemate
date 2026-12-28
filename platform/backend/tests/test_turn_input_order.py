"""Public stop and chat endpoints must agree on which turn owns each input."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.models.execution import Command, ExecutionEvent, Run, SessionMessage
from app.services import turn_dispatch
from app.services.execution_ingest import ExecutionIngestService
from app.services.harness_sessions import harness_session_manager as manager
from app.services.sessions import append_session_message
from tests.test_interjection_releases_the_writer import prepare
from tests.test_local_runtime_api import runtime_client as runtime_client


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_first", [True, False])
async def test_after_stop_never_reaches_old_worker(runtime_client, monkeypatch, stop_first):
    monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    monkeypatch.setattr(manager, "has_live_runtime", lambda *_: True)
    monkeypatch.setattr(manager, "is_occupied", lambda *_: True)
    monkeypatch.setattr(manager, "interrupt_run", AsyncMock(return_value={"occupancy": "working"}))
    deliver = AsyncMock(return_value={"occupancy": "working", "item_id": "old"})
    monkeypatch.setattr(manager, "deliver", deliver)
    chat = f"/api/v1/chat/projects/{ctx.project_id}/stream"
    payload = {
        "conversation_id": ctx.session_id,
        "input_id": "once",
        "target": {"mode": "after_stop", "run_id": ctx.run_id},
        "answer": {"kind": "text", "text": "use existing samples"},
    }

    async def stop():
        response = await client.post(
            f"/api/v1/runs/{ctx.run_id}/interrupt", headers=headers, json={}
        )
        assert response.status_code == 200

    if stop_first:
        await stop()
    for _ in range(2):
        response = await client.post(chat, headers=headers, json=payload)
        assert response.status_code == 200, response.text
        end = [
            json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
        ][-1]
        assert end["routed"] == "queued"
    if not stop_first:
        await stop()
    deliver.assert_not_called()
    async with factory() as db:
        messages = (
            await db.scalars(select(SessionMessage).where(SessionMessage.role == "user"))
        ).all()
        assert len(messages) == 1 and messages[0].run_id != ctx.run_id
        command = await db.get(Command, messages[0].command_id)
        assert command.kind == "turn.pending"
        assert (await db.get(Run, ctx.run_id)).summary["interruptionRequestedAt"]


def done(response):
    assert response.status_code == 200, response.text
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["message", "continue", "queued"])
async def test_reused_pid_cannot_strand_input_after_incomplete_turn(
    runtime_client, monkeypatch, entry
):
    from app.services.harness_imports import harness_module
    from app.services.harness_sessions import _session_lock_path

    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    async with factory() as db:
        raw = {"event": "run_end", "status": "incomplete", "at": datetime.now(UTC).isoformat()}
        await ExecutionIngestService().ingest_raw_record(
            db, context=ctx, file_identity="previous", byte_offset=0,
            raw_line=json.dumps(raw).encode(), raw=raw, adapter_state={},
        )
        await db.commit()
        assert (await db.get(Run, ctx.run_id)).status == "incomplete"

    # The old worker exited. Its PID now belongs to a live, unrelated process.
    lock = _session_lock_path(ctx.project_id, ctx.session_id)
    lock.parent.mkdir(parents=True, exist_ok=True)
    row = json.dumps({"pid": os.getpid(), "sandbox_protocol_version": 2,
                      "control_socket": str(lock.with_suffix(".sock")), "protocol_version": 2})
    lock.write_text(row, encoding="utf-8")
    body = {"conversation_id": ctx.session_id, "input_id": "resume",
            "answer": {"kind": "text", "text": "继续吧"}}
    if entry == "continue":
        body["target"] = {"mode": "continue", "run_id": ctx.run_id}
    url = f"/api/v1/chat/projects/{ctx.project_id}/stream"
    if entry == "queued":
        # An unreachable owner still holding the lock must block delivery.
        with harness_module("shared.lib.filelock").exclusive(lock):
            receipt = done(await client.post(url, headers=headers, json=body))
            assert receipt["status"] == "queued"
            drainer = turn_dispatch._drainers[ctx.session_id]
        await asyncio.wait_for(drainer.task, 10)
    else:
        monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)
        receipt = done(await client.post(url, headers=headers, json=body))
        assert receipt["status"] == "completed"

    async with factory() as db:
        command = (await db.scalars(select(Command).where(Command.kind == "run.start"))).one()
        if entry == "queued":
            assert command.id == receipt["commandId"]
        assert (await db.get(Run, command.run_id)).status == "completed"
        assert set(await db.scalars(select(Run.id))) == {ctx.run_id, command.run_id}
    assert lock.read_text(encoding="utf-8") == row


@pytest.mark.asyncio
async def test_recovered_queue_runs_only_surviving_input_once(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    session_url = f"/api/v1/projects/{ctx.project_id}/sessions/{ctx.session_id}"
    chat = f"/api/v1/chat/projects/{ctx.project_id}/stream"

    async def submit(mode, key):
        return done(
            await client.post(
                chat,
                headers=headers,
                json={
                    "conversation_id": ctx.session_id,
                    "input_id": key,
                    "target": {"mode": mode, "run_id": ctx.run_id},
                    "answer": {"kind": "text", "text": key},
                },
            )
        )

    interrupt = AsyncMock(return_value={"occupancy": "working"})
    monkeypatch.setattr(manager, "interrupt_run", interrupt)
    with monkeypatch.context() as running:
        # Simulate the first server exiting immediately after recording the queue.
        running.setattr(turn_dispatch, "schedule", lambda *_: None)
        running.setattr(manager, "has_live_runtime", lambda *_: True)
        running.setattr(manager, "is_occupied", lambda *_: True)
        before = await submit("next", "on normal completion")
        undo = await submit("next", "withdraw this")
        for _ in range(2):
            assert (
                await client.delete(
                    f"{session_url}/queued-inputs/{undo['commandId']}", headers=headers
                )
            ).status_code == 204
        for _ in range(2):
            stop = await client.post(
                f"/api/v1/runs/{ctx.run_id}/interrupt", headers=headers, json={}
            )
            assert stop.status_code == 200, stop.text
        interrupt.assert_awaited_once()
        late = await submit("next", "late next")
        assert late["status"] == "unused"
        keep = await submit("after_stop", "check existing samples")
        assert keep["status"] == "queued"
        rows = (await client.get(f"{session_url}/messages", headers=headers)).json()["items"]
        assert {r["commandId"]: r["inputStatus"] for r in rows} == {
            before["commandId"]: "unused",
            undo["commandId"]: "withdrawn",
            late["commandId"]: "unused",
            keep["commandId"]: "queued",
        }

    async with factory() as db:
        assert keep["runId"] is None
        successor = (await db.get(Command, keep["commandId"])).run_id
        previous_reply = await append_session_message(
            db, session_id=ctx.session_id, role="assistant", content="Previous result",
            actor_user_id=None, run_id=ctx.run_id,
        )
        previous_sequence = previous_reply.sequence
        raw = {"event": "run_end", "status": "cancelled", "at": datetime.now(UTC).isoformat()}
        await ExecutionIngestService().ingest_raw_record(
            db,
            context=ctx,
            file_identity="test-stop",
            byte_offset=0,
            raw_line=json.dumps(raw).encode(),
            raw=raw,
            adapter_state={},
        )
        await db.commit()
    await asyncio.gather(turn_dispatch.recover(factory), turn_dispatch.recover(factory))
    async with asyncio.timeout(15):
        while True:
            async with factory() as db:
                new = await db.get(Run, successor)
                if new and new.status == "completed":
                    break
            await asyncio.sleep(0.05)
    assert (await submit("after_stop", "check existing samples"))["commandId"] == keep["commandId"]
    assert (await submit("steer", "old tab"))["status"] == "unused"
    too_late = await client.delete(
        f"{session_url}/queued-inputs/{keep['commandId']}", headers=headers
    )
    assert too_late.status_code == 409
    rows = (await client.get(f"{session_url}/messages", headers=headers)).json()["items"]
    promoted = [row for row in rows if row["id"] == keep["messageId"]]
    assert len(promoted) == 1 and promoted[0]["inputStatus"] == "started"
    assert keep["messageSequence"] < previous_sequence < promoted[0]["sequence"]
    async with factory() as db:
        assert set(await db.scalars(select(Run.id))) == {ctx.run_id, successor}
        starts = list(
            await db.scalars(select(ExecutionEvent).where(ExecutionEvent.kind == "run.started"))
        )
        assert [e.run_id for e in starts] == [successor]
        assert promoted[0]["sequence"] < starts[0].sequence
        msgs = list(
            await db.scalars(
                select(SessionMessage).where(SessionMessage.command_id == keep["commandId"])
            )
        )
        assert [m.content for m in msgs if m.role == "user"] == ["check existing samples"]
    drainer = turn_dispatch._drainers.get(ctx.session_id)
    if drainer:
        await asyncio.wait_for(drainer.task, 2)


@pytest.mark.asyncio
async def test_dispatcher_rechecks_if_input_arrives_as_it_releases_the_session():
    releasing, released = asyncio.Event(), asyncio.Event()
    database = Mock()
    database.execute = AsyncMock(return_value=Mock(first=lambda: None))

    @asynccontextmanager
    async def factory():
        yield database
        if not releasing.is_set():
            releasing.set()
            await released.wait()

    key = "waking-session"
    turn_dispatch.schedule(factory, key, "waking-project")
    drainer = turn_dispatch._drainers[key]
    await asyncio.wait_for(releasing.wait(), 2)
    turn_dispatch.schedule(factory, key, "waking-project")
    released.set()
    await asyncio.wait_for(drainer.task, 2)
    assert database.execute.await_count == 2


@pytest.mark.asyncio
async def test_worker_receipt_survives_reload_and_late_ack(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    monkeypatch.setattr(manager, "is_occupied", lambda *_: True)

    async def deliver(**payload):
        assert payload["run_id"] == ctx.run_id
        async with factory() as db:
            service = ExecutionIngestService()
            for i, name in enumerate(
                ["interrupt_deferred", "inbox_item_consumed", "inbox_item_superseded"]
            ):
                raw = {
                    "event": name,
                    "at": datetime.now(UTC).isoformat(),
                    "message_id": payload["message_id"],
                }
                await service.ingest_raw_record(
                    db,
                    context=ctx,
                    file_identity="receipts",
                    byte_offset=i,
                    raw_line=json.dumps(raw).encode(),
                    raw=raw,
                    adapter_state={},
                )
            await db.commit()
        return {"item_id": "ack", "occupancy": "working"}

    monkeypatch.setattr(manager, "deliver", deliver)
    response = await client.post(
        f"/api/v1/chat/projects/{ctx.project_id}/stream",
        headers=headers,
        json={
            "conversation_id": ctx.session_id,
            "input_id": "addition",
            "target": {"run_id": ctx.run_id, "mode": "steer"},
            "answer": {"kind": "text", "text": "read this"},
        },
    )
    ack = done(response)
    assert ack["status"] == "read" and ack["deliveredAt"] == "ack"
    rows = (
        await client.get(
            f"/api/v1/projects/{ctx.project_id}/sessions/{ctx.session_id}/messages", headers=headers
        )
    ).json()["items"]
    assert [(r["id"], r["inputStatus"]) for r in rows] == [(ack["messageId"], "read")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial_receipt", "http_status", "error_code"), [
    (TimeoutError("lost ack"), 409, "execution_conflict"),
    ({"result": {"status": "working"}}, 502, "invalid_interrupt_receipt"),
])
async def test_recovery_redelivers_unconfirmed_stop_to_its_original_run(
    runtime_client, monkeypatch, initial_receipt, http_status, error_code
):
    from app.services.turn_stop import recover_stops

    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    monkeypatch.setattr(manager, "has_live_runtime", lambda *_: True)
    deliver = AsyncMock(side_effect=[initial_receipt, {"occupancy": "working"}])
    monkeypatch.setattr(manager, "interrupt_run", deliver)
    stop = await client.post(f"/api/v1/runs/{ctx.run_id}/interrupt", headers=headers, json={})
    assert stop.status_code == http_status
    assert stop.json()["code"] == error_code
    for _ in range(2):
        await recover_stops(factory)
    assert [call.kwargs["run_id"] for call in deliver.await_args_list] == [ctx.run_id, ctx.run_id]
    async with factory() as db:
        assert (await db.get(Run, ctx.run_id)).summary["interruptionDeliveredAt"]
        requests = list(
            await db.scalars(
                select(ExecutionEvent).where(ExecutionEvent.kind == "run.interrupt_requested")
            )
        )
        assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("second_id", ["resume-once", "another-tab"])
async def test_continue_starts_one_successor_in_same_workspace(
    runtime_client, monkeypatch, second_id
):
    from app.models.execution import SessionProjection

    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    monkeypatch.setattr(
        manager, "interrupt_run", AsyncMock(return_value={"result": {"status": "cancelled"}})
    )
    stop = await client.post(f"/api/v1/runs/{ctx.run_id}/interrupt", headers=headers, json={})
    assert stop.json()["status"] == "cancelled"
    async with factory() as db:
        workspace = (await db.get(SessionProjection, ctx.session_id)).git_worktree_path
    payload = {
        "conversation_id": ctx.session_id,
        "input_id": "resume-once",
        "target": {"mode": "continue", "run_id": ctx.run_id},
        "answer": {"kind": "text", "text": "Check existing results before resuming."},
    }
    responses = await asyncio.gather(
        *(
            client.post(
                f"/api/v1/chat/projects/{ctx.project_id}/stream",
                headers=headers,
                json={**payload, "input_id": input_id},
            )
            for input_id in ("resume-once", second_id)
        )
    )
    assert all(response.status_code == 200 for response in responses)
    async with asyncio.timeout(10):
        while True:
            async with factory() as db:
                runs = list(await db.scalars(select(Run).where(Run.session_id == ctx.session_id)))
                if len(runs) == 2 and {r.status for r in runs} == {"completed", "cancelled"}:
                    assert (
                        await db.get(SessionProjection, ctx.session_id)
                    ).git_worktree_path == workspace
                    assert {r.id for r in runs if r.status == "cancelled"} == {ctx.run_id}
                    messages = list(
                        await db.scalars(
                            select(SessionMessage).where(SessionMessage.role == "user")
                        )
                    )
                    assert len(messages) == len({"resume-once", second_id})
                    assert len([message for message in messages if message.run_id]) == 1
                    for message in messages:
                        if not message.run_id:
                            assert (await db.get(Command, message.command_id)).result[
                                "status"
                            ] == "unused"
                    break
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_cancelled_turn_releases_fifo_despite_historical_unfinished_command(
    runtime_client, monkeypatch
):
    """An old parked command must not veto every subsequent turn in an idle session."""
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    scope = dict(tenant_id=ctx.tenant_id, project_id=ctx.project_id,
                 workspace_id=ctx.workspace_id, session_id=ctx.session_id)
    async with factory() as db:
        current = await db.get(Run, ctx.run_id)
        current.started_at = datetime.now(UTC)
        db.add(Run(**scope, id="earlier", status="waiting_human",
                   started_at=datetime(2025, 1, 1, tzinfo=UTC)))
        db.add(Command(**scope, actor_user_id=ctx.actor_user_id, kind="run.start",
                       run_id="earlier", idempotency_key="input:old:abandoned"))
        await db.commit()

    monkeypatch.setattr(manager, "interrupt_run",
                        AsyncMock(return_value={"result": {"status": "cancelled"}}))
    stop = await client.post(f"/api/v1/runs/{ctx.run_id}/interrupt", headers=headers, json={})
    assert stop.json()["status"] == "cancelled"
    route = f"/api/v1/projects/{ctx.project_id}/sessions/{ctx.session_id}"
    assert (await client.get(route, headers=headers)).json()["executionView"]["outcome"] == "cancelled"
    messages = ["Check existing results", "Continue the review", "Report progress"]
    with monkeypatch.context() as draining:
        # The worker is still cleaning up as Continue and two more messages arrive.
        draining.setattr(manager, "is_occupied", lambda *_: True)
        draining.setattr(manager, "live_binding", lambda *_: Mock(run_id=ctx.run_id))
        view = (await client.get(route, headers=headers)).json()["executionView"]
        assert view["phase"] == "alive" and view["stopping"] and not view["canStop"]
        assert view["outcome"] is None
        for i, text in enumerate(messages):
            body = {"conversation_id": ctx.session_id, "input_id": f"request-{i}",
                    "answer": {"kind": "text", "text": text}}
            if not i:
                body["target"] = {"mode": "continue", "run_id": ctx.run_id}
            ack = done(await client.post(f"/api/v1/chat/projects/{ctx.project_id}/stream",
                                         headers=headers, json=body))
            assert ack["status"] == "queued"
        drainer = turn_dispatch._drainers[ctx.session_id]
    await asyncio.wait_for(drainer.task, 12)
    rows = (await client.get(route + "/messages", headers=headers)).json()["items"]
    assert [row["content"] for row in rows if row["role"] == "user"] == messages
    assert [row["role"] for row in rows] == ["user", "assistant"] * 3
    assert len({row["runId"] for row in rows}) == 3
    assert all(row["inputStatus"] == "started" for row in rows if row["role"] == "user")


@pytest.mark.asyncio
async def test_steer_queued_input_changes_ownership_once(runtime_client, monkeypatch):
    client, factory = runtime_client
    headers, ctx = await prepare(client, factory)
    monkeypatch.setattr(turn_dispatch, "schedule", lambda *_: None)
    monkeypatch.setattr(manager, "is_occupied", lambda *_: True)
    monkeypatch.setattr(manager, "live_binding", lambda *_: Mock(run_id=ctx.run_id))
    deliver = AsyncMock(return_value={"occupancy": "working", "item_id": "accepted"})
    monkeypatch.setattr(manager, "deliver", deliver)
    chat = f"/api/v1/chat/projects/{ctx.project_id}/stream"
    route = f"/api/v1/projects/{ctx.project_id}/sessions/{ctx.session_id}"
    body = {"conversation_id": ctx.session_id, "input_id": "insert-once",
            "answer": {"kind": "text", "text": "priority correction"},
            "target": {"mode": "next", "run_id": ctx.run_id}}
    queued = done(await client.post(chat, headers=headers, json=body))
    url = route + "/queued-inputs/" + queued["commandId"]
    stale = await client.post(url + "/interject?run_id=stale", headers=headers)
    assert stale.status_code == 409
    assert done(await client.post(chat, headers=headers, json=body))["status"] == "queued"
    insert = url + "/interject?run_id=" + ctx.run_id
    result = await client.post(insert, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "delivered"
    assert result.json()["messageId"] == queued["messageId"]
    assert (await client.delete(url, headers=headers)).status_code == 409
    assert (await client.post(insert, headers=headers)).status_code == 409
    assert done(await client.post(chat, headers=headers, json=body))["status"] == "delivered"
    rows = (await client.get(route + "/messages", headers=headers)).json()["items"]
    assert len(rows) == 1 and rows[0]["runId"] == ctx.run_id
    deliver.assert_awaited_once()
    assert deliver.await_args.kwargs["message_id"] == queued["messageId"]
